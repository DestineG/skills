"""Runtime overrides: launch-override persistence, live `extend` (`BUDGET_OVERRIDE.json`), and `set-handoff` (`HANDOFF_OVERRIDE.json`).

Invariants:
- NEVER mutates `plan.toml` on disk or `plan_sha256` (reproducibility ledger stays immutable).
- All IPC files are written atomically via temp file + `os.replace` (Windows retry-safe) and claimed
  atomically by the sole live runner process.
- Hard guardrails (`min_account_balance` floor, `23.3h` Colab rotation ceiling, `<= 15m` handoff window)
  are enforced both at CLI submission time AND on runner consumption, even when `--force` is passed.
"""

from __future__ import annotations

import dataclasses
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import validate_gpu_priority
from colab_ml_runner.handoff import (
    DEFAULT_HANDOFF_TIMEOUT_MIN,
    DEFAULT_ON_DONE,
    HANDOFF_POLICIES,
    HARD_SESSION_ROTATION_CEILING_H,
    MAX_HANDOFF_TIMEOUT_MIN,
    handoff_listener_alive,
    parse_handoff_window_min,
    read_json_file_retry,
)
from colab_ml_runner.hot_patch import (
    HOLD_POLICIES,
    MAX_HOLD_TIMEOUT_MIN,
    claim_request_file,
    write_request_atomic,
)
from colab_ml_runner.ledger import CULedger, resolve_min_account_balance
from colab_ml_runner.plan import ExperimentPlan
from colab_ml_runner.state import TERMINAL_STATES, RunState, StateStore, parse_iso_utc, utc_now_iso

BUDGET_OVERRIDE_FILENAME = "BUDGET_OVERRIDE.json"
HANDOFF_OVERRIDE_FILENAME = "HANDOFF_OVERRIDE.json"
HARD_ROTATION_CEILING_HOURS = HARD_SESSION_ROTATION_CEILING_H


# ---------------------------------------------------------------- launch / resume CLI overrides


def apply_cli_overrides_to_plan(
    plan: ExperimentPlan,
    *,
    gpu_priority: str | None = None,
    cu_budget: float | None = None,
    max_gpu_hours: float | None = None,
    on_step_fail: str | None = None,
    hold_timeout_min: float | None = None,
    on_done: str | None = None,
    handoff_window: str | None = None,
) -> tuple[ExperimentPlan, dict[str, Any]]:
    """Validate and apply CLI launch/resume overrides to `plan` without altering `plan_sha256` or `raw_toml`."""
    explicit: dict[str, Any] = {}
    gpus = plan.gpu_priority
    if gpu_priority is not None:
        gpus = tuple(validate_gpu_priority(gpu_priority.split(",")))
        explicit["gpu_priority"] = list(gpus)

    eff_cu_budget = plan.cu_budget
    if cu_budget is not None:
        if float(cu_budget) <= 0:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --cu-budget {cu_budget}; must be > 0.",
                exit_code=ExitCode.USAGE,
            )
        eff_cu_budget = float(cu_budget)
        explicit["cu_budget"] = eff_cu_budget

    eff_max_gpu_hours = plan.max_gpu_hours
    if max_gpu_hours is not None:
        if float(max_gpu_hours) <= 0:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --max-gpu-hours {max_gpu_hours}; must be > 0.",
                exit_code=ExitCode.USAGE,
            )
        eff_max_gpu_hours = float(max_gpu_hours)
        explicit["max_gpu_hours"] = eff_max_gpu_hours

    eff_on_fail = plan.on_step_fail
    if on_step_fail is not None:
        eff_on_fail = on_step_fail.strip().lower()
        if eff_on_fail not in HOLD_POLICIES:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --on-step-fail {on_step_fail!r}; expected one of {', '.join(HOLD_POLICIES)}.",
                exit_code=ExitCode.USAGE,
            )
        explicit["on_step_fail"] = eff_on_fail

    eff_hold_min = plan.hold_timeout_min
    if hold_timeout_min is not None:
        if float(hold_timeout_min) <= 0 or float(hold_timeout_min) > MAX_HOLD_TIMEOUT_MIN:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --hold-timeout-min {hold_timeout_min}; must be in (0, {MAX_HOLD_TIMEOUT_MIN}].",
                exit_code=ExitCode.USAGE,
            )
        eff_hold_min = float(hold_timeout_min)
        explicit["hold_timeout_min"] = eff_hold_min

    eff_on_done = plan.on_done
    if on_done is not None:
        eff_on_done = on_done.strip().lower()
        if eff_on_done not in HANDOFF_POLICIES:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --on-done {on_done!r}; expected one of {', '.join(HANDOFF_POLICIES)}.",
                exit_code=ExitCode.USAGE,
            )
        explicit["on_done"] = eff_on_done

    eff_handoff_min = plan.handoff_timeout_min
    if handoff_window is not None:
        eff_handoff_min = parse_handoff_window_min(handoff_window)
        if on_done is not None and eff_on_done == "teardown":
            raise RunnerError(
                ErrorClass.USAGE,
                "Cannot combine --on-done teardown with --handoff-window.",
                exit_code=ExitCode.USAGE,
            )
        eff_on_done = "handoff"
        explicit["on_done"] = eff_on_done
        explicit["handoff_timeout_min"] = eff_handoff_min

    if not explicit:
        return plan, {}

    updated = dataclasses.replace(
        plan,
        gpu_priority=gpus,
        cu_budget=eff_cu_budget,
        max_gpu_hours=eff_max_gpu_hours,
        on_step_fail=eff_on_fail,
        hold_timeout_min=eff_hold_min,
        on_done=eff_on_done,
        handoff_timeout_min=eff_handoff_min,
    )
    return updated, explicit


