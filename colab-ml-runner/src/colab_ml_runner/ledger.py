"""Append-only CU ledger, settle polling, contamination tracking, and budget circuit-breaker."""

from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from colab_ml_runner.hardware import resolve_gpu_spec
from colab_ml_runner.state import parse_iso_utc, utc_now_iso

DEFAULT_MIN_ACCOUNT_BALANCE_CU: float = 50.0
_ACTIVE_VM_STATES = frozenset({"PROVISIONING", "RUNNING", "HOLDING", "COLLECTING", "HANDOFF_WAIT"})
_SIBLING_CONFIG_STATES = frozenset(
    {"STAGE0", "ACQUIRING", "PROVISIONING", "RUNNING", "HOLDING", "PREEMPTED", "COLLECTING", "HANDOFF_WAIT", "TEARDOWN"}
)


def resolve_min_account_balance(plan_value: float | None = None) -> float:
    """Resolve global account CU floor (`plan.min_account_balance` > `COLAB_MLR_MIN_BALANCE` > 50.0)."""
    if plan_value is not None:
        return max(0.0, float(plan_value))
    env_raw = os.environ.get("COLAB_MLR_MIN_BALANCE")
    if env_raw is not None and env_raw.strip():
        try:
            return max(0.0, float(env_raw.strip()))
        except ValueError:
            pass
    return DEFAULT_MIN_ACCOUNT_BALANCE_CU


def _normalize_scope_path(raw: str | None) -> str | None:
    if not raw or not str(raw).strip():
        return None
    cleaned = str(raw).strip()
    try:
        resolved = str(Path(cleaned).expanduser().resolve())
    except OSError:
        resolved = os.path.normpath(os.path.expanduser(cleaned))
    return os.path.normcase(resolved)


def account_scope_key(
    *,
    colab_config: str | None = None,
    account_id: str | None = None,
) -> str:
    """Build a canonical account isolation key for sibling discovery.

    Note: `--colab-config` (e.g. `track_a_mlr.json` vs `track_b_mlr.json`) isolates local session
    state files for parallel tracks under the SAME Google account by default. Therefore, runs on
    the same host share `acct:__default__` unless an explicit `account_id` (`COLAB_MLR_ACCOUNT_ID`)
    is provided to isolate distinct Google accounts.
    """
    acct = (account_id or "").strip()
    if acct:
        return f"acct:{acct}"
    return "acct:__default__"


def resolve_prior_gpu_rate(
    gpu: str,
    *,
    nvidia_smi_name: str | None = None,
    state_root: Path | None = None,
) -> tuple[float, str]:
    """Return `(cu_per_hr, source)` preferring clean 30d telemetry median over static GPU_CATALOG."""
    gpu_upper = str(gpu or "").strip().upper()
    is_a100_80g = gpu_upper == "A100" and bool(
        nvidia_smi_name and ("80GB" in nvidia_smi_name.upper() or "80G" in nvidia_smi_name.upper())
    )
    if state_root is not None and not is_a100_80g:
        try:
            from colab_ml_runner.telemetry import summarize_telemetry

            summary = summarize_telemetry(state_root)
            g_entry = (summary.get("per_gpu") or {}).get(gpu_upper)
            if isinstance(g_entry, dict):
                r_src = str(g_entry.get("rate_source") or "")
                r_val = g_entry.get("rate_cu_per_hr")
                if r_val is not None and float(r_val) > 0 and r_src and r_src != "static_prior":
                    return float(r_val), f"telemetry:{r_src}"
        except Exception:
            pass
    try:
        spec = resolve_gpu_spec(gpu_upper, nvidia_smi_name=nvidia_smi_name)
        return float(spec.rate_cu_per_hr), f"catalog:{spec.variant}"
    except ValueError:
        return 1.0, "fallback_default"


