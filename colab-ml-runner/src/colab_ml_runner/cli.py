"""Typer CLI for colab-ml-runner with unified JSON output and ExitCode 0-10."""

from __future__ import annotations

import dataclasses
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import typer

from colab_ml_runner.adapters.bridge import BridgeAdapter
from colab_ml_runner.adapters.git import GitAdapter
from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.advise import generate_advice
from colab_ml_runner.errors import (
    ErrorClass,
    ExitCode,
    RunnerError,
    emit_json,
    make_error_payload,
    make_success_payload,
)
from colab_ml_runner.guards import make_run_key, validate_gpu_priority
from colab_ml_runner.handoff import (
    HANDOFF_POLICIES,
    HARD_SESSION_ROTATION_CEILING_H,
    is_session_owned_by_other_live_run,
    parse_handoff_window_min,
)
from colab_ml_runner.hot_patch import (
    HOLD_POLICIES,
    MAX_HOLD_TIMEOUT_MIN,
    prepare_and_submit_patch,
    submit_release,
)
from colab_ml_runner.ledger import CULedger, settle_usage
from colab_ml_runner.manifest import verify_output_dir
from colab_ml_runner.observability import (
    RunObserver,
    diagnose_all,
    diagnose_run,
    log_cli_error,
    parse_duration_s,
)
from colab_ml_runner.plan import ExperimentPlan, collect_plan_warnings, load_plan, render_default_plan_toml
from colab_ml_runner.runtime_overrides import (
    apply_cli_overrides_to_plan,
    read_handoff_override,
    read_pending_budget_override,
    restore_plan_from_state,
    submit_budget_override,
    submit_handoff_override,
)
from colab_ml_runner.stages import RunOrchestrator, default_state_root, sweep_orphans
from colab_ml_runner.state import (
    TERMINAL_STATES,
    RunState,
    StateStore,
    parse_iso_utc,
    resolve_colab_config,
    utc_now_iso,
)
from colab_ml_runner.telemetry import backfill_telemetry, safe_upsert_telemetry, summarize_telemetry
from colab_ml_runner.wait_event import DEFAULT_UNTIL, parse_until, parse_until_alert, wait_for_state