def restore_plan_from_state(
    plan: ExperimentPlan,
    state_data: Mapping[str, Any],
    *,
    explicit_overrides: Mapping[str, Any] | None = None,
) -> ExperimentPlan:
    """Restore persisted effective launch/runtime overrides from `run_state.json` onto `plan`.

    Precedence: `explicit_overrides` (from `resume` CLI) > persisted `config` / `launch_overrides`
    / `step_timeout_overrides` > base `plan.toml`. Preserves `plan.plan_sha256`, `raw_toml`, `raw_bytes`.
    """
    cfg = state_data.get("config") if isinstance(state_data.get("config"), Mapping) else {}
    launch_ov = cfg.get("launch_overrides") if isinstance(cfg.get("launch_overrides"), Mapping) else {}
    exp = dict(explicit_overrides or {})

    # Effective scalar/list fields: explicit resume CLI > persisted config > launch_overrides > plan
    def _pick(key: str, default: Any) -> Any:
        if key in exp and exp[key] is not None:
            return exp[key]
        if key in cfg and cfg[key] is not None:
            return cfg[key]
        if key in launch_ov and launch_ov[key] is not None:
            return launch_ov[key]
        return default

    gpus = plan.gpu_priority
    raw_gpus = _pick("gpu_priority", None)
    if isinstance(raw_gpus, (list, tuple)) and raw_gpus:
        try:
            gpus = tuple(validate_gpu_priority(list(raw_gpus)))
        except RunnerError:
            gpus = plan.gpu_priority

    eff_cu_budget = plan.cu_budget
    raw_cu = _pick("cu_budget", None)
    if raw_cu is not None:
        try:
            val = float(raw_cu)
            if val > 0:
                eff_cu_budget = val
        except (TypeError, ValueError):
            pass

    eff_max_gpu_hours = plan.max_gpu_hours
    raw_hrs = _pick("max_gpu_hours", None)
    if raw_hrs is not None:
        try:
            val = float(raw_hrs)
            if val > 0:
                eff_max_gpu_hours = val
        except (TypeError, ValueError):
            pass

    eff_on_step_fail = plan.on_step_fail
    raw_fail = _pick("on_step_fail", None)
    if isinstance(raw_fail, str) and raw_fail.strip().lower() in HOLD_POLICIES:
        eff_on_step_fail = raw_fail.strip().lower()

    eff_hold_min = plan.hold_timeout_min
    raw_hold = _pick("hold_timeout_min", None)
    if raw_hold is not None:
        try:
            val = float(raw_hold)
            if 0 < val <= MAX_HOLD_TIMEOUT_MIN:
                eff_hold_min = val
        except (TypeError, ValueError):
            pass

    eff_on_done = plan.on_done
    raw_done = _pick("on_done", None)
    if isinstance(raw_done, str) and raw_done.strip().lower() in HANDOFF_POLICIES:
        eff_on_done = raw_done.strip().lower()

    eff_handoff_min = plan.handoff_timeout_min
    raw_ho_min = _pick("handoff_timeout_min", None)
    if raw_ho_min is not None:
        try:
            val = float(raw_ho_min)
            if 0 < val <= MAX_HANDOFF_TIMEOUT_MIN:
                eff_handoff_min = val
        except (TypeError, ValueError):
            pass

    # Restore persisted per-step timeout_min overrides (from prior `extend --step-timeout-min`)
    step_timeouts_raw = cfg.get("step_timeout_overrides")
    new_steps = plan.steps
    if isinstance(step_timeouts_raw, Mapping) and step_timeouts_raw:
        rebuilt_steps = []
        changed_steps = False
        for st in plan.steps:
            raw_t = step_timeouts_raw.get(st.id)
            if raw_t is not None:
                try:
                    t_val = float(raw_t)
                    if t_val > 0:
                        rebuilt_steps.append(dataclasses.replace(st, timeout_min=t_val))
                        changed_steps = True
                        continue
                except (TypeError, ValueError):
                    pass
            rebuilt_steps.append(st)
        if changed_steps:
            new_steps = tuple(rebuilt_steps)

    return dataclasses.replace(
        plan,
        gpu_priority=gpus,
        cu_budget=eff_cu_budget,
        max_gpu_hours=eff_max_gpu_hours,
        on_step_fail=eff_on_step_fail,
        hold_timeout_min=eff_hold_min,
        on_done=eff_on_done,
        handoff_timeout_min=eff_handoff_min,
        steps=new_steps,
    )


# ---------------------------------------------------------------- Backlog #3: BUDGET_OVERRIDE.json (`extend`)


def _rotation_ceiling_hours(state_data: Mapping[str, Any], plan_session_max_hours: float | None = None) -> float:
    cfg = state_data.get("config") if isinstance(state_data.get("config"), Mapping) else {}
    raw = plan_session_max_hours if plan_session_max_hours is not None else cfg.get("session_max_hours")
    if raw is not None:
        try:
            val = float(raw)
            if val > 0:
                return min(HARD_ROTATION_CEILING_HOURS, val)
        except (TypeError, ValueError):
            pass
    return HARD_ROTATION_CEILING_HOURS