def resolve_clean_acquire_rate(
    gpu: str,
    *,
    nvidia_smi_name: str | None = None,
    usage_before: Mapping[str, Any] | None = None,
    usage_after: Mapping[str, Any] | None = None,
    prior_rate: float | None = None,
) -> tuple[float | None, str]:
    """Extract a clean single-VM rate at acquire time (solo rate or strictly gated `Δrate`).

    Never returns a summed multi-VM account rate.
    """
    ub = usage_before or {}
    ua = usage_after or {}
    raw_after_rate = ua.get("rate_per_hr")
    if raw_after_rate is None or float(raw_after_rate) <= 0:
        return None, "missing_rate"
    after_rate = float(raw_after_rate)
    after_active = ua.get("active_assignments")
    before_active = ub.get("active_assignments")

    # Case 1: Solo VM (only this VM is active on the account)
    if (after_active is not None and int(after_active) <= 1) or (
        after_active is None and before_active in (0, None)
    ):
        return round(after_rate, 4), "solo_acquired"

    # Case 2: Concurrent acquire clean differential Δrate (strictly gated to [0.5x, 2.5x] of reference)
    raw_before_rate = ub.get("rate_per_hr")
    if (
        before_active is not None
        and after_active is not None
        and int(after_active) == int(before_active) + 1
        and raw_before_rate is not None
    ):
        delta = after_rate - float(raw_before_rate)
        ref = prior_rate if (prior_rate is not None and prior_rate > 0) else resolve_prior_gpu_rate(
            gpu, nvidia_smi_name=nvidia_smi_name
        )[0]
        if delta > 0 and (0.5 * ref) <= delta <= (2.5 * ref):
            return round(delta, 4), "acquire_delta"

    return None, "untrusted_concurrent"


def discover_live_sibling_runs(
    state_root: Path | None,
    *,
    current_run_key: str,
    colab_config: str | None = None,
    account_id: str | None = None,
    now_dt: datetime | None = None,
    stale_s: float = 600.0,
) -> list[dict[str, Any]]:
    """Find active VM-holding sibling runs in `state_root` belonging to the SAME account scope."""
    if state_root is None:
        return []
    runs_dir = state_root / "runs"
    if not runs_dir.is_dir():
        return []

    my_scope = account_scope_key(colab_config=colab_config, account_id=account_id)
    ref_now = now_dt or datetime.now(timezone.utc)
    siblings: list[dict[str, Any]] = []

    for run_dir in sorted(runs_dir.iterdir()):
        if not run_dir.is_dir():
            continue
        sp = run_dir / "run_state.json"
        if not sp.is_file():
            continue
        try:
            data = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        rk = str(data.get("run_key") or "")
        if not rk or rk == current_run_key:
            continue
        if str(data.get("state") or "") not in _ACTIVE_VM_STATES:
            continue

        cur = data.get("current")
        if not isinstance(cur, dict) or not cur.get("session") or not cur.get("gpu"):
            continue

        cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
        sib_scope = account_scope_key(
            colab_config=cfg.get("colab_config"),
            account_id=cfg.get("account_id"),
        )
        if sib_scope != my_scope:
            continue

        lock = data.get("lock") if isinstance(data.get("lock"), dict) else {}
        hb_raw = lock.get("heartbeat_at")
        if lock.get("pid") is None or not hb_raw:
            continue
        try:
            age_s = (ref_now - parse_iso_utc(str(hb_raw))).total_seconds()
        except Exception:
            continue
        if age_s > stale_s:
            continue

        # Grab sibling's clean measured rate for its current attempt if present
        cur_att_num = int(cur.get("attempt") or 0)
        sib_measured_rate: float | None = None
        sib_smi: str | None = None
        for att in data.get("attempts") or []:
            if isinstance(att, dict) and int(att.get("attempt") or 0) == cur_att_num:
                r = att.get("official_rate_per_hr")
                if r is not None and float(r) > 0:
                    sib_measured_rate = float(r)
                sib_smi = att.get("nvidia_smi_name")
                break

        siblings.append(
            {
                "run_key": rk,
                "session": str(cur["session"]),
                "gpu": str(cur["gpu"]).upper(),
                "nvidia_smi_name": sib_smi,
                "official_rate_per_hr": sib_measured_rate,
                "colab_config": cfg.get("colab_config"),
            }
        )
    return siblings


