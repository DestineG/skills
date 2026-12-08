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
from colab_ml_runner.guards import validate_gpu_priority
from colab_ml_runner.ledger import CULedger, settle_usage
from colab_ml_runner.manifest import verify_output_dir
from colab_ml_runner.plan import ExperimentPlan, load_plan, render_default_plan_toml
from colab_ml_runner.stages import RunOrchestrator, default_state_root, sweep_orphans
from colab_ml_runner.state import TERMINAL_STATES, RunState, StateStore, parse_iso_utc, utc_now_iso
from colab_ml_runner.telemetry import backfill_telemetry, safe_upsert_telemetry, summarize_telemetry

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
        if as_json:
            emit_json(make_error_payload(cmd_name, exc.error_class, exc.message, exc.retryable, data=exc.details or None))
        else:
            sys.stderr.write(f"[{exc.error_class.value}] {exc.message}\n")
        if verbose:
            import traceback

            traceback.print_exc(file=sys.stderr)
        raise typer.Exit(code=int(exc.exit_code))
    except Exception as exc:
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
        out.write_text(content, encoding="utf-8")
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
        return {
            "valid": True,
            "task": plan.task,
            "plan_sha256": plan.plan_sha256,
            "steps": len(plan.steps),
            "inputs": len(plan.inputs),
            "gpu_priority": list(plan.gpu_priority),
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
    report_every: str = typer.Option("15m", "--report-every", help="Progress log interval."),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Run an experiment plan end-to-end (Stage 0 -> Stage 1 -> Stage 2)."""

    def _run() -> dict[str, Any]:
        plan = load_plan(plan_path)
        if gpu_priority or cu_budget is not None or max_gpu_hours is not None:
            gpus = tuple(validate_gpu_priority(gpu_priority.split(","))) if gpu_priority else plan.gpu_priority
            plan = dataclasses.replace(
                plan,
                gpu_priority=gpus,
                cu_budget=cu_budget if cu_budget is not None else plan.cu_budget,
                max_gpu_hours=max_gpu_hours if max_gpu_hours is not None else plan.max_gpu_hours,
            )

        orch = RunOrchestrator(
            operator=OperatorAdapter(),
            bridge=BridgeAdapter(),
            git=GitAdapter(),
            state_root=state_dir,
            status_callback=lambda msg: sys.stderr.write(msg + "\n"),
        )
        return orch.run(
            plan,
            allow_dirty=allow_dirty,
            create_branch=create_branch,
            push_branch=push_branch,
            dry_run=dry_run,
        )

    _execute("run", as_json, verbose, _run)


@app.command("resume")
def cmd_resume(
    run_key: str = typer.Argument(..., help="Existing run_key (<task>-<commit12>)."),
    plan_path: Path | None = typer.Option(None, "--plan", help="Optional plan.toml path (defaults to run dir copy)."),
    gpu_override: str | None = typer.Option(
        None,
        "--gpu-override",
        help="Override GPU priority (comma-separated, e.g. A100 or G4,A100) without modifying plan SHA.",
    ),
    force: bool = typer.Option(False, "--force", help="Override an active lock held by another process."),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Resume an interrupted or AWAITING_DECISION run, skipping completed steps and reattaching live sessions."""

    def _run() -> dict[str, Any]:
        sp = _state_path_for(run_key, state_dir)
        if not sp.is_file():
            raise RunnerError(ErrorClass.NOT_FOUND, f"Run state not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)
        state = StateStore.load(sp)
        p_path = plan_path or (sp.parent / "plan.toml")
        plan = load_plan(p_path)
        override_list = validate_gpu_priority(gpu_override.split(",")) if gpu_override else None
        orch = RunOrchestrator(
            operator=OperatorAdapter(),
            bridge=BridgeAdapter(),
            git=GitAdapter(),
            state_root=state_dir,
            status_callback=lambda msg: sys.stderr.write(msg + "\n"),
        )
        return orch.run(plan, resume_state=state, force_resume=force, gpu_override=override_list)

    _execute("resume", as_json, verbose, _run)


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

    _execute("skip-step", as_json, verbose, _run)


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

    _execute("advise", as_json, verbose, _run)


@app.command("status")
def cmd_status(
    run_key: str = typer.Argument(..., help="Run key (<task>-<commit12>)."),
    remote: bool = typer.Option(False, "--remote", help="Also query live remote job progress via operator."),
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
        out: dict[str, Any] = {
            "run_key": state.run_key,
            "state": state.state.value,
            "current": state.data.get("current"),
            "steps": state.data.get("steps"),
            "cu": state.data.get("cu"),
            "teardown": state.data.get("teardown"),
            "gpu_history": state.data.get("gpu_history", []),
        }
        if remote:
            cur = state.data.get("current") or {}
            if cur.get("session") and cur.get("active_job"):
                op = OperatorAdapter()
                out["remote_progress"] = op.job_progress(session=cur["session"], job=cur["active_job"])
        return out

    _execute("status", as_json, verbose, _run)


@app.command("abort")
def cmd_abort(
    run_key: str = typer.Argument(..., help="Run key (<task>-<commit12>)."),
    grace: str = typer.Option("120s", "--grace", help="Grace period before force-stopping active job."),
    force: bool = typer.Option(False, "--force", help="Force immediate destructive abort even if a live runner holds a fresh lock."),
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

        op = OperatorAdapter()
        ledger = CULedger(sp.parent / "cu_ledger.jsonl", run_key)
        cur = state.data.get("current") or {}
        sess = cur.get("session")
        job = cur.get("active_job")
        att_num = int(cur.get("attempt") or 0)
        gpu = cur.get("gpu")
        if sess and job:
            try:
                op.job_kill(session=sess, job=job, grace=grace)
            except RunnerError:
                pass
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
                    except RunnerError:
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
                    state.data["cu"]["consumed_total"] = cu_summary["consumed"]
                    state.data["cu"]["consumed_prior_attempts"] = cu_summary["consumed"]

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

    _execute("abort", as_json, verbose, _run)


@app.command("teardown")
def cmd_teardown(
    run_key: str | None = typer.Argument(None, help="Run key to tear down (omit when using --orphans)."),
    orphans: bool = typer.Option(False, "--orphans", help="Sweep expired orphan mlr-*/prep-* sessions."),
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Idempotent fallback teardown for a run or orphan sweep."""

    def _run() -> dict[str, Any]:
        op = OperatorAdapter()
        if orphans:
            return sweep_orphans(operator=op, state_root=state_dir)
        if not run_key:
            raise RunnerError(ErrorClass.USAGE, "Provide <run_key> or --orphans.", exit_code=ExitCode.USAGE)
        sp = _state_path_for(run_key, state_dir)
        if not sp.is_file():
            raise RunnerError(ErrorClass.NOT_FOUND, f"Run state not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)
        state = StateStore.load(sp)
        cur = state.data.get("current") or {}
        sess = cur.get("session")
        stop_res = op.stop(sess, verify=True) if sess else {"stopped": True, "verified": True}
        state.data["teardown"]["done"] = bool(stop_res.get("verified", True))
        if state.state == RunState.TEARDOWN and state.data["teardown"]["done"]:
            state.transition(RunState.FAILED, note="manual teardown completed")
        state.release_lock()
        return {"run_key": run_key, "state": state.state.value, "stop": stop_res}

    _execute("teardown", as_json, verbose, _run)


@app.command("sweep")
def cmd_sweep(
    state_dir: Path | None = typer.Option(None, "--state-dir", help="Override local state directory."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON on stdout."),
    verbose: bool = typer.Option(False, "-v", "--verbose"),
) -> None:
    """Sweep orphan `mlr-*` and `prep-*` sessions whose run locks have expired."""

    def _run() -> dict[str, Any]:
        return sweep_orphans(operator=OperatorAdapter(), state_root=state_dir)

    _execute("sweep", as_json, verbose, _run)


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

    _execute("ledger", as_json, verbose, _run)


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

    _execute("telemetry.backfill", as_json, verbose, _run)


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

    _execute("telemetry.show", as_json, verbose, _run)


if __name__ == "__main__":
    app()