def _resolve_latest_known_balance(
    state_data: Mapping[str, Any],
    *,
    run_dir: Path | None = None,
    ledger: CULedger | None = None,
    fallback_balance: float | None = None,
) -> float | None:
    """Resolve the freshest / most conservative known account CU balance.

    Precedence:
    1. Freshest reading between `cu_ledger.jsonl` (append-only latest event with `balance`)
       and `state.cu.last_balance` (when both exist, prefer newer timestamp or conservative `min`
       on tie/missing timestamps so stale state snapshots never mask a newer balance drop!).
    2. Explicit `fallback_balance` (e.g. attempt `cu_before`) ONLY when neither state nor ledger has a reading.
    3. `attempts[-1]` (`cu_after` / `cu_before`).
    """
    cu_d = state_data.get("cu") if isinstance(state_data.get("cu"), Mapping) else {}
    state_bal = float(cu_d["last_balance"]) if cu_d.get("last_balance") is not None else None
    state_ts_raw = cu_d.get("last_check_ts")

    # Probe append-only cu_ledger.jsonl FIRST (never allow stale fallback_balance to mask newer ledger balance!)
    ledger_bal: float | None = None
    ledger_ts_raw: str | None = None
    lg = ledger
    if lg is None and run_dir is not None:
        rk = str(state_data.get("run_key") or run_dir.name)
        lp = run_dir / "cu_ledger.jsonl"
        if lp.is_file():
            lg = CULedger(lp, rk)
    if lg is not None:
        try:
            for ev in reversed(lg.read_events()):
                if ev.get("balance") is not None:
                    ledger_bal = float(ev["balance"])
                    ledger_ts_raw = str(ev.get("ts") or "") or None
                    break
        except Exception:
            pass

    if state_bal is not None and ledger_bal is not None:
        try:
            if state_ts_raw and ledger_ts_raw:
                s_dt = parse_iso_utc(str(state_ts_raw))
                l_dt = parse_iso_utc(str(ledger_ts_raw))
                if l_dt > s_dt:
                    return ledger_bal
                if s_dt > l_dt:
                    return state_bal
        except Exception:
            pass
        return min(state_bal, ledger_bal)

    if ledger_bal is not None:
        return ledger_bal
    if state_bal is not None:
        return state_bal
    if fallback_balance is not None:
        return float(fallback_balance)

    attempts = state_data.get("attempts")
    if isinstance(attempts, list):
        for att in reversed(attempts):
            if not isinstance(att, Mapping):
                continue
            if att.get("cu_after") is not None:
                return float(att["cu_after"])
            if att.get("cu_before") is not None:
                return float(att["cu_before"])
    return None


def _check_min_balance_headroom(
    *,
    requested_cu_budget: float,
    state_data: Mapping[str, Any],
    plan_min_balance: float | None = None,
    run_dir: Path | None = None,
    ledger: CULedger | None = None,
    fallback_balance: float | None = None,
) -> None:
    cu_d = state_data.get("cu") if isinstance(state_data.get("cu"), Mapping) else {}
    raw_min = plan_min_balance if plan_min_balance is not None else cu_d.get("min_account_balance")
    min_bal = resolve_min_account_balance(float(raw_min) if raw_min is not None else None)
    if min_bal <= 0:
        return
    last_bal = _resolve_latest_known_balance(
        state_data,
        run_dir=run_dir,
        ledger=ledger,
        fallback_balance=fallback_balance,
    )
    if last_bal is None:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot extend cu_budget to {requested_cu_budget:g}: no account balance recorded yet to verify "
            f"hard min_account_balance guardrail ({min_bal:.2f} CU).",
            exit_code=ExitCode.GUARDRAIL,
            details={"last_balance": None, "min_account_balance": min_bal, "requested_cu_budget": requested_cu_budget},
        )
    if last_bal <= min_bal:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot extend cu_budget to {requested_cu_budget:g}: account balance ({last_bal:.2f} CU) "
            f"is already at/below hard min_account_balance guardrail ({min_bal:.2f} CU).",
            exit_code=ExitCode.GUARDRAIL,
            details={"last_balance": last_bal, "min_account_balance": min_bal, "requested_cu_budget": requested_cu_budget},
        )
    consumed_own = float(
        cu_d.get("consumed_own_est")
        if cu_d.get("consumed_own_est") is not None
        else (cu_d.get("consumed_total") or 0.0)
    )
    max_safe_budget = consumed_own + max(0.0, last_bal - min_bal)
    if float(requested_cu_budget) > max_safe_budget + 1e-6:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot extend cu_budget to {requested_cu_budget:g}: would breach hard min_account_balance guardrail "
            f"(balance={last_bal:.2f} CU, floor={min_bal:.2f} CU, consumed={consumed_own:.2f} CU, "
            f"max safe cu_budget={max_safe_budget:.2f} CU).",
            exit_code=ExitCode.GUARDRAIL,
            details={
                "last_balance": last_bal,
                "min_account_balance": min_bal,
                "consumed_own_est": consumed_own,
                "max_safe_cu_budget": round(max_safe_budget, 4),
                "requested_cu_budget": requested_cu_budget,
            },
        )