def discover_sibling_colab_configs(
    state_root: Path | None,
    *,
    current_run_key: str,
    colab_config: str | None = None,
    account_id: str | None = None,
    now_dt: datetime | None = None,
    stale_s: float = 600.0,
    current_host: str | None = None,
) -> list[str]:
    """Return deduplicated active sibling `--colab-config` paths under the same account scope.

    Used to forward `--sibling-config <PATH>` to `colab-operator acquire` so concurrent tracks on
    the same Google account never false-trip TRANSIENT orphan checks (Backlog #2).
    """
    if state_root is None:
        return []
    runs_dir = Path(state_root) / "runs"
    if not runs_dir.is_dir():
        return []

    my_scope = account_scope_key(colab_config=colab_config, account_id=account_id)
    own_norm = _normalize_scope_path(colab_config)
    ref_now = now_dt or datetime.now(timezone.utc)
    host = current_host if current_host is not None else socket.gethostname()

    seen_norms: set[str] = set()
    if own_norm:
        seen_norms.add(own_norm)
    configs: list[str] = []

    for run_dir in sorted(runs_dir.iterdir()):
        if not run_dir.is_dir():
            continue
        sp = run_dir / "run_state.json"
        if not sp.is_file():
            continue
        try:
            data = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        rk = str(data.get("run_key") or "")
        if not rk or rk == current_run_key:
            continue
        if str(data.get("state") or "") not in _SIBLING_CONFIG_STATES:
            continue

        cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
        sib_scope = account_scope_key(
            colab_config=cfg.get("colab_config"),
            account_id=cfg.get("account_id"),
        )
        if sib_scope != my_scope:
            continue

        lock = data.get("lock") if isinstance(data.get("lock"), dict) else {}
        hb_raw = lock.get("heartbeat_at")
        if lock.get("pid") is None or not hb_raw:
            continue
        try:
            age_s = (ref_now - parse_iso_utc(str(hb_raw))).total_seconds()
        except Exception:
            continue
        if age_s > stale_s:
            continue

        sib_host = cfg.get("colab_config_host")
        if sib_host is not None and str(sib_host) != host:
            continue
        raw_cfg = cfg.get("colab_config")
        if not isinstance(raw_cfg, str) or not raw_cfg.strip():
            continue
        norm_cfg = _normalize_scope_path(raw_cfg)
        if not norm_cfg or norm_cfg in seen_norms:
            continue
        seen_norms.add(norm_cfg)
        configs.append(raw_cfg.strip())

    return configs