app = typer.Typer(
    name="colab-ml-runner",
    help="Reproducible Colab ML experiment orchestrator with 5-layer GPU teardown guarantee.",
    no_args_is_help=True,
    add_completion=False,
)
telemetry_app = typer.Typer(
    name="telemetry",
    help="Manage persistent sliding-window billing & queue telemetry (telemetry.jsonl).",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(telemetry_app, name="telemetry")


def _execute(
    cmd_name: str,
    as_json: bool,
    verbose: bool,
    fn: Callable[[], dict[str, Any]],
    *,
    state_dir: Path | None = None,
) -> None:
    t0 = time.monotonic()
    try:
        data = fn()
        if as_json:
            emit_json(make_success_payload(cmd_name, data, time.monotonic() - t0))
        else:
            sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        raise typer.Exit(code=int(ExitCode.OK))
    except typer.Exit:
        raise
    except RunnerError as exc:
        if not getattr(exc, "_mlr_logged_to_run", False):
            log_cli_error(state_dir or default_state_root(), cmd=cmd_name, exc=exc, argv=sys.argv)
        if as_json:
            emit_json(make_error_payload(cmd_name, exc.error_class, exc.message, exc.retryable, data=exc.details or None))
        else:
            sys.stderr.write(f"[{exc.error_class.value}] {exc.message}\n")
        if verbose:
            import traceback

            traceback.print_exc(file=sys.stderr)
        raise typer.Exit(code=int(exc.exit_code))
    except Exception as exc:
        if not getattr(exc, "_mlr_logged_to_run", False):
            log_cli_error(state_dir or default_state_root(), cmd=cmd_name, exc=exc, argv=sys.argv)
        if as_json:
            emit_json(make_error_payload(cmd_name, ErrorClass.UNKNOWN, str(exc), False))
        else:
            sys.stderr.write(f"[UNKNOWN] {exc}\n")
        if verbose:
            import traceback

            traceback.print_exc(file=sys.stderr)
        raise typer.Exit(code=int(ExitCode.UNKNOWN))


def _state_path_for(run_key: str, state_dir: Path | None = None) -> Path:
    root = state_dir or default_state_root()
    return root / "runs" / run_key / "run_state.json"


def _resolve_cli_colab_config(
    colab_config: str | None,
    state_data: dict[str, Any] | None = None,
) -> str | None:
    resolved, note = resolve_colab_config(colab_config, state_data)
    if note:
        sys.stderr.write(note + "\n")
    return resolved


@app.command("init")
def cmd_init(
    task: str = typer.Option(..., "--task", "-t", help="Experiment task name (e.g. llm-bench)."),
    out: Path = typer.Option(Path("plan.toml"), "--out", "-o", help="Destination plan.toml path."),
    force: bool = typer.Option(False, "--force", help="Overwrite existing plan.toml."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Generate a starter plan.toml for an experiment task."""

    def _run() -> dict[str, Any]:
        if out.exists() and not force:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"File already exists: {out}. Pass --force to overwrite.",
                exit_code=ExitCode.GUARDRAIL,
            )
        content = render_default_plan_toml(task)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content, encoding="utf-8", newline="\n")
        return {"task": task, "path": str(out.resolve())}

    _execute("init", as_json, verbose, _run)


@app.command("validate")
def cmd_validate(
    plan_path: Path = typer.Argument(..., help="Path to plan.toml."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Validate plan.toml against plan.schema.json and runner guardrails."""

    def _run() -> dict[str, Any]:
        plan = load_plan(plan_path)
        warnings = collect_plan_warnings(plan)
        if not as_json:
            for w in warnings:
                sys.stderr.write(f"[WARN:{w['code']}] {w['message']}\n")
        return {
            "valid": True,
            "task": plan.task,
            "plan_sha256": plan.plan_sha256,
            "steps": len(plan.steps),
            "inputs": len(plan.inputs),
            "gpu_priority": list(plan.gpu_priority),
            "warnings": warnings,
        }

    _execute("validate", as_json, verbose, _run)


@app.command("run")
def cmd_run(
    plan_path: Path = typer.Argument(..., help="Path to plan.toml."),
    gpu_priority: str | None = typer.Option(None, "--gpu-priority", help="Override comma-separated GPU priority."),
    cu_budget: float | None = typer.Option(None, "--cu-budget", help="Override CU budget."),
    max_gpu_hours: float | None = typer.Option(None, "--max-gpu-hours", help="Override max GPU wall hours."),
    allow_dirty: bool = typer.Option(False, "--allow-dirty", help="Allow dirty git tree (saves patch + sha256)."),
    create_branch: bool = typer.Option(False, "--create-branch", help="Auto-create exp/<task>-<yyyymmdd> branch."),
    push_branch: bool = typer.Option(False, "--push-branch", help="Opt-in push of exp/* branch after owner check."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Run preflight checks only without provisioning VMs."),
    skip_local_smoke: bool = typer.Option(
        False,
        "--skip-local-smoke",
        help="Skip the plan's [smoke].local_cmd PREFLIGHT check (recorded in run_state.json and the CU ledger).",
    ),
    on_step_fail: str | None = typer.Option(
        None,
        "--on-step-fail",
        help="Override failure policy ('teardown' | 'hold'). 'hold' requires an active wait-event listener.",
    ),
    hold_timeout_min: float | None = typer.Option(
        None,
        "--hold-timeout-min",
        help="Override max hold window in minutes (hard-capped at 15 min).",
    ),
    on_done: str | None = typer.Option(
        None,
        "--on-done",
        help="Override post-COLLECTING VM policy ('teardown' | 'handoff').",
    ),
    handoff_window: str | None = typer.Option(
        None,
        "--handoff-window",
        help="Hold warm VM in HANDOFF_WAIT after DONE for up to this window (e.g. '10m', '300s', '10'; cap 15m; implies --on-done handoff).",
    ),
    reuse_vm_from: str | None = typer.Option(
        None,
        "--reuse-vm-from",
        help="Reuse the live warm GPU VM handed off by <run_key> (pre-queue while running or claim in HANDOFF_WAIT).",
    ),
    report_every: str = typer.Option("15m", "--report-every", help="Progress log interval."),
    colab_config: str | None = typer.Option(
        None,
        "--colab-config",
        help="Path to isolated colab-cli config JSON (overrides $COLAB_CLI_CONFIG; persisted in run_state.json).",
    ),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Run an experiment plan end-to-end (Stage 0 -> Stage 1 -> Stage 2)."""

    def _run() -> dict[str, Any]:
        plan = load_plan(plan_path)
        plan, launch_overrides = apply_cli_overrides_to_plan(
            plan,
            gpu_priority=gpu_priority,
            cu_budget=cu_budget,
            max_gpu_hours=max_gpu_hours,
            on_step_fail=on_step_fail,
            hold_timeout_min=hold_timeout_min,
            on_done=on_done,
            handoff_window=handoff_window,
        )

        report_every_s = parse_duration_s(report_every)
        eff_colab_cfg = _resolve_cli_colab_config(colab_config)
        orch = RunOrchestrator(
            operator=OperatorAdapter(colab_config=eff_colab_cfg),
            bridge=BridgeAdapter(colab_config=eff_colab_cfg, backend=plan.transfer_backend),
            git=GitAdapter(),
            state_root=state_dir,
            report_every_s=report_every_s,
            status_callback=lambda msg: sys.stderr.write(msg + "\n"),
        )
        return orch.run(
            plan,
            allow_dirty=allow_dirty,
            create_branch=create_branch,
            push_branch=push_branch,
            dry_run=dry_run,
            skip_local_smoke=skip_local_smoke,
            reuse_vm_from=reuse_vm_from,
            launch_overrides=launch_overrides or None,
        )

    _execute("run", as_json, verbose, _run, state_dir=state_dir)


@app.command("resume")
def cmd_resume(
    run_key: str = typer.Argument(..., help="Existing run_key (<task>-<commit12>)."),
    plan_path: Path | None = typer.Option(None, "--plan", help="Optional plan.toml path (defaults to run dir copy)."),
    gpu_override: str | None = typer.Option(
        None,
        "--gpu-override",
        help="Override GPU priority (comma-separated, e.g. A100 or G4,A100) without modifying plan SHA.",
    ),
    cu_budget: float | None = typer.Option(None, "--cu-budget", help="Optional explicit CU budget override on resume."),
    max_gpu_hours: float | None = typer.Option(
        None, "--max-gpu-hours", help="Optional explicit max GPU hours override on resume."
    ),
    on_step_fail: str | None = typer.Option(
        None, "--on-step-fail", help="Optional explicit failure policy override ('teardown' | 'hold')."
    ),
    hold_timeout_min: float | None = typer.Option(
        None, "--hold-timeout-min", help="Optional explicit hold timeout override in minutes (<= 15)."
    ),
    on_done: str | None = typer.Option(
        None, "--on-done", help="Optional explicit post-COLLECTING policy override ('teardown' | 'handoff')."
    ),
    handoff_window: str | None = typer.Option(
        None,
        "--handoff-window",
        help="Optional explicit HANDOFF_WAIT window override on resume (e.g. '10m'; cap 15m; implies --on-done handoff).",
    ),
    force: bool = typer.Option(False, "--force", help="Override an active lock held by another process."),
    report_every: str = typer.Option("15m", "--report-every", help="Progress log interval."),
    colab_config: str | None = typer.Option(
        None,
        "--colab-config",
        help="Override colab-cli config JSON (defaults to run's persisted colab_config).",
    ),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Resume an interrupted or AWAITING_DECISION run, restoring persisted overrides and reattaching live sessions."""

    def _run() -> dict[str, Any]:
        sp = _state_path_for(run_key, state_dir)
        if not sp.is_file():
            raise RunnerError(ErrorClass.NOT_FOUND, f"Run state not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)
        state = StateStore.load(sp)
        p_path = plan_path or (sp.parent / "plan.toml")
        base_plan = load_plan(p_path)
        restored_plan = restore_plan_from_state(base_plan, state.data)
        plan, resume_overrides = apply_cli_overrides_to_plan(
            restored_plan,
            cu_budget=cu_budget,
            max_gpu_hours=max_gpu_hours,
            on_step_fail=on_step_fail,
            hold_timeout_min=hold_timeout_min,
            on_done=on_done,
            handoff_window=handoff_window,
        )
        override_list = validate_gpu_priority(gpu_override.split(",")) if gpu_override else None
        report_every_s = parse_duration_s(report_every)
        eff_colab_cfg = _resolve_cli_colab_config(colab_config, state.data)
        eff_backend = plan.transfer_backend or (state.data.get("config") or {}).get("transfer_backend")
        orch = RunOrchestrator(
            operator=OperatorAdapter(colab_config=eff_colab_cfg),
            bridge=BridgeAdapter(colab_config=eff_colab_cfg, backend=eff_backend),
            git=GitAdapter(),
            state_root=state_dir,
            report_every_s=report_every_s,
            status_callback=lambda msg: sys.stderr.write(msg + "\n"),
        )
        return orch.run(
            plan,
            resume_state=state,
            force_resume=force,
            gpu_override=override_list,
            resume_overrides=resume_overrides or None,
        )

    _execute("resume", as_json, verbose, _run, state_dir=state_dir)


@app.command("skip-step")
def cmd_skip_step(
    run_key: str = typer.Argument(..., help="Run key (<task>-<commit12>)."),
    step_id: str | None = typer.Option(None, "--step", help="Optional specific step_id to skip (defaults to active step)."),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Write cooperative SKIP_STEP sentinel so the running step saves via STOP -> exit 75 and is marked done."""

    def _run() -> dict[str, Any]:
        sp = _state_path_for(run_key, state_dir)
        if not sp.is_file():
            raise RunnerError(ErrorClass.NOT_FOUND, f"Run state not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)
        skip_file = sp.parent / "SKIP_STEP"
        payload = {"requested_at": utc_now_iso(), "step_id": step_id}
        skip_file.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        return {
            "run_key": run_key,
            "skip_file": str(skip_file),
            "step_id": step_id,
            "cooperative_sentinel_written": True,
        }

    _execute("skip-step", as_json, verbose, _run, state_dir=state_dir)


@app.command("advise")
def cmd_advise(
    plan_path: Path = typer.Argument(..., help="Path to plan.toml."),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory for historical stats."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Generate 2-3 structured GPU selection option cards using hardware catalog + historical ledger stats."""

    def _run() -> dict[str, Any]:
        plan = load_plan(plan_path)
        return generate_advice(plan, state_root=state_dir)

    _execute("advise", as_json, verbose, _run, state_dir=state_dir)


@app.command("status")
def cmd_status(
    run_key: str = typer.Argument(..., help="Run key (<task>-<commit12>)."),
    remote: bool = typer.Option(False, "--remote", help="Also query live remote job progress via operator."),
    colab_config: str | None = typer.Option(
        None,
        "--colab-config",
        help="Override colab-cli config JSON for --remote (defaults to run's persisted colab_config).",
    ),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Inspect run status (non-blocking; reads local run_state.json unless --remote is passed)."""

    def _run() -> dict[str, Any]:
        sp = _state_path_for(run_key, state_dir)
        if not sp.is_file():
            raise RunnerError(ErrorClass.NOT_FOUND, f"Run state not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)
        state = StateStore.load(sp)
        cfg = state.data.get("config") or {}
        cu_st = state.data.get("cu") if isinstance(state.data.get("cu"), dict) else {}
        cu_view = {
            **cu_st,
            "mode": cu_st.get("mode", "per_vm"),
            "cu_own_est": cu_st.get("consumed_own_est", cu_st.get("consumed_total")),
            "account_delta": cu_st.get("account_delta_total"),
            "rate_source": cu_st.get("rate_source"),
            "active_assignments": cu_st.get("last_active_assignments"),
            "last_balance": cu_st.get("last_balance"),
            "last_api_rate_per_hr": cu_st.get("last_api_rate_per_hr"),
            "untracked_vm_burn_active": bool(cu_st.get("untracked_vm_burn_active", False)),
            "untracked_vm_burn_warnings": int(cu_st.get("untracked_vm_burn_warnings") or 0),
        }
        out: dict[str, Any] = {
            "run_key": state.run_key,
            "state": state.state.value,
            "current": state.data.get("current"),
            "steps": state.data.get("steps"),
            "cu": cu_view,
            "teardown": state.data.get("teardown"),
            "gpu_history": state.data.get("gpu_history", []),
            "budget_overrides": state.data.get("budget_overrides", []),
            "pending_budget_override": read_pending_budget_override(sp.parent),
            "pending_handoff_override": read_handoff_override(sp.parent),
            "hold": state.data.get("hold"),
            "handoff": state.data.get("handoff"),
            "reused_vm_from": state.data.get("reused_vm_from"),
            "handed_off_to": state.data.get("handed_off_to"),
            "code_revisions": state.data.get("code_revisions"),
            "mixed_code_revisions": bool(state.data.get("mixed_code_revisions", False)),
            "colab_config": cfg.get("colab_config"),
            "colab_config_name": cfg.get("colab_config_name"),
        }
        if remote:
            cur = state.data.get("current") or {}
            if cur.get("session") and cur.get("active_job"):
                eff_colab_cfg = _resolve_cli_colab_config(colab_config, state.data)
                op = OperatorAdapter(colab_config=eff_colab_cfg)
                out["remote_progress"] = op.job_progress(session=cur["session"], job=cur["active_job"])
        return out

    _execute("status", as_json, verbose, _run, state_dir=state_dir)


@app.command("wait-event")
def cmd_wait_event(
    run_key: str | None = typer.Argument(None, help="Run key (<task>-<commit12>). Optional when --plan is given."),
    plan_path: Path | None = typer.Option(
        None, "--plan", help="Derive run_key from plan.task + current git HEAD (same rule as `run`)."
    ),
    until: str = typer.Option(
        ",".join(DEFAULT_UNTIL),
        "--until",
        help="Comma-separated states to wake on. Terminal states (DONE/FAILED/ABORTED) always end the wait.",
    ),
    until_alert: str | None = typer.Option(
        None,
        "--until-alert",
        help="Comma-separated health alert codes to wake on without stopping GPU (cpu_stall,gpu_idle_chatty,ram_high,all).",
    ),
    after_alert_seq: int = typer.Option(
        0,
        "--after-alert-seq",
        help="Only wake on --until-alert entries with seq > this value (pass previous alert_seq to resume watching).",
    ),
    timeout: str = typer.Option("0", "--timeout", help="Max wait (e.g. 30m, 6h); 0 = no limit (exit 10 on timeout)."),
    poll: str = typer.Option("2s", "--poll", help="Polling interval for run_state.json."),
    appear_timeout: str = typer.Option(
        "120s", "--appear-timeout", help="How long to wait for run_state.json to appear (exit 5 after)."
    ),
    require_change: bool = typer.Option(
        False,
        "--require-change",
        help="Ignore the state seen at start until it changes (use when re-running a run_key with a stale terminal state).",
    ),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Block (read-only, never touches the GPU) until a run reaches --until or ends, then exit to wake the caller.

    While waiting it refreshes a listener heartbeat under <state_dir>/listeners/<run_key>/ so the runner can
    tell that an agent/human is watching.
    """

    def _run() -> dict[str, Any]:
        key = run_key
        if not key:
            if plan_path is None:
                raise RunnerError(ErrorClass.USAGE, "Provide RUN_KEY or --plan.", exit_code=ExitCode.USAGE)
            plan = load_plan(plan_path)
            key = make_run_key(plan.task, GitAdapter().head_sha()[:12])
        until_states = parse_until(until)
        until_alerts = parse_until_alert(until_alert)
        root = state_dir or default_state_root()
        return wait_for_state(
            _state_path_for(key, state_dir),
            run_key=key,
            state_root=root,
            until=until_states,
            until_alert=until_alerts,
            after_alert_seq=after_alert_seq,
            timeout_s=parse_duration_s(timeout),
            poll_s=parse_duration_s(poll),
            appear_timeout_s=parse_duration_s(appear_timeout),
            require_change=require_change,
        )

    _execute("wait-event", as_json, verbose, _run, state_dir=state_dir)


@app.command("patch")
def cmd_patch(
    run_key: str = typer.Argument(..., help="Run key (<task>-<commit12>) currently in HOLDING state."),
    test_cmd: str = typer.Option(
        ...,
        "--test-cmd",
        help="Gate 1 required local test command (must exit 0; command & output SHA256 recorded in code_revisions).",
    ),
    smoke_cmd: str | None = typer.Option(
        None,
        "--smoke-cmd",
        help="Gate 1 local smoke command (defaults to plan [smoke].local_cmd; required if plan has none).",
    ),
    test_timeout_min: float = typer.Option(15.0, "--test-timeout-min", help="Local test verification timeout (min)."),
    smoke_timeout_min: float | None = typer.Option(
        None, "--smoke-timeout-min", help="Local smoke verification timeout (min; defaults to plan [smoke].local_timeout_min)."
    ),
    from_step: str | None = typer.Option(
        None,
        "--from-step",
        help="Optional step ID to reset and re-run from (defaults to the failed step).",
    ),
    allow_mixed_revisions: bool = typer.Option(
        False,
        "--allow-mixed-revisions",
        help="Gate 4 override: allow keeping done steps whose code_paths overlap the patch diff (marks mixed_code_revisions=true).",
    ),
    allow_config_change: bool = typer.Option(
        False,
        "--allow-config-change",
        help="Gate 5 override: allow config file changes (configs/*.yaml etc.) and record in manifest.",
    ),
    i_know: bool = typer.Option(
        False,
        "--i-know",
        help="Gate 1 override: acknowledge relaxation patterns (e.g. strict=False, except: pass) in diff and record in manifest.",
    ),
    wait: str = typer.Option(
        "120s",
        "--wait",
        help="Wait up to this duration for the runner to accept/reject the patch (0 = return immediately after submitting).",
    ),
    plan_path: Path | None = typer.Option(None, "--plan", help="Optional plan.toml path (defaults to run dir copy)."),
    repo_dir: Path | None = typer.Option(None, "--repo-dir", help="Git repository directory (defaults to cwd)."),
    colab_config: str | None = typer.Option(
        None,
        "--colab-config",
        help="Override colab-cli config JSON (defaults to run's persisted colab_config).",
    ),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Validate Commit-Only hot-patch gates locally, upload new code tar to Drive, and write PATCH_REQUEST.json.

    Never touches the Colab VM directly; the live runner in HOLDING claims and applies the request atomically.
    """

    def _run() -> dict[str, Any]:
        root = state_dir or default_state_root()
        sp = _state_path_for(run_key, state_dir)
        if not sp.is_file():
            raise RunnerError(ErrorClass.NOT_FOUND, f"Run state not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)
        state = StateStore.load(sp)
        p_path = plan_path or (sp.parent / "plan.toml")
        plan = load_plan(p_path)
        eff_colab_cfg = _resolve_cli_colab_config(colab_config, state.data)
        eff_backend = plan.transfer_backend or (state.data.get("config") or {}).get("transfer_backend")
        return prepare_and_submit_patch(
            run_key=run_key,
            state_root=root,
            git=GitAdapter(repo_dir=repo_dir),
            bridge=BridgeAdapter(colab_config=eff_colab_cfg, backend=eff_backend),
            plan=plan,
            test_cmd=test_cmd,
            smoke_cmd=smoke_cmd,
            test_timeout_min=test_timeout_min,
            smoke_timeout_min=smoke_timeout_min,
            from_step=from_step,
            allow_mixed_revisions=allow_mixed_revisions,
            allow_config_change=allow_config_change,
            i_know=i_know,
            plan_source_path=plan_path,
            wait_timeout_s=parse_duration_s(wait),
        )

    _execute("patch", as_json, verbose, _run, state_dir=state_dir)


@app.command("release")
def cmd_release(
    run_key: str = typer.Argument(..., help="Run key (<task>-<commit12>) currently in HOLDING or HANDOFF_WAIT state."),
    reason: str = typer.Option("user_release", "--reason", help="Optional release reason recorded in run_state & ledger."),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Request immediate GPU release for a run in HOLDING or HANDOFF_WAIT (writes RELEASE_REQUEST.json; never touches GPU directly)."""

    def _run() -> dict[str, Any]:
        root = state_dir or default_state_root()
        return submit_release(run_key=run_key, state_root=root, reason=reason)

    _execute("release", as_json, verbose, _run, state_dir=state_dir)


@app.command("extend")
def cmd_extend(
    run_key: str = typer.Argument(..., help="Run key (<task>-<commit12>) of a live or paused run."),
    cu_budget: float | None = typer.Option(
        None,
        "--cu-budget",
        help="New effective CU budget (raises by default; lowering requires --force; respects min_account_balance).",
    ),
    max_gpu_hours: float | None = typer.Option(
        None,
        "--max-gpu-hours",
        help=f"New effective max GPU hours (raises by default; lowering requires --force; hard cap <= {HARD_SESSION_ROTATION_CEILING_H:g}h).",
    ),
    step_timeout_min: int | None = typer.Option(
        None,
        "--step-timeout-min",
        help=f"New effective step timeout in minutes (raises by default; lowering requires --force; hard cap <= {HARD_SESSION_ROTATION_CEILING_H:g}h).",
    ),
    step_id: str | None = typer.Option(
        None,
        "--step",
        help="Optional target step_id for --step-timeout-min (defaults to active step, or pending steps if none active).",
    ),
    reason: str = typer.Option("runtime_extend", "--reason", help="Audit reason recorded in cu_ledger.jsonl and run_state.json."),
    force: bool = typer.Option(
        False,
        "--force",
        help=f"Allow lowering limits (still enforces min_account_balance and {HARD_SESSION_ROTATION_CEILING_H:g}h ceiling).",
    ),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Atomically write BUDGET_OVERRIDE.json so a live run updates cu_budget / max_gpu_hours / step.timeout_min without mutating plan.toml."""

    def _run() -> dict[str, Any]:
        root = state_dir or default_state_root()
        return submit_budget_override(
            run_key=run_key,
            state_root=root,
            cu_budget=cu_budget,
            max_gpu_hours=max_gpu_hours,
            step_timeout_min=step_timeout_min,
            step_id=step_id,
            reason=reason,
            force=force,
        )

    _execute("extend", as_json, verbose, _run, state_dir=state_dir)


@app.command("set-handoff")
def cmd_set_handoff(
    run_key: str = typer.Argument(..., help="Run key (<task>-<commit12>) of an active run."),
    window: str | None = typer.Option(
        None,
        "--window",
        help="Hold warm VM in HANDOFF_WAIT after COLLECTING for up to this window (e.g. '10m', '300s'; default 10m; cap <= 15m).",
    ),
    cancel: bool = typer.Option(
        False,
        "--cancel",
        help="Revoke post-COLLECTING handoff (removes/cancels HANDOFF_OVERRIDE.json so run tears down normally).",
    ),
    reason: str = typer.Option("runtime_set_handoff", "--reason", help="Audit reason recorded in run_state & ledger."),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Atomically write/remove HANDOFF_OVERRIDE.json so a running on_done='teardown' run can enter interactive HANDOFF_WAIT (<= 15m)."""

    def _run() -> dict[str, Any]:
        root = state_dir or default_state_root()
        return submit_handoff_override(
            run_key=run_key,
            state_root=root,
            window=window,
            cancel=cancel,
            reason=reason,
        )

    _execute("set-handoff", as_json, verbose, _run, state_dir=state_dir)


@app.command("abort")
def cmd_abort(
    run_key: str = typer.Argument(..., help="Run key (<task>-<commit12>)."),
    grace: str = typer.Option("120s", "--grace", help="Grace period before force-stopping active job."),
    force: bool = typer.Option(False, "--force", help="Force immediate destructive abort even if a live runner holds a fresh lock."),
    colab_config: str | None = typer.Option(
        None,
        "--colab-config",
        help="Override colab-cli config JSON (defaults to run's persisted colab_config).",
    ),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Gracefully abort a run: write cooperative ABORT sentinel, or kill job & stop VM if unlocked/--force."""

    def _run() -> dict[str, Any]:
        sp = _state_path_for(run_key, state_dir)
        if not sp.is_file():
            raise RunnerError(ErrorClass.NOT_FOUND, f"Run state not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)
        state = StateStore.load(sp)
        # P1-7: Write cooperative ABORT sentinel so an active runner soft-stops cleanly without racing
        abort_file = sp.parent / "ABORT"
        abort_file.write_text(
            json.dumps({"requested_at": utc_now_iso(), "grace": grace, "force": force}) + "\n",
            encoding="utf-8",
        )
        if not force:
            try:
                state.check_active_lock_conflict(force=False)
            except RunnerError as exc:
                raise RunnerError(
                    ErrorClass.GUARDRAIL,
                    f"{exc.message} Wrote cooperative abort sentinel '{abort_file}' so the active runner will soft-stop cleanly.",
                    exit_code=ExitCode.GUARDRAIL,
                    details={"abort_file": str(abort_file), "cooperative_sentinel_written": True},
                ) from exc

        eff_colab_cfg = _resolve_cli_colab_config(colab_config, state.data)
        op = OperatorAdapter(colab_config=eff_colab_cfg)
        ledger = CULedger(sp.parent / "cu_ledger.jsonl", run_key)
        abort_obs = RunObserver(run_key=run_key, state_root=state_dir or default_state_root())
        abort_obs.bind_run_dir(sp.parent, run_key=run_key, is_resume=False)
        cur = state.data.get("current") or {}
        sess = cur.get("session")
        root_abort = state_dir or default_state_root()
        handed_to = state.data.get("handed_off_to") or (state.data.get("teardown") or {}).get("handed_off_to")
        if sess and (
            handed_to
            or is_session_owned_by_other_live_run(root_abort, session=sess, exclude_run_key=run_key)
        ):
            # Never stop a VM that has already been handed off to another live run
            sess = None
        job = cur.get("active_job")
        att_num = int(cur.get("attempt") or 0)
        gpu = cur.get("gpu")
        if sess and job:
            try:
                op.job_kill(session=sess, job=job, grace=grace)
            except RunnerError as exc:
                abort_obs.record_swallowed_error(
                    "cli.abort_job_kill", exc, fallback="proceed_stop_session", meta={"job": job, "session": sess}
                )
        if sess:
            stop_res = op.stop(sess, verify=True)
            usage_after = stop_res.get("usage_after") or {}
            ledger.append(
                "stopped",
                attempt=att_num,
                session=sess,
                gpu=gpu,
                balance=usage_after.get("balance"),
                rate_per_hr=usage_after.get("rate_per_hr"),
                active_assignments=usage_after.get("active_assignments"),
                own_sessions=0,
                note="manual abort",
            )
            # P1-6: Settle CU ledger on manual abort path
            settled: dict[str, Any] | None = None
            if usage_after:
                if float(usage_after.get("rate_per_hr") or 0.0) == 0.0 and usage_after.get("balance") is not None:
                    settled = {**usage_after, "settled": True, "waited_s": 0.0}
                else:
                    try:
                        settled = settle_usage(
                            op.usage,
                            poll_interval_s=30.0,
                            min_stable_s=30.0,
                            max_wait_s=180.0,
                        )
                    except RunnerError as exc:
                        abort_obs.record_swallowed_error(
                            "cli.abort_settle_usage", exc, fallback="skip_settled_ledger", meta={"session": sess}
                        )
                        settled = None
            if settled is not None:
                ledger.append(
                    "settled",
                    attempt=att_num,
                    session=sess,
                    gpu=gpu,
                    balance=settled.get("balance"),
                    rate_per_hr=settled.get("rate_per_hr"),
                    active_assignments=settled.get("active_assignments"),
                    own_sessions=0,
                    note=f"manual abort settled={settled.get('settled')} waited_s={settled.get('waited_s')}",
                )
                att_record: dict[str, Any] | None = None
                for att in state.data.get("attempts") or []:
                    if att.get("attempt") == att_num:
                        att["released_at"] = utc_now_iso()
                        att["cu_after"] = settled.get("balance")
                        att["end_reason"] = "aborted"
                        att_record = att
                cu_summary = ledger.summarize_total()
                if cu_summary.get("consumed") is not None:
                    cu_d = state.data["cu"]
                    cu_d["account_delta_total"] = cu_summary["consumed"]
                    cu_d["account_delta_prior_attempts"] = cu_summary["consumed"]
                    cu_mode = str(cu_d.get("mode") or "per_vm")
                    is_contam = bool(
                        ledger.contaminated
                        or cu_d.get("contaminated")
                        or cu_d.get("current_attempt_contaminated")
                    )
                    if cu_mode == "strict_account" or not is_contam:
                        cu_d["consumed_total"] = cu_summary["consumed"]
                        cu_d["consumed_prior_attempts"] = cu_summary["consumed"]
                        if not is_contam:
                            cu_d["consumed_own_est"] = cu_summary["consumed"]
                    else:
                        # Preserve concurrent per-VM attributed CU instead of overwriting with raw account delta!
                        frozen_own = float(
                            cu_d.get("consumed_own_est")
                            if cu_d.get("consumed_own_est") is not None
                            else (cu_d.get("consumed_total") or 0.0)
                        )
                        cu_d["consumed_total"] = frozen_own
                        cu_d["consumed_prior_attempts"] = frozen_own
                        cu_d["current_attempt_integrated_cu"] = 0.0
                        cu_d["current_attempt_contaminated"] = False

                # Telemetry Hook 5: best-effort settled billing record on manual abort
                if gpu:
                    root = state_dir or default_state_root()
                    lg_att = next((a for a in ledger.summarize_attempts() if int(a["attempt"]) == int(att_num)), {})
                    gpu_hours = lg_att.get("wall_hours")
                    if gpu_hours is None and att_record and att_record.get("acquired_at") and att_record.get("released_at"):
                        try:
                            gpu_hours = round(
                                max(
                                    0.0,
                                    (parse_iso_utc(att_record["released_at"]) - parse_iso_utc(att_record["acquired_at"])).total_seconds(),
                                )
                                / 3600.0,
                                6,
                            )
                        except ValueError:
                            gpu_hours = None
                    cu_burned = lg_att.get("consumed")
                    if cu_burned is None and att_record and att_record.get("cu_before") is not None and settled.get("balance") is not None:
                        cu_burned = round(max(0.0, float(att_record["cu_before"]) - float(settled["balance"])), 4)
                    cu_per_hr = lg_att.get("actual_cu_per_hr")
                    if cu_per_hr is None and cu_burned is not None and gpu_hours and float(gpu_hours) > 0:
                        cu_per_hr = round(float(cu_burned) / float(gpu_hours), 4)
                    safe_upsert_telemetry(
                        root,
                        {
                            "ts": (att_record.get("acquired_at") if att_record else None) or utc_now_iso(),
                            "run_key": run_key,
                            "attempt": att_num,
                            "gpu": gpu,
                            "nvidia_smi": att_record.get("nvidia_smi_name") if att_record else None,
                            "gpu_hours": gpu_hours,
                            "cu_burned": cu_burned,
                            "cu_per_hr": cu_per_hr,
                            "official_rate_per_hr": lg_att.get("official_rate_per_hr") or (att_record.get("official_rate_per_hr") if att_record else None),
                            "settled": bool(settled.get("settled", True)),
                            "contaminated": bool(ledger.contaminated or state.data["cu"].get("contaminated")),
                            "outcome": "aborted",
                        },
                    )
        if state.state not in TERMINAL_STATES:
            if state.state != RunState.TEARDOWN and state.state != RunState.AWAITING_DECISION:
                state.transition(RunState.TEARDOWN, note="abort requested")
            state.data["teardown"]["done"] = True
            state.transition(RunState.ABORTED, note="aborted by user")
            state.release_lock()
        return {
            "run_key": run_key,
            "state": state.state.value,
            "teardown": state.data["teardown"],
            "abort_file": str(abort_file),
            "cu": ledger.summarize_total(),
        }

    _execute("abort", as_json, verbose, _run, state_dir=state_dir)


@app.command("teardown")
def cmd_teardown(
    run_key: str | None = typer.Argument(None, help="Run key to tear down (omit when using --orphans)."),
    orphans: bool = typer.Option(False, "--orphans", help="Sweep expired orphan mlr-*/prep-* sessions."),
    colab_config: str | None = typer.Option(
        None,
        "--colab-config",
        help="Override colab-cli config JSON (defaults to run's persisted colab_config when <run_key> is given).",
    ),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Idempotent fallback teardown for a run or orphan sweep."""

    def _run() -> dict[str, Any]:
        if orphans:
            eff_colab_cfg = _resolve_cli_colab_config(colab_config)
            return sweep_orphans(operator=OperatorAdapter(colab_config=eff_colab_cfg), state_root=state_dir)
        if not run_key:
            raise RunnerError(ErrorClass.USAGE, "Provide <run_key> or --orphans.", exit_code=ExitCode.USAGE)
        sp = _state_path_for(run_key, state_dir)
        if not sp.is_file():
            raise RunnerError(ErrorClass.NOT_FOUND, f"Run state not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)
        state = StateStore.load(sp)
        eff_colab_cfg = _resolve_cli_colab_config(colab_config, state.data)
        op = OperatorAdapter(colab_config=eff_colab_cfg)
        cur = state.data.get("current") or {}
        sess = cur.get("session")
        root_td = state_dir or default_state_root()
        handed_to = state.data.get("handed_off_to") or (state.data.get("teardown") or {}).get("handed_off_to")
        live_owner = (
            is_session_owned_by_other_live_run(root_td, session=sess, exclude_run_key=run_key)
            if sess
            else None
        )
        if sess and (handed_to or live_owner):
            stop_res = {
                "stopped": False,
                "verified": True,
                "skipped_handed_off_to": str(handed_to or live_owner),
            }
        else:
            stop_res = op.stop(sess, verify=True) if sess else {"stopped": True, "verified": True}
        state.data["teardown"]["done"] = bool(stop_res.get("verified", True))
        if state.state == RunState.TEARDOWN and state.data["teardown"]["done"]:
            state.transition(RunState.FAILED, note="manual teardown completed")
        state.release_lock()
        return {"run_key": run_key, "state": state.state.value, "stop": stop_res}

    _execute("teardown", as_json, verbose, _run, state_dir=state_dir)


@app.command("sweep")
def cmd_sweep(
    colab_config: str | None = typer.Option(
        None,
        "--colab-config",
        help="Path to isolated colab-cli config JSON (overrides $COLAB_CLI_CONFIG).",
    ),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Sweep orphan `mlr-*` and `prep-*` sessions whose run locks have expired."""

    def _run() -> dict[str, Any]:
        eff_colab_cfg = _resolve_cli_colab_config(colab_config)
        return sweep_orphans(operator=OperatorAdapter(colab_config=eff_colab_cfg), state_root=state_dir)

    _execute("sweep", as_json, verbose, _run, state_dir=state_dir)


@app.command("verify")
def cmd_verify(
    target: str | None = typer.Argument(None, help="Local output directory containing manifest.json."),
    drive: str | None = typer.Option(None, "--drive", help="Drive run_id (downloads outputs/<run_id> to a temp dir and verifies)."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Recompute SHA256 for every file in manifest.json; exits 7 on any tamper or missing file."""

    def _run() -> dict[str, Any]:
        if bool(target) == bool(drive):
            raise RunnerError(
                ErrorClass.USAGE,
                "Specify exactly one of <target> (local output dir) or --drive <run_id>.",
                exit_code=ExitCode.USAGE,
            )
        if drive:
            tmp_dir = Path(tempfile.mkdtemp(prefix="mlr-verify-"))
            try:
                bridge = BridgeAdapter()
                remote_rel = drive if drive.startswith("outputs/") else f"outputs/{drive}"
                bridge.drive_download(remote_rel, tmp_dir)
                res = verify_output_dir(tmp_dir)
                res["drive_path"] = remote_rel
                return res
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        return verify_output_dir(Path(target))  # type: ignore[arg-type]

    _execute("verify", as_json, verbose, _run)


@app.command("ledger")
def cmd_ledger(
    run_key: str = typer.Argument(..., help="Run key (<task>-<commit12>)."),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Show per-attempt and total CU ledger summary for a run."""

    def _run() -> dict[str, Any]:
        root = state_dir or default_state_root()
        ledger_path = root / "runs" / run_key / "cu_ledger.jsonl"
        if not ledger_path.is_file():
            raise RunnerError(ErrorClass.NOT_FOUND, f"Ledger not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)
        ledger = CULedger(ledger_path, run_key)
        return {
            "run_key": run_key,
            "attempts": ledger.summarize_attempts(),
            "total": ledger.summarize_total(),
            "event_count": len(ledger.read_events()),
        }

    _execute("ledger", as_json, verbose, _run, state_dir=state_dir)


@app.command("diagnose")
def cmd_diagnose(
    run_key: str | None = typer.Argument(None, help="Run key (<task>-<commit12>) to diagnose (omit with --all)."),
    all_runs: bool = typer.Option(False, "--all", help="Aggregate diagnostics across recent runs (including archived)."),
    last: int = typer.Option(10, "--last", min=1, help="Number of most recent runs to aggregate with --all."),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Offline (0 network, 0 CU) diagnostic summary for a single run or cross-run aggregation (--all)."""

    def _run() -> dict[str, Any]:
        root = state_dir or default_state_root()
        if all_runs and run_key:
            raise RunnerError(
                ErrorClass.USAGE,
                "Specify either <run_key> or --all, not both.",
                exit_code=ExitCode.USAGE,
            )
        if all_runs:
            return diagnose_all(root, last=last)
        if not run_key:
            raise RunnerError(
                ErrorClass.USAGE,
                "Provide <run_key> or --all.",
                exit_code=ExitCode.USAGE,
            )
        return diagnose_run(root / "runs" / run_key)

    _execute("diagnose", as_json, verbose, _run, state_dir=state_dir)


@telemetry_app.command("backfill")
def cmd_telemetry_backfill(
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Scan existing runs/* (including archived) and idempotently import into telemetry.jsonl."""

    def _run() -> dict[str, Any]:
        root = state_dir or default_state_root()
        return backfill_telemetry(root)

    _execute("telemetry.backfill", as_json, verbose, _run, state_dir=state_dir)


@telemetry_app.command("show")
def cmd_telemetry_show(
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    bucket: str | None = typer.Option(None, "--bucket", help="Optional local time bucket override (day | night)."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Show current sliding-window billing rates and queue P50/P90 from telemetry.jsonl."""

    def _run() -> dict[str, Any]:
        root = state_dir or default_state_root()
        return summarize_telemetry(root, bucket=bucket)

    _execute("telemetry.show", as_json, verbose, _run, state_dir=state_dir)


if __name__ == "__main__":
    app()