def _lookup_plan_step_timeout_min(run_dir: Path, step_id: str | None) -> float | None:
    p = run_dir / "plan.toml"
    if not p.is_file():
        return None
    try:
        data = tomllib.loads(p.read_bytes().decode("utf-8"))
    except Exception:
        return None
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    if step_id:
        for st in steps:
            if isinstance(st, dict) and str(st.get("id") or "") == step_id:
                return float(st.get("timeout_min", 120.0))
        return None
    # Fallback: max timeout among listed steps if no active step known
    vals = [float(st.get("timeout_min", 120.0)) for st in steps if isinstance(st, dict)]
    return max(vals) if vals else None


def read_pending_budget_override(run_dir: Path) -> dict[str, Any] | None:
    """Read `<run_dir>/BUDGET_OVERRIDE.json` without claiming it (for read-only `status` inspection)."""
    exists, data, _err = read_json_file_retry(run_dir / BUDGET_OVERRIDE_FILENAME, retries=2, delay_s=0.02)
    return data if (exists and isinstance(data, dict)) else None


def submit_budget_override(
    *,
    run_key: str,
    state_root: Path,
    cu_budget: float | None = None,
    max_gpu_hours: float | None = None,
    step_timeout_min: int | float | None = None,
    step_id: str | None = None,
    reason: str = "runtime_extend",
    force: bool = False,
) -> dict[str, Any]:
    """Validate and atomically write `<run_dir>/BUDGET_OVERRIDE.json` without mutating `plan.toml`."""
    if cu_budget is None and max_gpu_hours is None and step_timeout_min is None:
        raise RunnerError(
            ErrorClass.USAGE,
            "Provide at least one of --cu-budget, --max-gpu-hours, or --step-timeout-min.",
            exit_code=ExitCode.USAGE,
        )

    run_dir = Path(state_root) / "runs" / run_key
    sp = run_dir / "run_state.json"
    if not sp.is_file():
        raise RunnerError(
            ErrorClass.NOT_FOUND,
            f"Run state not found for '{run_key}'.",
            exit_code=ExitCode.NOT_FOUND,
        )
    state = StateStore.load(sp)
    if state.state in TERMINAL_STATES:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot extend terminal run '{run_key}' (state={state.state.value}).",
            exit_code=ExitCode.GUARDRAIL,
            details={"run_key": run_key, "state": state.state.value},
        )

    cfg = state.data.get("config") if isinstance(state.data.get("config"), dict) else {}
    cu_d = state.data.get("cu") if isinstance(state.data.get("cu"), dict) else {}
    cur = state.data.get("current") if isinstance(state.data.get("current"), dict) else {}
    steps_map = state.data.get("steps") if isinstance(state.data.get("steps"), dict) else {}

    pending = read_pending_budget_override(run_dir) or {}
    raw_pending_ff = pending.get("force_fields") if isinstance(pending.get("force_fields"), Mapping) else None
    legacy_pending_force = bool(pending.get("force", False))

    def _pending_field_force(field_name: str) -> bool:
        if raw_pending_ff is not None:
            return bool(raw_pending_ff.get(field_name, False))
        return legacy_pending_force

    force_fields: dict[str, bool] = {}
    rotation_ceil_h = _rotation_ceiling_hours(state.data)

    target_step_id = step_id
    if step_id is not None and steps_map and step_id not in steps_map:
        raise RunnerError(
            ErrorClass.USAGE,
            f"Unknown --step {step_id!r} for run '{run_key}'; known steps: {', '.join(sorted(steps_map.keys()))}.",
            exit_code=ExitCode.USAGE,
        )
    if target_step_id is None and step_timeout_min is not None:
        active_st = cur.get("active_step")
        if isinstance(active_st, str) and active_st:
            target_step_id = active_st

    eff_cu_budget: float | None = None
    if cu_budget is not None:
        val = float(cu_budget)
        if val <= 0:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --cu-budget {cu_budget}; must be > 0.",
                exit_code=ExitCode.USAGE,
            )
        persisted_cu = float(
            cfg.get("cu_budget") if cfg.get("cu_budget") is not None else (cu_d.get("budget") or 0.0)
        )
        pending_cu = float(pending["cu_budget"]) if pending.get("cu_budget") is not None else 0.0
        base_cu = max(persisted_cu, pending_cu) if pending_cu > 0 else persisted_cu
        if base_cu > 0 and val < base_cu and not force:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Refusing to lower cu_budget ({base_cu:g} -> {val:g}) without --force.",
                exit_code=ExitCode.GUARDRAIL,
                details={"field": "cu_budget", "current": base_cu, "requested": val},
            )
        # Hard guardrail: min_account_balance (NEVER bypassed, even with --force; fail-closed if balance unknown)
        if val > persisted_cu or persisted_cu <= 0:
            _check_min_balance_headroom(requested_cu_budget=val, state_data=state.data, run_dir=run_dir)
        eff_cu_budget = val
        force_fields["cu_budget"] = bool(force)
    elif pending.get("cu_budget") is not None:
        eff_cu_budget = float(pending["cu_budget"])
        force_fields["cu_budget"] = _pending_field_force("cu_budget")

    eff_max_gpu_hours: float | None = None
    if max_gpu_hours is not None:
        val = float(max_gpu_hours)
        if val <= 0:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --max-gpu-hours {max_gpu_hours}; must be > 0.",
                exit_code=ExitCode.USAGE,
            )
        if val > rotation_ceil_h + 1e-9:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Refusing --max-gpu-hours {val:g}h: exceeds hard {rotation_ceil_h:g}h Colab session rotation ceiling.",
                exit_code=ExitCode.GUARDRAIL,
                details={"field": "max_gpu_hours", "requested": val, "rotation_ceiling_hours": rotation_ceil_h},
            )
        persisted_hrs = float(cfg.get("max_gpu_hours") or 0.0)
        pending_hrs = float(pending["max_gpu_hours"]) if pending.get("max_gpu_hours") is not None else 0.0
        base_hrs = max(persisted_hrs, pending_hrs) if pending_hrs > 0 else persisted_hrs
        if base_hrs > 0 and val < base_hrs and not force:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Refusing to lower max_gpu_hours ({base_hrs:g}h -> {val:g}h) without --force.",
                exit_code=ExitCode.GUARDRAIL,
                details={"field": "max_gpu_hours", "current": base_hrs, "requested": val},
            )
        eff_max_gpu_hours = val
        force_fields["max_gpu_hours"] = bool(force)
    elif pending.get("max_gpu_hours") is not None:
        eff_max_gpu_hours = float(pending["max_gpu_hours"])
        force_fields["max_gpu_hours"] = _pending_field_force("max_gpu_hours")

    eff_step_timeout_min: float | None = None
    eff_step_id_out: str | None = target_step_id
    if step_timeout_min is not None:
        val = float(step_timeout_min)
        if val <= 0:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --step-timeout-min {step_timeout_min}; must be > 0.",
                exit_code=ExitCode.USAGE,
            )
        if (val / 60.0) > rotation_ceil_h + 1e-9:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Refusing --step-timeout-min {val:g}m ({val / 60.0:.2f}h): exceeds hard {rotation_ceil_h:g}h "
                "Colab session rotation ceiling.",
                exit_code=ExitCode.GUARDRAIL,
                details={
                    "field": "step_timeout_min",
                    "requested": val,
                    "rotation_ceiling_hours": rotation_ceil_h,
                },
            )
        step_overrides = cfg.get("step_timeout_overrides") if isinstance(cfg.get("step_timeout_overrides"), dict) else {}
        persisted_step_t: float | None = None
        if target_step_id and step_overrides.get(target_step_id) is not None:
            persisted_step_t = float(step_overrides[target_step_id])
        else:
            persisted_step_t = _lookup_plan_step_timeout_min(run_dir, target_step_id)
        pending_step_t: float | None = None
        if pending.get("step_timeout_min") is not None and (
            pending.get("step_id") == target_step_id or target_step_id is None
        ):
            pending_step_t = float(pending["step_timeout_min"])
        candidates = [x for x in (persisted_step_t, pending_step_t) if x is not None]
        base_step_t = max(candidates) if candidates else None
        if base_step_t is not None and val < base_step_t and not force:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Refusing to lower step timeout_min ({base_step_t:g}m -> {val:g}m) without --force.",
                exit_code=ExitCode.GUARDRAIL,
                details={"field": "step_timeout_min", "step_id": target_step_id, "current": base_step_t, "requested": val},
            )
        eff_step_timeout_min = val
        force_fields["step_timeout_min"] = bool(force)
    elif pending.get("step_timeout_min") is not None:
        eff_step_timeout_min = float(pending["step_timeout_min"])
        eff_step_id_out = pending.get("step_id")
        force_fields["step_timeout_min"] = _pending_field_force("step_timeout_min")

    now_iso = utc_now_iso()
    now_ns = time.time_ns()
    override_id = uuid.uuid4().hex[:12]
    payload: dict[str, Any] = {
        "schema_version": 1,
        "override_id": override_id,
        "run_key": run_key,
        "requested_at": now_iso,
        "requested_at_ns": now_ns,
        "cu_budget": eff_cu_budget,
        "max_gpu_hours": eff_max_gpu_hours,
        "step_timeout_min": eff_step_timeout_min,
        "step_id": eff_step_id_out,
        "reason": str(reason or "runtime_extend"),
        "force": bool(force),
        "force_fields": force_fields,
    }
    override_path = write_request_atomic(run_dir / BUDGET_OVERRIDE_FILENAME, payload)
    return {
        "run_key": run_key,
        "state": state.state.value,
        "override_id": override_id,
        "override_path": str(override_path),
        "cu_budget": eff_cu_budget,
        "max_gpu_hours": eff_max_gpu_hours,
        "step_timeout_min": eff_step_timeout_min,
        "step_id": eff_step_id_out,
        "reason": payload["reason"],
        "force": payload["force"],
        "force_fields": force_fields,
        "plan_sha256": state.data.get("plan_sha256"),
        "written": True,
    }