def resolve_effective_vm_rate(
    *,
    gpu: str,
    nvidia_smi_name: str | None = None,
    account_rate: float | None,
    active_assignments: int | None,
    attempt_measured_rate: float | None = None,
    state_root: Path | None = None,
    current_run_key: str = "",
    colab_config: str | None = None,
    account_id: str | None = None,
    now_dt: datetime | None = None,
) -> tuple[float, str, dict[str, Any]]:
    """4-tier concurrency-aware single-VM CU rate resolver + untracked VM burn detector.

    Tier 1: Solo live poll (`active_assignments <= 1` and `account_rate > 0`).
    Tier 2: Same-account local active siblings proportional conservation share
            (`len(siblings) + 1 == active_assignments` and `account_rate > 0`),
            automatically tracking mid-run dynamic pricing while conserving total burn.
    Tier 3: Own attempt clean measured rate (from solo poll or gated acquire `Δrate`).
    Tier 4: External unknown VM fallback (`min(account_rate, own_prior * 1.15)`).
    """
    api_rate = float(account_rate) if (account_rate is not None and float(account_rate) > 0) else 0.0
    prior_rate, prior_src = resolve_prior_gpu_rate(gpu, nvidia_smi_name=nvidia_smi_name, state_root=state_root)
    measured = float(attempt_measured_rate) if (attempt_measured_rate is not None and float(attempt_measured_rate) > 0) else None

    # Tier 1: Solo VM
    if (active_assignments is None or int(active_assignments) <= 1) and api_rate > 0:
        return round(api_rate, 4), "solo_live", {"siblings": 0, "untracked_warning": None}

    siblings = discover_live_sibling_runs(
        state_root,
        current_run_key=current_run_key,
        colab_config=colab_config,
        account_id=account_id,
        now_dt=now_dt,
    )
    known_local_count = len(siblings) + 1

    # Weight for each local VM: measured rate > clean telemetry > static catalog
    w_self = measured if measured is not None else prior_rate
    sib_weights: list[float] = []
    for sib in siblings:
        if sib.get("official_rate_per_hr") is not None and float(sib["official_rate_per_hr"]) > 0:
            sib_weights.append(float(sib["official_rate_per_hr"]))
        else:
            sr, _ = resolve_prior_gpu_rate(
                sib["gpu"], nvidia_smi_name=sib.get("nvidia_smi_name"), state_root=state_root
            )
            sib_weights.append(sr)
    sum_local_weights = w_self + sum(sib_weights)

    untracked_warning: dict[str, Any] | None = None
    extra_assignments = active_assignments is not None and int(active_assignments) > known_local_count
    rate_anomaly = api_rate > 0 and api_rate > (sum_local_weights * 1.35 + 1.0)
    if extra_assignments or rate_anomaly:
        untracked_warning = {
            "active_assignments": active_assignments,
            "known_local_runs": known_local_count,
            "account_rate_per_hr": round(api_rate, 4),
            "known_local_rate_sum": round(sum_local_weights, 4),
            "untracked_rate_delta": round(max(0.0, api_rate - sum_local_weights), 4),
            "reason": "extra_assignments" if extra_assignments else "rate_exceeds_known_sum",
        }

    # Tier 2: All active VMs on this account are known local same-account siblings AND no rate anomaly ->
    # exact conservation share (normal <=1.35x dynamic pricing scales cleanly; anomalous external high-cost VM
    # degrades to Tier 3/4 so an innocent L4 is never inflated!).
    if (
        active_assignments is not None
        and int(active_assignments) > 1
        and known_local_count == int(active_assignments)
        and api_rate > 0
        and sum_local_weights > 0
        and not rate_anomaly
    ):
        share = api_rate * (w_self / sum_local_weights)
        return (
            round(share, 4),
            f"sibling_share(n={known_local_count})",
            {"siblings": len(siblings), "untracked_warning": untracked_warning},
        )

    # Tier 3: Own attempt already measured cleanly (solo or gated acquire Δrate)
    if measured is not None:
        eff = min(api_rate, measured) if api_rate > 0 else measured
        return (
            round(eff, 4),
            "attempt_measured",
            {"siblings": len(siblings), "untracked_warning": untracked_warning},
        )

    # Tier 4: External unknown VM or missing measured rate -> conservative prior * 1.15 capped by account rate
    margin_rate = prior_rate * 1.15
    eff = min(api_rate, margin_rate) if api_rate > 0 else margin_rate
    return (
        round(eff, 4),
        f"prior_margin({prior_src})",
        {"siblings": len(siblings), "untracked_warning": untracked_warning},
    )


@dataclass(frozen=True)
class BudgetDecision:
    consumed: float
    budget: float
    ratio: float
    action: str  # "ok" | "soft_stop" | "hard_abort"
    account_delta: float = 0.0
    consumed_own_est: float = 0.0
    mode: str = "per_vm"
    reason: str = ""


