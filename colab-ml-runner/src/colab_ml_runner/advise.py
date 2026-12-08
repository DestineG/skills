"""GPU selection advisor combining hardware.py catalog with historical run ledger/state stats."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from colab_ml_runner.hardware import (
    GPU_CATALOG,
    filter_compatible_gpus,
    numerics_tradeoff_notes,
    resolve_gpu_spec,
)
from colab_ml_runner.plan import ExperimentPlan
from colab_ml_runner.stages import default_state_root
from colab_ml_runner.state import parse_iso_utc
from colab_ml_runner.telemetry import summarize_telemetry, telemetry_path

# Conservative fallback queue wait P50/P90 (minutes) when no local history exists
_DEFAULT_QUEUE_MIN: dict[str, tuple[float, float]] = {
    "T4": (1.0, 5.0),
    "L4": (2.0, 10.0),
    "A100": (15.0, 90.0),
    "G4": (30.0, 145.0),
    "H100": (45.0, 180.0),
}


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = (len(s) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(s[lo], 1)
    frac = idx - lo
    return round(s[lo] + (s[hi] - s[lo]) * frac, 1)


def collect_historical_stats(state_root: Path) -> dict[str, Any]:
    """Scan `<state_root>/runs/*/cu_ledger.jsonl` and `run_state.json` for queue waits and observed rates."""
    runs_dir = state_root / "runs"
    queue_waits_min: dict[str, list[float]] = {}
    observed_rates: dict[str, list[float]] = {}
    runs_scanned = 0

    if runs_dir.is_dir():
        for run_dir in sorted(runs_dir.iterdir()):
            if not run_dir.is_dir():
                continue
            ledger_path = run_dir / "cu_ledger.jsonl"
            state_path = run_dir / "run_state.json"
            if not ledger_path.is_file() and not state_path.is_file():
                continue
            runs_scanned += 1

            if ledger_path.is_file():
                acquire_starts: dict[int, str] = {}
                try:
                    lines = ledger_path.read_text(encoding="utf-8").splitlines()
                except OSError:
                    lines = []
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    etype = ev.get("event")
                    att = int(ev.get("attempt") or 0)
                    ts = ev.get("ts")
                    gpu = ev.get("gpu")
                    if etype == "acquire_start" and att > 0 and ts:
                        acquire_starts.setdefault(att, str(ts))
                    elif etype == "acquired" and att > 0 and ts and gpu:
                        g_key = str(gpu).strip().upper()
                        if att in acquire_starts:
                            try:
                                dt_min = max(
                                    0.0,
                                    (parse_iso_utc(str(ts)) - parse_iso_utc(acquire_starts[att])).total_seconds()
                                    / 60.0,
                                )
                                queue_waits_min.setdefault(g_key, []).append(dt_min)
                            except ValueError:
                                pass
                        rate = ev.get("rate_per_hr")
                        if rate is not None and float(rate) > 0:
                            observed_rates.setdefault(g_key, []).append(float(rate))

            if state_path.is_file():
                try:
                    st = json.loads(state_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                for att_rec in st.get("attempts") or []:
                    g = att_rec.get("gpu")
                    r = att_rec.get("official_rate_per_hr")
                    if g and r is not None and float(r) > 0:
                        observed_rates.setdefault(str(g).strip().upper(), []).append(float(r))

    queue_summary: dict[str, dict[str, Any]] = {}
    rate_summary: dict[str, float] = {}
    for gpu_name, spec in GPU_CATALOG.items():
        waits = queue_waits_min.get(gpu_name) or []
        if waits:
            queue_summary[gpu_name] = {
                "p50_min": _percentile(waits, 50.0),
                "p90_min": _percentile(waits, 90.0),
                "samples": len(waits),
                "source": "history",
            }
        else:
            d50, d90 = _DEFAULT_QUEUE_MIN.get(gpu_name, (15.0, 90.0))
            queue_summary[gpu_name] = {
                "p50_min": d50,
                "p90_min": d90,
                "samples": 0,
                "source": "default",
            }
        rates = observed_rates.get(gpu_name) or []
        rate_summary[gpu_name] = round(sum(rates) / len(rates), 2) if rates else spec.rate_cu_per_hr

    return {
        "source": "runs_fallback",
        "hint": "Run 'colab-ml-runner telemetry backfill' to initialize persistent sliding-window telemetry.",
        "runs_scanned": runs_scanned,
        "queue_wait_min": queue_summary,
        "rates_cu_per_hr": rate_summary,
    }


def _estimate_card_metrics(
    *,
    gpus: list[str],
    base_a100_hours: float,
    session_max_hours: float,
    queue_stats: dict[str, dict[str, Any]],
    rates: dict[str, float],
) -> dict[str, Any]:
    cu_vals: list[float] = []
    hr_vals: list[float] = []
    p50_vals: list[float] = []
    p90_vals: list[float] = []

    for g in gpus:
        spec = resolve_gpu_spec(g)
        est_h = base_a100_hours / max(0.1, spec.rel_throughput)
        rate = rates.get(g, spec.rate_cu_per_hr)
        cu_vals.append(est_h * rate)
        hr_vals.append(est_h)
        q = queue_stats.get(g) or {"p50_min": 15.0, "p90_min": 90.0}
        p50_vals.append(float(q["p50_min"]))
        p90_vals.append(float(q["p90_min"]))

    min_h = min(hr_vals) if hr_vals else base_a100_hours
    max_h = max(hr_vals) if hr_vals else base_a100_hours
    return {
        "est_cu_min": round(min(cu_vals), 1) if cu_vals else 0.0,
        "est_cu_max": round(max(cu_vals), 1) if cu_vals else 0.0,
        "est_gpu_hours_min": round(min_h, 2),
        "est_gpu_hours_max": round(max_h, 2),
        "queue_p50_min": round(min(p50_vals), 1) if p50_vals else 0.0,
        "queue_p90_min": round(max(p90_vals), 1) if p90_vals else 0.0,
        "est_sessions_24h": max(1, int(math.ceil(max_h / max(1.0, session_max_hours)))),
    }


def generate_advice(
    plan: ExperimentPlan,
    *,
    state_root: Path | None = None,
    balance: float | None = None,
) -> dict[str, Any]:
    """Generate 2-3 structured GPU selection option cards for `colab-ml-runner advise <plan.toml> --json`."""
    root = state_root or default_state_root()
    if telemetry_path(root).is_file():
        hist = summarize_telemetry(root)
    else:
        hist = collect_historical_stats(root)
    queue_stats = hist["queue_wait_min"]
    rates = hist["rates_cu_per_hr"]

    all_gpus = ["H100", "G4", "A100", "L4", "T4"]
    initial_lock = plan.numerics.initial_lock() if plan.numerics else None
    allow_change = plan.numerics.allow_change if plan.numerics else "never"

    eligible = filter_compatible_gpus(
        all_gpus,
        requires=plan.requires,
        numerics_lock=initial_lock,
        allow_numerics_change=allow_change,
    )
    excluded_by_constraints = [g for g in all_gpus if g not in eligible]

    # Estimate base A100-equivalent hours from step timeouts (conservative 50% of timeout sum, capped at max_gpu_hours)
    step_hours = sum(float(s.timeout_min) / 60.0 for s in plan.steps) * 0.5
    base_a100_hours = round(min(float(plan.max_gpu_hours), max(0.5, step_hours)), 2)

    # Sort eligible GPUs by CU per unit throughput (cost-efficiency)
    by_cost_eff = sorted(
        eligible,
        key=lambda g: rates.get(g, resolve_gpu_spec(g).rate_cu_per_hr) / max(0.1, resolve_gpu_spec(g).rel_throughput),
    )

    def _filter_tiers_for_lock(
        raw_tiers: list[dict[str, Any]], card_lock: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        filtered_tiers: list[dict[str, Any]] = []
        flat_gpus: list[str] = []
        for t in raw_tiers:
            t_gpus = filter_compatible_gpus(
                t["gpus"],
                requires=plan.requires,
                numerics_lock=card_lock,
                allow_numerics_change=allow_change,
            )
            t_gpus = [g for g in t_gpus if g not in flat_gpus]
            if t_gpus:
                filtered_tiers.append({"gpus": t_gpus, "from_min": t["from_min"]})
                flat_gpus.extend(t_gpus)
        return filtered_tiers, flat_gpus

    options: list[dict[str, Any]] = []
    if by_cost_eff:
        # Option A: Economy (cheapest per work unit, high patience)
        econ_lock = dict(initial_lock or {})
        if by_cost_eff[0] in ("G4", "H100") and not econ_lock.get("precision"):
            econ_lock["precision"] = "fp8"
        elif not econ_lock.get("precision"):
            econ_lock["precision"] = "bf16"
        if not econ_lock.get("window_pattern"):
            econ_lock["window_pattern"] = "L"
        econ_tiers, econ_gpus = _filter_tiers_for_lock([{"gpus": by_cost_eff[:1], "from_min": 0}], econ_lock)
        if not econ_gpus:
            econ_lock["precision"] = "bf16"
            econ_tiers, econ_gpus = _filter_tiers_for_lock([{"gpus": by_cost_eff[:1], "from_min": 0}], econ_lock)
        if econ_gpus:
            econ_metrics = _estimate_card_metrics(
                gpus=econ_gpus,
                base_a100_hours=base_a100_hours,
                session_max_hours=plan.session_max_hours,
                queue_stats=queue_stats,
                rates=rates,
            )
            options.append(
                {
                    "id": "economy",
                    "label": "Economy (Lowest CU)",
                    "recommended": False,
                    "tiers": econ_tiers,
                    "max_wait_min": 360,
                    "on_exhausted": "ask",
                    "numerics_lock": econ_lock,
                    "tradeoffs": numerics_tradeoff_notes(requires=plan.requires, numerics_lock=econ_lock),
                    **econ_metrics,
                    "risks": [f"Longer queue wait on single GPU {econ_gpus[0]} (P90 ~{econ_metrics['queue_p90_min']}m)."],
                }
            )

        # Option B: Balanced (Recommended) — wait 45m for top cost-efficient GPUs, then unlock fallback
        tier0_gpus = [g for g in ("G4", "H100") if g in eligible] or by_cost_eff[:1]
        tier1_gpus = [g for g in by_cost_eff if g not in tier0_gpus]
        raw_bal_tiers = [{"gpus": tier0_gpus, "from_min": 0}]
        if tier1_gpus:
            raw_bal_tiers.append({"gpus": tier1_gpus, "from_min": 45})
        bal_lock = dict(initial_lock or {})
        if not bal_lock.get("precision"):
            all_raw_bal = [*tier0_gpus, *tier1_gpus]
            bal_lock["precision"] = (
                "bf16" if len(all_raw_bal) > 1 and any(not resolve_gpu_spec(g).fp8 for g in all_raw_bal) else "fp8"
            )
        if not bal_lock.get("window_pattern"):
            bal_lock["window_pattern"] = "L"
        bal_tiers, bal_gpus = _filter_tiers_for_lock(raw_bal_tiers, bal_lock)
        if bal_gpus:
            bal_metrics = _estimate_card_metrics(
                gpus=bal_gpus,
                base_a100_hours=base_a100_hours,
                session_max_hours=plan.session_max_hours,
                queue_stats=queue_stats,
                rates=rates,
            )
            options.append(
                {
                    "id": "balanced",
                    "label": "Balanced (Recommended)",
                    "recommended": True,
                    "tiers": bal_tiers,
                    "max_wait_min": 360,
                    "on_exhausted": "ask",
                    "numerics_lock": bal_lock,
                    "tradeoffs": numerics_tradeoff_notes(requires=plan.requires, numerics_lock=bal_lock),
                    **bal_metrics,
                    "risks": (
                        ["Throughput varies if fallback tier unlocks after 45m."]
                        if len(bal_tiers) > 1
                        else ["Single eligible GPU tier; no fallback available."]
                    ),
                }
            )

        # Option C: Fastest start (all eligible GPUs compatible with card's numerics_lock immediately at from_min=0)
        if len(eligible) > 1:
            fast_lock = dict(initial_lock or {})
            if not fast_lock.get("precision"):
                fast_lock["precision"] = "bf16"
            if not fast_lock.get("window_pattern"):
                fast_lock["window_pattern"] = "L"
            fast_tiers, fast_gpus = _filter_tiers_for_lock([{"gpus": by_cost_eff, "from_min": 0}], fast_lock)
            if len(fast_gpus) > 1:
                fast_metrics = _estimate_card_metrics(
                    gpus=fast_gpus,
                    base_a100_hours=base_a100_hours,
                    session_max_hours=plan.session_max_hours,
                    queue_stats=queue_stats,
                    rates=rates,
                )
                options.append(
                    {
                        "id": "fastest",
                        "label": "Fastest Start (Immediate Pool)",
                        "recommended": False,
                        "tiers": fast_tiers,
                        "max_wait_min": 240,
                        "on_exhausted": "ask",
                        "numerics_lock": fast_lock,
                        "tradeoffs": numerics_tradeoff_notes(requires=plan.requires, numerics_lock=fast_lock),
                        **fast_metrics,
                        "risks": ["Highest CU variance if a more expensive GPU is acquired immediately."],
                    }
                )

    return {
        "task": plan.task,
        "cu_budget": plan.cu_budget,
        "balance": balance,
        "base_a100_hours_est": base_a100_hours,
        "eligible_gpus": eligible,
        "excluded_by_constraints": excluded_by_constraints,
        "segments": [
            {
                "profile": seg.profile_name,
                "steps": [s.id for s in seg.steps],
                "switch_policy": seg.switch_policy,
            }
            for seg in plan.build_segments()
        ],
        "historical_stats": hist,
        "options": options,
    }