def apply_budget_override_if_present(
    *,
    plan: ExperimentPlan,
    state: StateStore,
    ledger: CULedger,
    run_dir: Path,
    active_step_id: str | None = None,
    attempt_num: int = 0,
    session: str | None = None,
    gpu: str | None = None,
    fallback_balance: float | None = None,
    suppress_fields: set[str] | frozenset[str] = frozenset(),
    status_callback: Callable[[str], None] | None = None,
    observer: Any | None = None,
) -> tuple[ExperimentPlan, dict[str, Any] | None]:
    """Atomically claim and apply `<run_dir>/BUDGET_OVERRIDE.json` in-memory without touching `plan.toml`.

    Returns `(updated_plan, audit_record_or_none)`. Rejects invalid/guardrail-violating payloads safely
    (logging a warning instead of crashing the live GPU run). Any field named in `suppress_fields`
    (e.g. explicit `resume` CLI overrides) takes precedence over stale pending values.
    """
    override_path = run_dir / BUDGET_OVERRIDE_FILENAME
    claimed, data = claim_request_file(override_path)
    if not claimed or data is None:
        return plan, None

    if data.get("_corrupt"):
        msg = f"[mlr] WARNING: ignoring corrupt {BUDGET_OVERRIDE_FILENAME}: {data.get('error')}"
        if status_callback:
            status_callback(msg)
        if observer is not None:
            observer.log_warn(msg)
        ledger.append(
            "budget_override",
            attempt=attempt_num,
            session=session,
            gpu=gpu,
            note=f"rejected corrupt BUDGET_OVERRIDE.json: {data.get('error')}",
        )
        return plan, None

    reason = str(data.get("reason") or "runtime_extend")
    raw_force_fields = data.get("force_fields") if isinstance(data.get("force_fields"), Mapping) else None
    legacy_force = bool(data.get("force", False))

    def _field_force(field_name: str) -> bool:
        if raw_force_fields is not None:
            return bool(raw_force_fields.get(field_name, False))
        return legacy_force

    override_id = str(data.get("override_id") or uuid.uuid4().hex[:12])
    raw_requested_at = data.get("requested_at")
    requested_at = str(raw_requested_at or utc_now_iso())
    raw_req_ns = data.get("requested_at_ns")
    req_ns: int | None = None
    if raw_req_ns is not None:
        try:
            req_ns = int(raw_req_ns)
        except (TypeError, ValueError):
            req_ns = None

    cfg_map = state.data.get("config") if isinstance(state.data.get("config"), Mapping) else {}
    raw_wms = cfg_map.get("resume_override_watermarks")
    watermarks = raw_wms if isinstance(raw_wms, Mapping) else {}

    def _is_field_superseded(field_name: str) -> bool:
        if field_name in suppress_fields:
            return True
        wm = watermarks.get(field_name)
        if not isinstance(wm, Mapping):
            return False
        wm_ns = wm.get("ns")
        if req_ns is not None and wm_ns is not None:
            try:
                return req_ns <= int(wm_ns)
            except (TypeError, ValueError):
                pass
        wm_ts = wm.get("ts")
        if raw_requested_at and wm_ts:
            try:
                return parse_iso_utc(str(raw_requested_at)) <= parse_iso_utc(str(wm_ts))
            except Exception:
                pass
        # Hand-crafted / legacy payload missing timestamp while a resume watermark exists -> treat as stale
        return True

    rotation_ceil_h = _rotation_ceiling_hours(state.data, plan_session_max_hours=plan.session_max_hours)

    new_cu_budget = plan.cu_budget
    new_max_gpu_hours = plan.max_gpu_hours
    new_steps = plan.steps
    changes: dict[str, Any] = {}
    rejected_notes: list[str] = []
    suppressed_notes: list[str] = []

    raw_cu = data.get("cu_budget")
    if raw_cu is not None:
        if _is_field_superseded("cu_budget"):
            suppressed_notes.append(f"cu_budget={raw_cu} superseded by explicit resume override ({plan.cu_budget:g})")
        else:
            try:
                val = float(raw_cu)
                if val <= 0:
                    rejected_notes.append(f"cu_budget={val} <= 0")
                elif val < plan.cu_budget and not _field_force("cu_budget"):
                    rejected_notes.append(f"cu_budget lowering ({plan.cu_budget:g}->{val:g}) requires force")
                else:
                    try:
                        if val > plan.cu_budget:
                            _check_min_balance_headroom(
                                requested_cu_budget=val,
                                state_data=state.data,
                                plan_min_balance=plan.min_account_balance,
                                run_dir=run_dir,
                                ledger=ledger,
                                fallback_balance=fallback_balance,
                            )
                        if abs(val - plan.cu_budget) > 1e-9:
                            changes["cu_budget"] = {"from": float(plan.cu_budget), "to": val}
                            new_cu_budget = val
                    except RunnerError as exc:
                        rejected_notes.append(exc.message)
            except (TypeError, ValueError):
                rejected_notes.append(f"invalid cu_budget={raw_cu!r}")

    raw_hrs = data.get("max_gpu_hours")
    if raw_hrs is not None:
        if _is_field_superseded("max_gpu_hours"):
            suppressed_notes.append(
                f"max_gpu_hours={raw_hrs} superseded by explicit resume override ({plan.max_gpu_hours:g}h)"
            )
        else:
            try:
                val = float(raw_hrs)
                if val <= 0:
                    rejected_notes.append(f"max_gpu_hours={val} <= 0")
                elif val > rotation_ceil_h + 1e-9:
                    rejected_notes.append(
                        f"max_gpu_hours={val:g}h exceeds {rotation_ceil_h:g}h rotation ceiling"
                    )
                elif val < plan.max_gpu_hours and not _field_force("max_gpu_hours"):
                    rejected_notes.append(f"max_gpu_hours lowering ({plan.max_gpu_hours:g}->{val:g}) requires force")
                elif abs(val - plan.max_gpu_hours) > 1e-9:
                    changes["max_gpu_hours"] = {"from": float(plan.max_gpu_hours), "to": val}
                    new_max_gpu_hours = val
            except (TypeError, ValueError):
                rejected_notes.append(f"invalid max_gpu_hours={raw_hrs!r}")

    raw_step_t = data.get("step_timeout_min")
    if raw_step_t is not None:
        try:
            val = float(raw_step_t)
            if val <= 0:
                rejected_notes.append(f"step_timeout_min={val} <= 0")
            elif (val / 60.0) > rotation_ceil_h + 1e-9:
                rejected_notes.append(
                    f"step_timeout_min={val:g}m exceeds {rotation_ceil_h:g}h rotation ceiling"
                )
            else:
                req_sid = str(data.get("step_id") or "").strip() or active_step_id
                target_ids: list[str] = []
                if req_sid:
                    if any(st.id == req_sid for st in plan.steps):
                        target_ids = [req_sid]
                    else:
                        rejected_notes.append(f"unknown step_id={req_sid!r}")
                else:
                    steps_st = state.data.get("steps") or {}
                    target_ids = [
                        st.id for st in plan.steps if (steps_st.get(st.id) or {}).get("status") != "done"
                    ] or [st.id for st in plan.steps]

                if target_ids:
                    rebuilt = []
                    step_changes: dict[str, dict[str, float]] = {}
                    step_force = _field_force("step_timeout_min")
                    for st in new_steps:
                        if st.id in target_ids:
                            if val < st.timeout_min and not step_force:
                                rejected_notes.append(
                                    f"step '{st.id}' timeout_min lowering ({st.timeout_min:g}->{val:g}) requires force"
                                )
                                rebuilt.append(st)
                            else:
                                if abs(val - st.timeout_min) > 1e-9:
                                    step_changes[st.id] = {"from": float(st.timeout_min), "to": val}
                                rebuilt.append(dataclasses.replace(st, timeout_min=val))
                        else:
                            rebuilt.append(st)
                    new_steps = tuple(rebuilt)
                    if step_changes:
                        changes["step_timeout_min"] = step_changes
        except (TypeError, ValueError):
            rejected_notes.append(f"invalid step_timeout_min={raw_step_t!r}")

    if suppressed_notes:
        info_sup = f"[mlr] INFO: BUDGET_OVERRIDE ({override_id}) superseded field(s): {'; '.join(suppressed_notes)}"
        if status_callback:
            status_callback(info_sup)
        if observer is not None:
            observer.log_info(info_sup)

    if rejected_notes:
        warn_msg = f"[mlr] WARNING: BUDGET_OVERRIDE ({override_id}) guardrail rejection(s): {'; '.join(rejected_notes)}"
        if status_callback:
            status_callback(warn_msg)
        if observer is not None:
            observer.log_warn(warn_msg)

    if not changes:
        all_notes = [*suppressed_notes, *rejected_notes]
        if all_notes:
            ledger.append(
                "budget_override",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                note=f"ignored id={override_id}: {'; '.join(all_notes)}",
            )
        return plan, None

    # Update in-memory plan WITHOUT altering plan.raw_toml / plan.raw_bytes / plan.plan_sha256
    updated_plan = dataclasses.replace(
        plan,
        cu_budget=new_cu_budget,
        max_gpu_hours=new_max_gpu_hours,
        steps=new_steps,
    )

    applied_at = utc_now_iso()
    cfg = state.data.setdefault("config", {})
    cfg["cu_budget"] = float(new_cu_budget)
    cfg["max_gpu_hours"] = float(new_max_gpu_hours)
    if "step_timeout_min" in changes:
        ov_steps = cfg.setdefault("step_timeout_overrides", {})
        for sid, ch in changes["step_timeout_min"].items():
            ov_steps[sid] = float(ch["to"])

    cu_block = state.data.setdefault("cu", {})
    cu_block["budget"] = float(new_cu_budget)

    audit_record: dict[str, Any] = {
        "override_id": override_id,
        "requested_at": requested_at,
        "applied_at": applied_at,
        "reason": reason,
        "force": any(_field_force(k) for k in changes),
        "changes": changes,
    }
    if rejected_notes:
        audit_record["partial_rejections"] = rejected_notes
    if suppressed_notes:
        audit_record["superseded_fields"] = suppressed_notes

    state.data.setdefault("budget_overrides", []).append(audit_record)
    state.save()

    summary_parts: list[str] = []
    if "cu_budget" in changes:
        c = changes["cu_budget"]
        summary_parts.append(f"cu_budget {c['from']:g}->{c['to']:g}")
    if "max_gpu_hours" in changes:
        c = changes["max_gpu_hours"]
        summary_parts.append(f"max_gpu_hours {c['from']:g}h->{c['to']:g}h")
    if "step_timeout_min" in changes:
        for sid, c in changes["step_timeout_min"].items():
            summary_parts.append(f"step[{sid}].timeout_min {c['from']:g}m->{c['to']:g}m")
    summary_str = ", ".join(summary_parts)

    ledger.append(
        "budget_override",
        attempt=attempt_num,
        session=session,
        gpu=gpu,
        balance=cu_block.get("last_balance"),
        rate_per_hr=cu_block.get("last_api_rate_per_hr"),
        active_assignments=cu_block.get("last_active_assignments"),
        own_sessions=1 if session else 0,
        note=f"applied id={override_id} ({summary_str}) reason={reason}",
    )
    info_msg = f"[mlr] BUDGET_OVERRIDE applied ({override_id}): {summary_str} (reason={reason})"
    if status_callback:
        status_callback(info_msg)
    if observer is not None:
        observer.log_info(info_msg)
    return updated_plan, audit_record