class CULedger:
    """Manages `runs/<run_key>/cu_ledger.jsonl` (append-only) and CU accounting."""

    def __init__(self, ledger_path: Path, run_key: str) -> None:
        self.ledger_path = ledger_path
        self.run_key = run_key
        self.contaminated: bool = False
        self._load_existing_flags()

    def _load_existing_flags(self) -> None:
        if not self.ledger_path.is_file():
            return
        for ev in self.read_events():
            if ev.get("contaminated"):
                self.contaminated = True

    def append(
        self,
        event: str,
        *,
        attempt: int = 0,
        session: str | None = None,
        gpu: str | None = None,
        balance: float | None = None,
        rate_per_hr: float | None = None,
        active_assignments: int | None = None,
        own_sessions: int = 1,
        unstoppable_orphans: list[Any] | None = None,
        note: str = "",
        ts: str | None = None,
        settlement_mode: str | None = None,
        cu_own_est: float | None = None,
    ) -> dict[str, Any]:
        """Append one ledger event and update contamination status."""
        if active_assignments is not None and active_assignments > own_sessions:
            self.contaminated = True
        if unstoppable_orphans:
            self.contaminated = True

        record: dict[str, Any] = {
            "ts": ts or utc_now_iso(),
            "run_key": self.run_key,
            "attempt": int(attempt),
            "event": event,
            "session": session,
            "gpu": gpu,
            "balance": float(balance) if balance is not None else None,
            "rate_per_hr": float(rate_per_hr) if rate_per_hr is not None else None,
            "active_assignments": int(active_assignments) if active_assignments is not None else None,
            "contaminated": self.contaminated,
            "note": note,
        }
        if settlement_mode is not None:
            record["settlement_mode"] = settlement_mode
        if cu_own_est is not None:
            record["cu_own_est"] = round(float(cu_own_est), 4)
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def read_events(self) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        events: list[dict[str, Any]] = []
        for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                events.append(json.loads(line))
        return events

    def mark_contaminated(self, *, attempt: int = 0, note: str = "external session detected") -> None:
        self.contaminated = True
        self.append("budget_check", attempt=attempt, own_sessions=0, active_assignments=1, note=note)

    def summarize_attempts(self) -> list[dict[str, Any]]:
        """Compute per-attempt before/official/after/actual CU metrics."""
        events = self.read_events()
        by_attempt: dict[int, list[dict[str, Any]]] = {}
        for ev in events:
            att = int(ev.get("attempt", 0))
            if att <= 0:
                continue
            by_attempt.setdefault(att, []).append(ev)

        summaries: list[dict[str, Any]] = []
        for att in sorted(by_attempt):
            evs = by_attempt[att]
            cu_before: float | None = None
            cu_after: float | None = None
            official_rate: float | None = None
            acquired_ts: str | None = None
            stopped_ts: str | None = None
            gpu: str | None = None
            session: str | None = None
            contaminated = self.contaminated
            settlement_mode: str | None = None
            handoff_cu_est: float | None = None

            for ev in evs:
                if ev.get("contaminated"):
                    contaminated = True
                if ev.get("gpu") and not gpu:
                    gpu = ev["gpu"]
                if ev.get("session") and not session:
                    session = ev["session"]
                etype = ev.get("event")
                bal = ev.get("balance")
                rate = ev.get("rate_per_hr")

                if etype == "acquire_start" and cu_before is None and bal is not None:
                    cu_before = float(bal)
                elif etype in ("acquired", "handoff_in"):
                    if acquired_ts is None:
                        acquired_ts = ev["ts"]
                    # Prefer balance recorded at `acquired`/`handoff_in` moment over `acquire_start` so queue-wait
                    # sibling burn is never charged to this attempt!
                    if bal is not None:
                        cu_before = float(bal)
                ev_active = ev.get("active_assignments")
                ev_is_solo = ev_active is None or int(ev_active) <= 1
                if acquired_ts is not None and official_rate is None and rate is not None and float(rate) > 0 and ev_is_solo:
                    official_rate = float(rate)
                if etype == "stopped":
                    stopped_ts = ev["ts"]
                if etype == "handoff_out":
                    stopped_ts = ev["ts"]
                    settlement_mode = str(ev.get("settlement_mode") or "handoff_estimated")
                    if ev.get("cu_own_est") is not None:
                        handoff_cu_est = float(ev["cu_own_est"])
                    if bal is not None and cu_after is None:
                        cu_after = float(bal)
                if etype == "settled" and bal is not None:
                    cu_after = float(bal)
                    if stopped_ts is None:
                        stopped_ts = ev["ts"]

            consumed: float | None = None
            if settlement_mode == "handoff_estimated" and handoff_cu_est is not None:
                consumed = round(max(0.0, handoff_cu_est), 4)
            elif cu_before is not None and cu_after is not None:
                consumed = round(max(0.0, cu_before - cu_after), 4)

            wall_hours: float | None = None
            if acquired_ts and stopped_ts:
                dt_s = max(0.0, (parse_iso_utc(stopped_ts) - parse_iso_utc(acquired_ts)).total_seconds())
                wall_hours = round(dt_s / 3600.0, 6)

            actual_rate: float | None = None
            if consumed is not None and wall_hours and wall_hours > 0:
                actual_rate = round(consumed / wall_hours, 4)

            delta_pct: float | None = None
            if actual_rate is not None and official_rate and official_rate > 0:
                delta_pct = round(((actual_rate - official_rate) / official_rate) * 100.0, 2)

            att_summary: dict[str, Any] = {
                "attempt": att,
                "session": session,
                "gpu": gpu,
                "before": cu_before,
                "after": cu_after,
                "consumed": consumed,
                "wall_hours": wall_hours,
                "official_rate_per_hr": official_rate,
                "actual_cu_per_hr": actual_rate,
                "delta_pct": delta_pct,
                "contaminated": contaminated,
            }
            if settlement_mode is not None:
                att_summary["settlement_mode"] = settlement_mode
            summaries.append(att_summary)
        return summaries

    def summarize_total(self) -> dict[str, Any]:
        """Aggregate CU summary across all attempts for manifest.json."""
        attempts = self.summarize_attempts()
        if not attempts:
            return {
                "before": None,
                "after": None,
                "consumed": 0.0,
                "wall_hours": 0.0,
                "official_rate_per_hr": None,
                "actual_cu_per_hr": None,
                "delta_pct": None,
                "contaminated": self.contaminated,
            }
        before = attempts[0]["before"]
        after = attempts[-1]["after"]
        consumed = round(sum(a["consumed"] or 0.0 for a in attempts), 4)
        wall_hours = round(sum(a["wall_hours"] or 0.0 for a in attempts), 6)
        official_rates = [a["official_rate_per_hr"] for a in attempts if a["official_rate_per_hr"]]
        official_rate = round(sum(official_rates) / len(official_rates), 4) if official_rates else None
        actual_rate = round(consumed / wall_hours, 4) if wall_hours > 0 else None
        delta_pct = (
            round(((actual_rate - official_rate) / official_rate) * 100.0, 2)
            if (actual_rate is not None and official_rate and official_rate > 0)
            else None
        )
        contaminated = self.contaminated or any(a["contaminated"] for a in attempts)
        return {
            "before": before,
            "after": after,
            "consumed": consumed,
            "wall_hours": wall_hours,
            "official_rate_per_hr": official_rate,
            "actual_cu_per_hr": actual_rate,
            "delta_pct": delta_pct,
            "contaminated": contaminated,
        }


def evaluate_budget(
    *,
    cu_budget: float,
    balance_start: float | None,
    balance_now: float | None,
    rate_per_hr: float | None,
    elapsed_hours: float,
    prior_consumed: float = 0.0,
    integrated_cu: float | None = None,
    attempt_contaminated: bool = False,
    cu_budget_mode: str = "per_vm",
    min_account_balance: float | None = None,
    account_delta_cap: float | None = None,
    prior_account_delta: float = 0.0,
) -> BudgetDecision:
    """Evaluate dual-track CU budget + global account safety guardrails.

    Dual-track per-VM accounting (`cu_budget_mode="per_vm"`, default):
    - Solo attempt (`not attempt_contaminated`): `attempt_own = max(bal_delta, integrated_cu)`.
      Wait-free immune to Colab stepped balance lag without per-poll double counting.
    - Concurrent attempt (`attempt_contaminated=True`): `attempt_own = integrated_cu`
      (smooth piecewise attribution; never applies summed `account_rate * total_elapsed`
      and never charges sibling/external VM balance drops to this task).
    - Strict account mode (`cu_budget_mode="strict_account"`): evaluates budget against
      `prior_consumed + max(bal_delta, integrated_cu_or_rate_est)`.

    Global account safety guardrails (independent of `cu_budget_mode`):
    - `min_account_balance` (> 0): if `balance_now <= min_account_balance` -> `soft_stop`.
    - `account_delta_cap` (> 0): if `account_delta_total >= account_delta_cap` -> `soft_stop`.
    """
    mode = "strict_account" if str(cu_budget_mode or "").strip().lower() == "strict_account" else "per_vm"
    bal_delta = 0.0
    if balance_start is not None and balance_now is not None:
        bal_delta = max(0.0, float(balance_start) - float(balance_now))
    account_delta_total = round(max(0.0, float(prior_account_delta)) + bal_delta, 4)

    if integrated_cu is not None:
        rate_component = max(0.0, float(integrated_cu))
    else:
        rate_component = max(0.0, (rate_per_hr or 0.0) * max(0.0, elapsed_hours))

    if attempt_contaminated:
        attempt_own = rate_component
    else:
        attempt_own = max(bal_delta, rate_component)

    consumed_own_est = round(max(0.0, float(prior_consumed)) + attempt_own, 4)
    if mode == "strict_account":
        effective_consumed = round(max(0.0, float(prior_consumed)) + max(bal_delta, rate_component), 4)
    else:
        effective_consumed = consumed_own_est

    ratio = effective_consumed / cu_budget if cu_budget > 0 else 1.0
    if ratio >= 1.0:
        action = "hard_abort"
        reason = "cu_budget_hard"
    elif ratio >= 0.95:
        action = "soft_stop"
        reason = "cu_budget_soft"
    elif (
        min_account_balance is not None
        and float(min_account_balance) > 0.0
        and balance_now is not None
        and float(balance_now) <= float(min_account_balance)
    ):
        action = "soft_stop"
        reason = "min_account_balance"
    elif (
        account_delta_cap is not None
        and float(account_delta_cap) > 0.0
        and account_delta_total >= float(account_delta_cap)
    ):
        action = "soft_stop"
        reason = "account_delta_cap"
    else:
        action = "ok"
        reason = ""

    return BudgetDecision(
        consumed=effective_consumed,
        budget=cu_budget,
        ratio=round(ratio, 4),
        action=action,
        account_delta=account_delta_total,
        consumed_own_est=consumed_own_est,
        mode=mode,
        reason=reason,
    )