# ---------------------------------------------------------------- Backlog #1: HANDOFF_OVERRIDE.json (`set-handoff`)


def read_handoff_override(run_dir: Path) -> dict[str, Any] | None:
    """Read and validate `<run_dir>/HANDOFF_OVERRIDE.json` (returns None if absent or invalid)."""
    path = run_dir / HANDOFF_OVERRIDE_FILENAME
    exists, data, _err = read_json_file_retry(path, retries=3, delay_s=0.05)
    if not exists or not isinstance(data, dict):
        return None
    action = str(data.get("action") or "").strip().lower()
    if action == "cancel":
        return {
            "action": "cancel",
            "on_done": "teardown",
            "reason": str(data.get("reason") or "runtime_cancel_handoff"),
            "requested_at": data.get("requested_at"),
        }
    if action == "enable":
        raw_win = data.get("window_min")
        try:
            win_min = float(raw_win)
        except (TypeError, ValueError):
            return None
        if win_min <= 0 or win_min > MAX_HANDOFF_TIMEOUT_MIN:
            return None
        return {
            "action": "enable",
            "on_done": "handoff",
            "window_min": round(win_min, 4),
            "reason": str(data.get("reason") or "runtime_set_handoff"),
            "requested_at": data.get("requested_at"),
        }
    return None