def settle_usage(
    get_usage_fn: Callable[[], dict[str, Any]],
    *,
    poll_interval_s: float = 60.0,
    min_stable_s: float = 60.0,
    max_wait_s: float = 600.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Wait until rate_per_hr == 0.0 and two readings >= min_stable_s apart have equal balance."""
    start = clock_fn()
    last_zero_balance: float | None = None
    last_zero_t: float | None = None
    last_usage: dict[str, Any] = {}

    while True:
        usage = get_usage_fn()
        last_usage = usage
        rate = float(usage.get("rate_per_hr") or 0.0)
        balance = float(usage.get("balance") or 0.0)
        now = clock_fn()

        if rate == 0.0:
            if last_zero_balance is not None and last_zero_t is not None:
                if abs(balance - last_zero_balance) < 1e-6 and (now - last_zero_t) >= min_stable_s:
                    return {**usage, "settled": True, "waited_s": round(now - start, 2)}
                if abs(balance - last_zero_balance) >= 1e-6:
                    last_zero_balance = balance
                    last_zero_t = now
            else:
                last_zero_balance = balance
                last_zero_t = now
        else:
            last_zero_balance = None
            last_zero_t = None

        if (now - start) >= max_wait_s:
            return {**last_usage, "settled": False, "waited_s": round(now - start, 2)}

        remaining = max_wait_s - (now - start)
        sleep_fn(min(poll_interval_s, max(0.0, remaining)))