def submit_handoff_override(
    *,
    run_key: str,
    state_root: Path,
    window: str | float | int | None = None,
    cancel: bool = False,
    reason: str = "runtime_set_handoff",
) -> dict[str, Any]:
    """Atomically write or remove `<run_dir>/HANDOFF_OVERRIDE.json` (hard ceiling `<= 15m`)."""
    if cancel and window is not None:
        raise RunnerError(
            ErrorClass.USAGE,
            "Cannot combine --window with --cancel.",
            exit_code=ExitCode.USAGE,
        )

    run_dir = Path(state_root) / "runs" / run_key
    sp = run_dir / "run_state.json"
    if not sp.is_file():
        raise RunnerError(
            ErrorClass.NOT_FOUND,
            f"Run state not found for '{run_key}'.",
            exit_code=ExitCode.NOT_FOUND,
        )
    state = StateStore.load(sp)
    if state.state in TERMINAL_STATES or state.state == RunState.TEARDOWN:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot modify handoff policy for run '{run_key}' in state '{state.state.value}'.",
            exit_code=ExitCode.GUARDRAIL,
            details={"run_key": run_key, "state": state.state.value},
        )

    override_path = run_dir / HANDOFF_OVERRIDE_FILENAME
    cfg = state.data.get("config") if isinstance(state.data.get("config"), dict) else {}
    base_on_done = str(cfg.get("on_done") or DEFAULT_ON_DONE).strip().lower()
    now_iso = utc_now_iso()

    if cancel:
        # Always write an explicit atomic cancel marker (even when base on_done="teardown") so that
        # if the runner ALREADY read an earlier "enable" override right before transitioning into
        # HANDOFF_WAIT, its pre-transition & per-poll cancel checks observe `action="cancel"` and
        # abort waiting immediately instead of sitting idle for the entire window!
        cancel_payload = {
            "schema_version": 1,
            "run_key": run_key,
            "action": "cancel",
            "on_done": "teardown",
            "reason": str(reason or "runtime_cancel_handoff"),
            "requested_at": now_iso,
        }
        write_request_atomic(override_path, cancel_payload)
        return {
            "run_key": run_key,
            "state": state.state.value,
            "action": "cancelled",
            "on_done": "teardown",
            "override_path": str(override_path),
            "override_removed": False,
            "cancel_marker_written": True,
            "reason": cancel_payload["reason"],
        }

    # Enable interactive HANDOFF_WAIT (hard ceiling <= 15m enforced by parse_handoff_window_min)
    eff_window_min = (
        parse_handoff_window_min(window) if window is not None else float(DEFAULT_HANDOFF_TIMEOUT_MIN)
    )
    payload = {
        "schema_version": 1,
        "run_key": run_key,
        "action": "enable",
        "on_done": "handoff",
        "window_min": eff_window_min,
        "reason": str(reason or "runtime_set_handoff"),
        "requested_at": now_iso,
    }
    write_request_atomic(override_path, payload)
    listener_ok = handoff_listener_alive(Path(state_root), run_key)
    return {
        "run_key": run_key,
        "state": state.state.value,
        "action": "enabled",
        "on_done": "handoff",
        "window_min": eff_window_min,
        "override_path": str(override_path),
        "reason": payload["reason"],
        "listener_alive": listener_ok,
        "plan_sha256": state.data.get("plan_sha256"),
    }
