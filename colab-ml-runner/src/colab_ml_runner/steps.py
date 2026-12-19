"""Step scheduling, IO policy (quiet/overlap), prefetching, and remote job polling."""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar

from colab_ml_runner.adapters.bridge import BridgeAdapter
from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.failure_policy import append_failure, build_failure_record
from colab_ml_runner.guards import redact_env
from colab_ml_runner.handoff import HARD_SESSION_ROTATION_CEILING_H, build_write_input_meta_script
from colab_ml_runner.health import StepHealthMonitor, append_state_alert
from colab_ml_runner.ledger import (
    CULedger,
    evaluate_budget,
    resolve_effective_vm_rate,
    resolve_min_account_balance,
    resolve_prior_gpu_rate,
)
from colab_ml_runner.observability import RunObserver, evaluate_step_gpu_alert, get_current_observer
from colab_ml_runner.plan import ExperimentPlan, StepSpec
from colab_ml_runner.runtime_overrides import apply_budget_override_if_present
from colab_ml_runner.state import StateStore, parse_iso_utc, utc_now_iso

T = TypeVar("T")

VM_MLR_ROOT = "/content/mlr"
VM_CODE_DIR = f"{VM_MLR_ROOT}/code"
VM_CKPT_DIR = f"{VM_MLR_ROOT}/ckpt"
VM_SCRATCH_DIR = f"{VM_MLR_ROOT}/scratch"
VM_JOBS_DIR = f"{VM_MLR_ROOT}/jobs"
VM_STEP_SCRIPT = f"{VM_MLR_ROOT}/mlr_step.py"

_SESSION_LOST_MSG_RE = re.compile(
    r"(?i)("
    r"appears\s+to\s+be\s+lost|"
    r"session\s+['\"]?[^'\"]+['\"]?\s+not\s+found|"
    r"session\s+not\s+found|"
    r"\(404/401\)|"
    r"runtime\s+was\s+disconnected|"
    r"no\s+active\s+session|"
    r"assignment\s+not\s+found|"
    r"kernel\s+['\"]?[\w.-]*['\"]?\s*not\s+found"
    r")"
)


def is_session_lost_error(
    exc: RunnerError,
    *,
    check_alive: Callable[[], bool] | None = None,
) -> bool:
    """Return True if *exc* is a NOT_FOUND caused by Colab session loss (404/401), not a missing Drive artifact."""
    if exc.error_class != ErrorClass.NOT_FOUND and exc.exit_code != ExitCode.NOT_FOUND:
        return False
    if isinstance(exc.details, dict) and exc.details.get("drive_not_found") is True:
        return False
    if _SESSION_LOST_MSG_RE.search(exc.message or ""):
        return True
    if check_alive is not None:
        return not check_alive()
    return False


def _retry_control(
    fn: Callable[[], T],
    *,
    label: str,
    max_attempts: int = 4,
    base_delay_s: float = 5.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    status_callback: Callable[[str], None] | None = None,
    observer: RunObserver | None = None,
) -> T:
    """Unified control-plane retry wrapper for transient/retryable errors (P0-2)."""
    obs = observer if observer is not None else get_current_observer()
    last_exc: RunnerError | None = None
    for attempt in range(max(1, max_attempts)):
        try:
            return fn()
        except RunnerError as exc:
            last_exc = exc
            if not (exc.retryable or exc.error_class == ErrorClass.TRANSIENT) or attempt == max_attempts - 1:
                raise
            delay = min(60.0, base_delay_s * (2**attempt)) if base_delay_s > 0 else 0.0
            if obs is not None:
                obs.record_retry(
                    label=label,
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                    delay_s=delay,
                    exc=exc,
                )
            if status_callback:
                status_callback(
                    f"[mlr] WARNING: control call '{label}' failed "
                    f"(attempt {attempt + 1}/{max_attempts}): {exc.message}; retrying in {delay:.0f}s"
                )
            sleep_fn(delay)
    assert last_exc is not None
    raise last_exc


@dataclass
class StepOutcome:
    step_id: str
    status: str  # "done" | "failed" | "stopped" | "preempted" | "budget_tripped" | "aborted" | "rotate" | "incompatible_gpu"
    exit_code: int | None = None
    io_quiet_verified: bool = False
    marker: dict[str, Any] | None = None
    error: str | None = None
    log_tail: str = ""


def check_rclone_idle(operator: OperatorAdapter, session: str) -> bool:
    """Verify no active Drive transfer process (`rclone` or `/tmp/cdb/drive_api.py`) is running before a `quiet` step.

    Stopped (`T`/`t` from `watch pause` SIGSTOP) and zombie (`Z`) processes are treated as idle.
    Fail-closed if the `RCLONE_PIDS=` sentinel line is missing.
    """
    code = (
        "import os, subprocess\n"
        "me = {str(os.getpid()), str(os.getppid())}\n"
        "pids = set()\n"
        "for cmd in (['pgrep', '-x', 'rclone'], ['pgrep', '-f', '/tmp/cdb/drive_api.py']):\n"
        "    p = subprocess.run(cmd, capture_output=True, text=True)\n"
        "    for x in p.stdout.splitlines():\n"
        "        x = x.strip()\n"
        "        if x and x not in me:\n"
        "            pids.add(x)\n"
        "active = []\n"
        "for pid in sorted(pids):\n"
        "    try:\n"
        "        cmd_raw = open(f'/proc/{pid}/cmdline', 'rb').read()\n"
        "        if b'RCLONE_PIDS=' in cmd_raw:\n"
        "            continue\n"
        "        st = open(f'/proc/{pid}/stat').read().rsplit(')', 1)[1].split()[0]\n"
        "        if st not in ('T', 't', 'Z'):\n"
        "            active.append(f'{pid}:{st}')\n"
        "    except OSError:\n"
        "        pass\n"
        "print('RCLONE_PIDS=' + ' '.join(active))\n"
    )
    res = operator.exec_code(session, code, timeout=30.0)
    stdout = str(res.get("stdout") or "")
    for line in stdout.splitlines():
        if line.startswith("RCLONE_PIDS="):
            raw = line.split("=", 1)[1].strip()
            if not raw:
                return True
            tokens = raw.split()
            active = [tok for tok in tokens if not (":" in tok and tok.split(":", 1)[1][:1] in ("T", "t", "Z"))]
            return len(active) == 0
    # Fail-closed (S3): if sentinel line is missing, do not assume transfer workers are idle
    return False


def job_stop_file_path(job_name: str, base_dir: str = VM_JOBS_DIR) -> str:
    """Unified STOP file path matching `colab-operator job kill` (<base_dir>/<job>/STOP, B6)."""
    return f"{base_dir.rstrip('/')}/{job_name}/STOP"


def job_progress_file_path(job_name: str, base_dir: str = VM_JOBS_DIR) -> str:
    """Unified live progress heartbeat path under <base_dir>/<job>/progress.json (outside $MLR_OUT manifest)."""
    return f"{base_dir.rstrip('/')}/{job_name}/progress.json"


def build_mlr_step_cmd(
    *,
    step: StepSpec,
    job_name: str,
    run_id: str,
    attempt: int,
    gpu: str,
    session: str,
    io_quiet_verified: bool,
    inputs_map: dict[str, str],
    venv_path: str | None,
) -> str:
    """Render the shell command that invokes `/content/mlr/mlr_step.py` on the VM.

    - Uses `python3` when `venv_path` is None (B2).
    - Uses `<jobs_dir>/<job>/STOP` matching `colab-operator job kill` (B6).
    - NEVER embeds secret values in argv; passes only `--env-keys` (B7).
    """
    py_bin = f"{venv_path.rstrip('/')}/bin/python" if venv_path else "python3"
    out_dir = f"{VM_MLR_ROOT}/out/{run_id}"
    stop_file = job_stop_file_path(job_name)
    progress_file = job_progress_file_path(job_name)
    parts = [
        shlex.quote(py_bin),
        shlex.quote(VM_STEP_SCRIPT),
        "--step-id",
        shlex.quote(step.id),
        "--cmd",
        shlex.quote(step.cmd),
        "--cwd",
        shlex.quote(VM_CODE_DIR),
        "--out-dir",
        shlex.quote(out_dir),
        "--ckpt-dir",
        shlex.quote(VM_CKPT_DIR),
        "--scratch-dir",
        shlex.quote(VM_SCRATCH_DIR),
        "--stop-file",
        shlex.quote(stop_file),
        "--progress-file",
        shlex.quote(progress_file),
        "--run-id",
        shlex.quote(run_id),
        "--attempt",
        str(attempt),
        "--gpu",
        shlex.quote(gpu),
        "--session",
        shlex.quote(session),
        "--io-policy",
        shlex.quote(step.io),
        "--inputs-json",
        shlex.quote(json.dumps(inputs_map, ensure_ascii=False)),
    ]
    if io_quiet_verified:
        parts.append("--io-quiet-verified")
    if step.resumable:
        parts.append("--resumable")
    step_env_keys = sorted(set(step.env.keys()) | set(step.env_from_local))
    if step_env_keys:
        parts.extend(["--env-keys", shlex.quote(",".join(step_env_keys))])
    return " ".join(parts)


class StepExecutor:
    """Executes linear steps on an active GPU VM with quiet/overlap IO, prefetch, and budget checks."""

    def __init__(
        self,
        *,
        plan: ExperimentPlan,
        state: StateStore,
        ledger: CULedger,
        operator: OperatorAdapter,
        bridge: BridgeAdapter,
        effective_venv: str | None = None,
        poll_interval_s: float = 30.0,
        grace_s: int = 600,
        max_transient_s: float = 900.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        status_callback: Callable[[str], None] | None = None,
        report_every_s: float = 900.0,
        observer: RunObserver | None = None,
        state_root: Path | None = None,
    ) -> None:
        self.plan = plan
        self.state = state
        self.ledger = ledger
        self.operator = operator
        self.bridge = bridge
        self.effective_venv = effective_venv
        self.poll_interval_s = poll_interval_s
        self.grace_s = grace_s
        self.max_transient_s = max_transient_s
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.status_callback = status_callback
        self.report_every_s = float(report_every_s)
        self.observer = observer
        if state_root is not None:
            self.state_root: Path | None = Path(state_root)
        else:
            # Infer <state_root> from <state_root>/runs/<run_key>/run_state.json
            sp = getattr(state, "state_path", None)
            self.state_root = sp.parent.parent.parent if (sp is not None and sp.parent.parent.name == "runs") else None
        self._active_prefetches: dict[str, str] = {}  # alias -> job tag
        self._watchers_started: bool = False
        self._usage_fail_streak: int = 0
        self._last_budget_mono: float | None = None
        self._last_budget_attempt: int | None = None
        self._last_untracked_warn_mono: float | None = None
        self._last_untracked_warn_sig: tuple[Any, ...] | None = None

    def _obs(self) -> RunObserver | None:
        return self.observer if self.observer is not None else get_current_observer()

    def apply_pending_budget_override(
        self,
        *,
        active_step_id: str | None = None,
        attempt_num: int = 0,
        session: str | None = None,
        gpu: str | None = None,
        fallback_balance: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically consume `<run_dir>/BUDGET_OVERRIDE.json` if present and update `self.plan` in place."""
        run_dir = getattr(self.state, "state_path", None)
        if run_dir is None:
            return None
        updated_plan, audit = apply_budget_override_if_present(
            plan=self.plan,
            state=self.state,
            ledger=self.ledger,
            run_dir=run_dir.parent,
            active_step_id=active_step_id,
            attempt_num=attempt_num,
            session=session,
            gpu=gpu,
            fallback_balance=fallback_balance,
            status_callback=self.status_callback,
            observer=self._obs(),
        )
        self.plan = updated_plan
        return audit

    def reset_session_state(self) -> None:
        """Reset per-VM watcher, prefetch, and incremental budget clock after preemption or VM replacement (P0-1)."""
        self._watchers_started = False
        self._active_prefetches.clear()
        self._last_budget_mono = None
        self._last_budget_attempt = None
        self._last_untracked_warn_mono = None
        self._last_untracked_warn_sig = None

    def _watcher_tags(self) -> tuple[str, str]:
        return ("mlr-out", "mlr-ckpt")

    def ensure_watchers(self, session: str, run_id: str) -> None:
        if self._watchers_started:
            return
        out_tag, ckpt_tag = self._watcher_tags()
        delay = 5.0 if self.poll_interval_s > 0 else 0.0
        _retry_control(
            lambda: self.bridge.watch_start(
                session,
                src_vm=f"{VM_MLR_ROOT}/out/{run_id}",
                dest_drive_rel=f"outputs/{run_id}",
                interval=180,
                tag=out_tag,
            ),
            label=f"watch_start({out_tag})",
            base_delay_s=delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        ckpt_kwargs: dict[str, Any] = {
            "src_vm": VM_CKPT_DIR,
            "dest_drive_rel": f"ckpt/{self.state.run_key}",
            "interval": 180,
            "tag": ckpt_tag,
        }
        if self.plan.ckpt_watch_mode:
            ckpt_kwargs["mode"] = self.plan.ckpt_watch_mode
        if self.plan.ckpt_watch_bwlimit:
            ckpt_kwargs["bwlimit"] = self.plan.ckpt_watch_bwlimit
        _retry_control(
            lambda: self.bridge.watch_start(session, **ckpt_kwargs),
            label=f"watch_start({ckpt_tag})",
            base_delay_s=delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        self._watchers_started = True

    def stop_all_watchers_and_jobs(self, session: str) -> None:
        obs = self._obs()
        delay = 2.0 if self.poll_interval_s > 0 else 0.0
        for tag in self._watcher_tags():
            try:
                _retry_control(
                    lambda t=tag: self.bridge.watch_stop(session, tag=t, grace=30),
                    label=f"watch_stop({tag})",
                    max_attempts=2,
                    base_delay_s=delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                    observer=obs,
                )
            except RunnerError as exc:
                if obs is not None:
                    obs.record_swallowed_error(
                        "step.watch_stop", exc, fallback="continue_stop", meta={"tag": tag, "session": session}
                    )
        for tag in list(self._active_prefetches.values()):
            try:
                _retry_control(
                    lambda t=tag: self.bridge.jobs_stop(session, tag=t, grace=30),
                    label=f"jobs_stop({tag})",
                    max_attempts=2,
                    base_delay_s=delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                    observer=obs,
                )
            except RunnerError as exc:
                if obs is not None:
                    obs.record_swallowed_error(
                        "step.jobs_stop", exc, fallback="continue_stop", meta={"tag": tag, "session": session}
                    )
        self._active_prefetches.clear()
        self._watchers_started = False

    def wait_for_prefetches(self, session: str, aliases: tuple[str, ...]) -> None:
        """Wait for any background prefetch jobs needed by the upcoming step; fallback to foreground pull (R9)."""
        obs = self._obs()
        stage0_inputs = self.state.data.get("stage0", {}).get("inputs") or {}
        targets = list(aliases) if aliases else list(self._active_prefetches.keys())
        completed_metas: dict[str, Any] = {}
        for alias in targets:
            tag = self._active_prefetches.pop(alias, None)
            if not tag:
                continue
            inp_meta = stage0_inputs.get(alias)
            try:
                self.bridge.jobs_wait(session, tag=tag, poll=15, timeout=3600)
            except RunnerError as exc:
                if inp_meta and inp_meta.get("drive_path"):
                    if obs is not None:
                        obs.record_swallowed_error(
                            "step.prefetch_wait_fallback",
                            exc,
                            fallback="foreground_pull",
                            meta={"alias": alias, "tag": tag},
                        )
                    self.bridge.pull(
                        session,
                        src_drive_rel=inp_meta["drive_path"],
                        dest_vm=f"{VM_MLR_ROOT}/inputs/{alias}",
                        background=False,
                        transfers=self.plan.pull_workers,
                    )
                else:
                    raise
            if isinstance(inp_meta, dict) and inp_meta.get("drive_path"):
                completed_metas[alias] = inp_meta
        if completed_metas and hasattr(self.operator, "exec_code"):
            try:
                self.operator.exec_code(session, build_write_input_meta_script(completed_metas), timeout=30.0)
            except RunnerError as exc:
                if is_session_lost_error(exc):
                    raise
                if obs is not None:
                    obs.record_swallowed_error(
                        "step.prefetch_write_input_meta",
                        exc,
                        fallback="continue_without_input_meta",
                        meta={"aliases": sorted(completed_metas.keys())},
                    )

    def start_prefetches(self, session: str, aliases: tuple[str, ...]) -> None:
        """Launch background pulls for upcoming inputs listed in `step.prefetch` (R9)."""
        stage0_inputs = self.state.data.get("stage0", {}).get("inputs") or {}
        ho = self.state.data.get("handoff") if isinstance(self.state.data.get("handoff"), dict) else {}
        reused_hits = set(ho.get("reused_input_hits") or ())
        for alias in aliases:
            if alias in self._active_prefetches or alias in reused_hits:
                continue
            inp_meta = stage0_inputs.get(alias)
            if not inp_meta or not inp_meta.get("drive_path"):
                continue
            tag = f"prefetch-{alias}"
            self.bridge.pull(
                session,
                src_drive_rel=inp_meta["drive_path"],
                dest_vm=f"{VM_MLR_ROOT}/inputs/{alias}",
                background=True,
                tag=tag,
                transfers=self.plan.pull_workers,
            )
            self._active_prefetches[alias] = tag

    def _enter_quiet_mode(self, session: str) -> bool:
        """Pause watchers, stop background IO jobs, and wait until no active rclone process remains (R8, S3, P0-3)."""
        delay = 5.0 if self.poll_interval_s > 0 else 0.0
        if self._watchers_started:
            for tag in self._watcher_tags():
                def _pause(t: str = tag) -> None:
                    try:
                        self.bridge.watch_pause(session, tag=t)
                    except RunnerError as exc:
                        msg = exc.message.lower()
                        if exc.error_class == ErrorClass.NOT_FOUND or "not found" in msg or "no job" in msg:
                            return
                        raise

                _retry_control(
                    _pause,
                    label=f"watch_pause({tag})",
                    base_delay_s=delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
        jobs_info = _retry_control(
            lambda: self.bridge.jobs_list(session),
            label="jobs_list",
            base_delay_s=delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        for job in jobs_info.get("jobs", []):
            if job.get("kind") != "watch" and job.get("state") == "running":
                jtag = job["tag"]
                _retry_control(
                    lambda t=jtag: self.bridge.jobs_stop(session, tag=t, grace=30),
                    label=f"jobs_stop({jtag})",
                    base_delay_s=delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
        # P0-3: Wait for in-flight rclone uploads to settle before failing closed
        max_wait_s = 180.0 if self.poll_interval_s > 0 else 0.0
        max_checks = 36 if self.poll_interval_s > 0 else 3
        wait_start = self.clock_fn()
        for attempt in range(max_checks):
            idle = _retry_control(
                lambda: check_rclone_idle(self.operator, session),
                label="check_rclone_idle",
                base_delay_s=delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )
            if idle:
                return True
            if attempt < max_checks - 1:
                if max_wait_s > 0 and (self.clock_fn() - wait_start) >= max_wait_s:
                    break
                self.sleep_fn(5.0 if self.poll_interval_s > 0 else 0.0)
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            "Refusing to start quiet step: rclone process is still active (or status unverified) on VM.",
            exit_code=ExitCode.GUARDRAIL,
        )

    def _exit_quiet_mode(self, session: str, run_id: str) -> None:
        if self._watchers_started:
            for tag in self._watcher_tags():
                try:
                    self.bridge.watch_resume(session, tag=tag)
                except RunnerError as exc:
                    msg = exc.message.lower()
                    if exc.error_class == ErrorClass.NOT_FOUND or "not found" in msg or "no job" in msg:
                        continue
                    raise
        self.bridge.push(
            session,
            src_vm=f"{VM_MLR_ROOT}/out/{run_id}",
            dest_drive_rel=f"outputs/{run_id}",
        )

    def _read_remote_marker(self, run_id: str, step_id: str) -> dict[str, Any] | None:
        rel = f"outputs/{run_id}/steps/{step_id}.json"
        try:
            exists = self.bridge.drive_exists(rel)
            if not exists.get("exists"):
                return None
            cat = self.bridge.drive_cat(rel)
            content = cat.get("content", "")
            return json.loads(content) if content else None
        except (RunnerError, json.JSONDecodeError) as exc:
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "step.read_remote_marker", exc, fallback="synthesize_local_marker", meta={"path": rel}
                )
            return None

    def _is_session_alive(self, session: str) -> bool:
        try:
            live = {s["name"] for s in (self.operator.sessions().get("sessions") or [])}
            return session in live
        except RunnerError as exc:
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "step.is_session_alive", exc, fallback="assume_alive", meta={"session": session}
                )
            return True

    def _check_budget_and_wall(
        self,
        *,
        attempt_num: int,
        session: str,
        gpu: str,
        attempt_started_iso: str,
        attempt_start_mono: float,
        cu_before: float | None,
        vm_born_at_iso: str | None = None,
    ) -> str:
        """Returns 'ok' | 'soft_stop' | 'hard_abort' | 'session_rotate'. Uses dual-track piecewise CU attribution."""
        # Consume any pending runtime `extend` (`BUDGET_OVERRIDE.json`) before evaluating limits
        cur_step_id = (self.state.data.get("current") or {}).get("active_step")
        self.apply_pending_budget_override(
            active_step_id=str(cur_step_id) if cur_step_id else None,
            attempt_num=attempt_num,
            session=session,
            gpu=gpu,
            fallback_balance=cu_before,
        )

        now_mono = self.clock_fn()
        now_iso = utc_now_iso()
        now_dt = parse_iso_utc(now_iso)
        att_start_dt = parse_iso_utc(attempt_started_iso)
        wall_s_mono = max(0.0, now_mono - attempt_start_mono)
        wall_s_iso = max(0.0, (now_dt - att_start_dt).total_seconds())
        elapsed_h = max(wall_s_mono, wall_s_iso) / 3600.0

        if vm_born_at_iso:
            born_dt = parse_iso_utc(vm_born_at_iso)
            born_offset_s = max(0.0, (att_start_dt - born_dt).total_seconds())
            vm_age_s_mono = born_offset_s + wall_s_mono
            vm_age_s_iso = max(0.0, (now_dt - born_dt).total_seconds())
            vm_age_h = max(vm_age_s_mono, vm_age_s_iso) / 3600.0
        else:
            vm_age_h = elapsed_h

        if elapsed_h >= self.plan.max_gpu_hours:
            self.ledger.append(
                "budget_trip",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                note=f"max_gpu_hours exceeded ({elapsed_h:.2f}h >= {self.plan.max_gpu_hours}h)",
            )
            self.state.data["cu"]["tripped"] = True
            self.state.save()
            # P0-4: Cooperative soft_stop on max_gpu_hours (instead of 5s hard kill)
            return "soft_stop"

        # P0-4 + Route A: Proactive Colab 24h session rotation (hard-clamped <= HARD_SESSION_ROTATION_CEILING_H) using inherited vm_born_at
        eff_session_max_h = (
            min(float(self.plan.session_max_hours), HARD_SESSION_ROTATION_CEILING_H)
            if self.plan.session_max_hours > 0
            else 0.0
        )
        if eff_session_max_h > 0 and vm_age_h >= eff_session_max_h:
            self.ledger.append(
                "session_rotate",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                note=(
                    f"proactive 24h rotation triggered (vm_age={vm_age_h:.2f}h >= {eff_session_max_h}h, "
                    f"run_elapsed={elapsed_h:.2f}h)"
                ),
            )
            return "session_rotate"

        cu_dict = self.state.data["cu"]
        if int(cu_dict.get("current_attempt_num") or 0) != attempt_num:
            cu_dict["current_attempt_num"] = attempt_num
            cu_dict["current_attempt_integrated_cu"] = 0.0
            cu_dict["current_attempt_contaminated"] = False
            cu_dict["last_check_ts"] = attempt_started_iso
            if self._last_budget_attempt != attempt_num:
                self._last_budget_mono = attempt_start_mono
                self._last_budget_attempt = attempt_num

        prev_ts_raw = cu_dict.get("last_check_ts") or attempt_started_iso
        try:
            dt_iso_s = max(0.0, (now_dt - parse_iso_utc(str(prev_ts_raw))).total_seconds())
        except Exception:
            dt_iso_s = 0.0
        if self._last_budget_attempt == attempt_num and self._last_budget_mono is not None:
            dt_mono_s = max(0.0, now_mono - self._last_budget_mono)
            dt_h = max(dt_mono_s, dt_iso_s) / 3600.0
        else:
            # Cross-process resume: integrate seamlessly from persisted last_check_ts (or acquired_at)
            dt_h = dt_iso_s / 3600.0

        self._last_budget_mono = now_mono
        self._last_budget_attempt = attempt_num
        cu_dict["last_check_ts"] = now_iso

        att_rec: dict[str, Any] | None = None
        for att in self.state.data.get("attempts", []):
            if int(att.get("attempt") or 0) == attempt_num:
                att_rec = att
                break
        att_smi = att_rec.get("nvidia_smi_name") if att_rec else None
        att_measured_rate = (
            float(att_rec["official_rate_per_hr"])
            if (att_rec and att_rec.get("official_rate_per_hr") is not None and float(att_rec["official_rate_per_hr"]) > 0)
            else None
        )
        cfg_dict = self.state.data.get("config") if isinstance(self.state.data.get("config"), dict) else {}
        min_bal = resolve_min_account_balance(self.plan.min_account_balance)
        prior_attempts = float(cu_dict.get("consumed_prior_attempts") or 0.0)
        prior_acct_delta = float(cu_dict.get("account_delta_prior_attempts") or 0.0)
        prev_integrated = float(cu_dict.get("current_attempt_integrated_cu") or 0.0)

        try:
            usage = self.operator.usage()
            self._usage_fail_streak = 0
        except RunnerError as exc:
            self._usage_fail_streak += 1
            self.ledger.append(
                "budget_check",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                own_sessions=1,
                note=f"usage_failed (streak={self._usage_fail_streak}): {exc.message}",
            )
            if self.status_callback:
                self.status_callback(
                    f"[mlr] WARNING: usage() failed during budget check (streak={self._usage_fail_streak}): {exc.message}"
                )
            # Fall back to known clean rate (or prior GPU rate) so piecewise integrator stays active
            fallback_rate = att_measured_rate
            rate_src = "usage_error_measured"
            if fallback_rate is None or fallback_rate <= 0:
                fallback_rate, prior_src = resolve_prior_gpu_rate(
                    gpu, nvidia_smi_name=att_smi, state_root=self.state_root
                )
                rate_src = f"usage_error_{prior_src}"
            integrated = round(prev_integrated + fallback_rate * dt_h, 6)
            cu_dict["current_attempt_integrated_cu"] = integrated
            cu_dict["effective_rate_per_hr"] = round(fallback_rate, 4)
            cu_dict["rate_source"] = rate_src
            cu_dict["mode"] = self.plan.cu_budget_mode
            cu_dict["min_account_balance"] = min_bal
            cu_dict["account_delta_cap"] = self.plan.account_delta_cap
            decision = evaluate_budget(
                cu_budget=self.plan.cu_budget,
                balance_start=cu_before,
                balance_now=None,
                rate_per_hr=fallback_rate,
                elapsed_hours=elapsed_h,
                prior_consumed=prior_attempts,
                integrated_cu=integrated,
                attempt_contaminated=bool(cu_dict.get("current_attempt_contaminated")),
                cu_budget_mode=self.plan.cu_budget_mode,
                min_account_balance=min_bal,
                account_delta_cap=self.plan.account_delta_cap,
                prior_account_delta=prior_acct_delta,
            )
            cu_dict["consumed_total"] = decision.consumed
            cu_dict["consumed_own_est"] = decision.consumed_own_est
            self.state.touch_heartbeat()
            if decision.action != "ok":
                self.ledger.append(
                    "budget_trip",
                    attempt=attempt_num,
                    session=session,
                    gpu=gpu,
                    rate_per_hr=fallback_rate,
                    own_sessions=1,
                    note=(
                        f"budget {decision.action} ({decision.reason}, usage fallback): "
                        f"own_est={decision.consumed_own_est:.2f}/{decision.budget:.2f} CU"
                    ),
                )
                cu_dict["tripped"] = True
                cu_dict["trip_reason"] = decision.reason
                self.state.save()
            return decision.action

        bal = usage.get("balance")
        rate = usage.get("rate_per_hr")
        active = usage.get("active_assignments")

        self.ledger.append(
            "budget_check",
            attempt=attempt_num,
            session=session,
            gpu=gpu,
            balance=bal,
            rate_per_hr=rate,
            active_assignments=active,
            own_sessions=1,
        )
        if active is not None and int(active) > 1:
            cu_dict["current_attempt_contaminated"] = True
        if self.ledger.contaminated:
            cu_dict["contaminated"] = True

        # Record clean official_rate_per_hr ONLY on confirmed solo polls (never multi-VM sums!)
        if (
            att_rec is not None
            and att_rec.get("official_rate_per_hr") is None
            and rate is not None
            and float(rate) > 0
            and (active is None or int(active) <= 1)
        ):
            att_rec["official_rate_per_hr"] = float(rate)
            att_measured_rate = float(rate)

        eff_rate, rate_src, rate_meta = resolve_effective_vm_rate(
            gpu=gpu,
            nvidia_smi_name=att_smi,
            account_rate=rate,
            active_assignments=active,
            attempt_measured_rate=att_measured_rate,
            state_root=self.state_root,
            current_run_key=self.state.run_key,
            colab_config=cfg_dict.get("colab_config"),
            account_id=cfg_dict.get("account_id"),
            now_dt=now_dt,
        )

        untracked_warn = rate_meta.get("untracked_warning")
        prev_warn_active = bool(cu_dict.get("untracked_vm_burn_active", False))
        if untracked_warn:
            cu_dict["untracked_vm_burn_active"] = True
            cu_dict["last_untracked_vm_burn_warning"] = untracked_warn
            warn_sig = (untracked_warn.get("active_assignments"), untracked_warn.get("reason"))
            cooldown_s = max(60.0, self.report_every_s)
            should_emit_warn = (
                (not prev_warn_active)
                or (warn_sig != self._last_untracked_warn_sig)
                or (self._last_untracked_warn_mono is None)
                or ((now_mono - self._last_untracked_warn_mono) >= cooldown_s)
            )
            if should_emit_warn:
                self._last_untracked_warn_mono = now_mono
                self._last_untracked_warn_sig = warn_sig
                cu_dict["untracked_vm_burn_warnings"] = int(cu_dict.get("untracked_vm_burn_warnings") or 0) + 1
                warn_msg = (
                    f"[mlr] WARNING: untracked_vm_burn_warning "
                    f"(active={untracked_warn['active_assignments']}, local={untracked_warn['known_local_runs']}, "
                    f"api_rate={untracked_warn['account_rate_per_hr']:.2f} CU/hr, "
                    f"known_sum={untracked_warn['known_local_rate_sum']:.2f} CU/hr, "
                    f"untracked_delta=+{untracked_warn['untracked_rate_delta']:.2f} CU/hr)"
                )
                if self.status_callback:
                    self.status_callback(warn_msg)
                self.ledger.append(
                    "untracked_vm_burn_warning",
                    attempt=attempt_num,
                    session=session,
                    gpu=gpu,
                    balance=bal,
                    rate_per_hr=rate,
                    active_assignments=active,
                    own_sessions=1,
                    note=warn_msg,
                )
        else:
            cu_dict["untracked_vm_burn_active"] = False
            self._last_untracked_warn_sig = None

        integrated = round(prev_integrated + eff_rate * dt_h, 6)
        attempt_contaminated = bool(cu_dict.get("current_attempt_contaminated"))
        cu_dict["current_attempt_integrated_cu"] = integrated
        cu_dict["rate_source"] = rate_src
        cu_dict["effective_rate_per_hr"] = eff_rate
        cu_dict["last_balance"] = float(bal) if bal is not None else None
        cu_dict["last_active_assignments"] = int(active) if active is not None else None
        cu_dict["last_api_rate_per_hr"] = float(rate) if rate is not None else None
        cu_dict["mode"] = self.plan.cu_budget_mode
        cu_dict["min_account_balance"] = min_bal
        cu_dict["account_delta_cap"] = self.plan.account_delta_cap

        # Dual-track evaluation: solo uses max(bal_at_acquired - bal_now, integrated_cu);
        # once concurrent, smoothly uses pure integrated_cu (plus global balance floor / delta cap).
        decision = evaluate_budget(
            cu_budget=self.plan.cu_budget,
            balance_start=cu_before,
            balance_now=bal,
            rate_per_hr=eff_rate,
            elapsed_hours=elapsed_h,
            prior_consumed=prior_attempts,
            integrated_cu=integrated,
            attempt_contaminated=attempt_contaminated,
            cu_budget_mode=self.plan.cu_budget_mode,
            min_account_balance=min_bal,
            account_delta_cap=self.plan.account_delta_cap,
            prior_account_delta=prior_acct_delta,
        )
        cu_dict["consumed_total"] = decision.consumed
        cu_dict["consumed_own_est"] = decision.consumed_own_est
        cu_dict["account_delta_total"] = decision.account_delta
        self.state.touch_heartbeat()

        if decision.action != "ok":
            self.ledger.append(
                "budget_trip",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                balance=bal,
                rate_per_hr=rate,
                active_assignments=active,
                own_sessions=1,
                note=(
                    f"budget {decision.action} ({decision.reason}, mode={decision.mode}, src={rate_src}): "
                    f"own_est={decision.consumed_own_est:.2f}/{decision.budget:.2f} CU "
                    f"(account_delta={decision.account_delta:.2f}, balance={bal})"
                ),
            )
            cu_dict["tripped"] = True
            cu_dict["trip_reason"] = decision.reason
            self.state.save()
        return decision.action

    def _effective_numerics_lock(self) -> dict[str, Any] | None:
        locked = self.state.data.get("numerics_lock")
        if isinstance(locked, dict) and locked:
            return dict(locked)
        if self.plan.numerics is not None:
            return self.plan.numerics.initial_lock()
        return None

    def _read_and_persist_numerics(self, run_id: str, step_id: str) -> None:
        """Read `$MLR_OUT/results/numerics.<step>.json` from Drive and persist into `state.numerics_lock`."""
        rel = f"outputs/{run_id}/results/numerics.{step_id}.json"
        try:
            ex = self.bridge.drive_exists(rel)
            if not ex.get("exists"):
                return
            cat = self.bridge.drive_cat(rel)
            content = str(cat.get("content") or "").strip()
            if not content:
                return
            parsed = json.loads(content)
            if not isinstance(parsed, dict) or not parsed:
                return
        except (RunnerError, json.JSONDecodeError) as exc:
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "step.read_numerics", exc, fallback="skip_numerics_update", meta={"path": rel}
                )
            return

        existing = self.state.data.get("numerics_lock")
        allow_change = self.plan.numerics.allow_change if self.plan.numerics else "never"
        if not isinstance(existing, dict) or not existing:
            self.state.data["numerics_lock"] = parsed
            self.state.save()
        elif allow_change == "warn":
            merged = dict(existing)
            merged.update(parsed)
            self.state.data["numerics_lock"] = merged
            self.state.save()
        else:
            # Pin any keys not yet locked (e.g. precision when plan used auto-pin, device_bs, attn_backend)
            merged = dict(existing)
            changed = False
            for k, v in parsed.items():
                if k not in merged or merged[k] is None:
                    merged[k] = v
                    changed = True
            if changed:
                self.state.data["numerics_lock"] = merged
                self.state.save()

    def _idempotent_job_launch(
        self,
        *,
        session: str,
        job_name: str,
        cmd: str,
        env_vars: dict[str, str],
    ) -> None:
        """Launch job with control-plane retry; on retry check job_progress first to avoid duplicate launch (P0-2)."""
        obs = self._obs()
        delay = 5.0 if self.poll_interval_s > 0 else 0.0
        for attempt in range(4):
            if attempt > 0:
                try:
                    prog = self.operator.job_progress(
                        session=session,
                        job=job_name,
                        lines=5,
                        timeout=60.0,
                        base_dir=VM_JOBS_DIR,
                    )
                    if prog.get("state") in ("running", "exited", "done"):
                        return
                except RunnerError as exc:
                    if obs is not None:
                        obs.record_swallowed_error(
                            "step.launch_probe_progress",
                            exc,
                            fallback="retry_job_launch",
                            meta={"job": job_name, "attempt": attempt + 1},
                        )
            try:
                self.operator.job_launch(
                    session=session,
                    job=job_name,
                    cmd=cmd,
                    cwd=VM_CODE_DIR,
                    env=env_vars,
                    venv=self.effective_venv,
                    base_dir=VM_JOBS_DIR,
                )
                return
            except RunnerError as exc:
                if not (exc.retryable or exc.error_class == ErrorClass.TRANSIENT) or attempt == 3:
                    raise
                sleep_s = min(60.0, delay * (2**attempt)) if delay > 0 else 0.0
                if obs is not None:
                    obs.record_retry(
                        label=f"job_launch({job_name})",
                        attempt=attempt + 1,
                        max_attempts=4,
                        delay_s=sleep_s,
                        exc=exc,
                        tool="colab-operator",
                        op="job.launch",
                    )
                if self.status_callback:
                    self.status_callback(
                        f"[mlr] WARNING: job_launch({job_name}) transient failure "
                        f"(attempt {attempt + 1}/4): {exc.message}; checking/retrying in {sleep_s:.0f}s"
                    )
                self.sleep_fn(sleep_s)

    def _handle_budget_and_wall(
        self,
        *,
        step: StepSpec,
        step_state: dict[str, Any],
        session: str,
        job_name: str,
        gpu: str,
        attempt_num: int,
        attempt_started_iso: str,
        attempt_start_mono: float,
        cu_before: float | None,
        step_grace_s: int,
        io_quiet_verified: bool,
        vm_born_at_iso: str | None = None,
    ) -> StepOutcome | None:
        """Evaluate budget/wall/24h-rotation and return terminal StepOutcome if triggered, else None."""
        budget_action = self._check_budget_and_wall(
            attempt_num=attempt_num,
            session=session,
            gpu=gpu,
            attempt_started_iso=attempt_started_iso,
            attempt_start_mono=attempt_start_mono,
            cu_before=cu_before,
            vm_born_at_iso=vm_born_at_iso,
        )
        obs = self._obs()
        if budget_action == "session_rotate":
            # P0-4 & CRITICAL-2: Send cooperative STOP only; final watcher-stop + single push runs in _release_session_for_reacquire
            try:
                self.operator.job_kill(
                    session=session, job=job_name, grace=f"{step_grace_s}s", base_dir=VM_JOBS_DIR
                )
            except RunnerError as exc:
                if obs is not None:
                    obs.record_swallowed_error(
                        "step.rotate_job_kill", exc, fallback="continue_rotation", meta={"job": job_name}
                    )
            step_state["status"] = "pending"
            step_state["last_error"] = "proactive 24h session rotation"
            self.state.data["current"]["active_job"] = None
            self.state.data["current"]["active_step"] = None
            self.state.save()
            return StepOutcome(
                step_id=step.id,
                status="rotate",
                exit_code=75,
                io_quiet_verified=io_quiet_verified,
                error=step_state["last_error"],
            )
        if budget_action == "soft_stop":
            try:
                self.operator.job_kill(
                    session=session, job=job_name, grace=f"{step_grace_s}s", base_dir=VM_JOBS_DIR
                )
            except RunnerError as exc:
                if obs is not None:
                    obs.record_swallowed_error(
                        "step.soft_stop_job_kill", exc, fallback="proceed_to_collecting", meta={"job": job_name}
                    )
            step_state["status"] = "stopped"
            self.state.save()
            return StepOutcome(
                step_id=step.id,
                status="budget_tripped",
                exit_code=75,
                io_quiet_verified=io_quiet_verified,
                error="CU budget soft threshold (95%) or max_gpu_hours reached",
            )
        if budget_action == "hard_abort":
            try:
                self.operator.job_kill(session=session, job=job_name, grace="5s", base_dir=VM_JOBS_DIR)
            except RunnerError as exc:
                if obs is not None:
                    obs.record_swallowed_error(
                        "step.hard_abort_job_kill", exc, fallback="proceed_to_collecting", meta={"job": job_name}
                    )
            step_state["status"] = "stopped"
            self.state.save()
            return StepOutcome(
                step_id=step.id,
                status="budget_tripped",
                exit_code=75,
                io_quiet_verified=io_quiet_verified,
                error="CU budget hard limit (100%) reached",
            )
        return None

    @staticmethod
    def _extract_progress_tail(prog: dict[str, Any]) -> str:
        """Extract remote job log tail from `colab-operator job progress` payload across supported key names."""
        for key in ("log_tail", "tail", "output_tail", "stdout_tail", "stderr_tail", "stderr"):
            raw = prog.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw
            if isinstance(raw, list) and raw:
                joined = "\n".join(str(x) for x in raw if x is not None)
                if joined.strip():
                    return joined
        return ""

    def _fetch_remote_step_log_tail(
        self,
        *,
        session: str,
        run_id: str,
        step_id: str,
        step_attempt: int,
        job_name: str,
        max_lines: int = 40,
    ) -> str:
        """Fallback: fetch trailing lines directly from `$MLR_OUT/logs/<step>.attempt<N>.log` (or job log) on VM."""
        step_log = f"{VM_MLR_ROOT}/out/{run_id}/logs/{step_id}.attempt{step_attempt}.log"
        job_log = f"{VM_JOBS_DIR}/{job_name}/log"
        code = (
            "import json, os\n"
            f"candidates = [{step_log!r}, {job_log!r}]\n"
            f"n = {int(max_lines)}\n"
            "tail = ''\n"
            "for p in candidates:\n"
            "    if os.path.isfile(p) and os.path.getsize(p) > 0:\n"
            "        with open(p, 'r', encoding='utf-8', errors='replace') as fh:\n"
            "            lines = fh.readlines()\n"
            "        tail = ''.join(lines[-n:])\n"
            "        if tail.strip():\n"
            "            break\n"
            "print('MLR_STEP_TAIL_JSON=' + json.dumps(tail, ensure_ascii=False))\n"
        )
        try:
            res = self.operator.exec_code(session, code, timeout=15.0)
            for line in reversed(str(res.get("stdout") or "").splitlines()):
                if line.startswith("MLR_STEP_TAIL_JSON="):
                    val = json.loads(line.split("=", 1)[1])
                    if isinstance(val, str) and val.strip():
                        return val
        except (RunnerError, json.JSONDecodeError) as exc:
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "step.fetch_step_log_tail",
                    exc,
                    fallback="empty_step_tail",
                    meta={"step": step_id, "job": job_name},
                )
        return ""

    def _record_step_failure(
        self,
        step_state: dict[str, Any],
        *,
        attempt: int,
        exit_code: int | None,
        tail: str,
        duration_s: float | None,
        error: str | None = None,
    ) -> dict[str, Any]:
        """Persist a classified failure record (transient vs deterministic signature) for the smart retry policy."""
        retry_spec = getattr(self.plan, "retry", None)
        patterns = tuple(getattr(retry_spec, "transient_patterns", ()) or ())
        record = build_failure_record(
            attempt=attempt,
            exit_code=exit_code,
            tail=tail or "",
            duration_s=duration_s,
            at=utc_now_iso(),
            error=error,
            extra_transient_patterns=patterns,
        )
        append_failure(step_state, record)
        return record

    def _check_skip_sentinel(self, step_id: str) -> bool:
        skip_sentinel = self.state.state_path.parent / "SKIP_STEP"
        if not skip_sentinel.exists():
            return False
        try:
            raw = skip_sentinel.read_text(encoding="utf-8").strip()
            if raw:
                payload = json.loads(raw)
                target = payload.get("step_id")
                if target and target != step_id:
                    return False
        except (OSError, json.JSONDecodeError) as exc:
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "step.parse_skip_sentinel", exc, fallback="apply_skip_to_active_step", meta={"step": step_id}
                )
        return True

    def run_step(
        self,
        *,
        step: StepSpec,
        session: str,
        gpu: str,
        run_id: str,
        attempt_num: int,
        attempt_started_iso: str,
        attempt_start_mono: float,
        cu_before: float | None,
        reattach_job: str | None = None,
        vm_born_at_iso: str | None = None,
    ) -> StepOutcome:
        """Run (or reattach to) a single step with IO policy, budget checks, timeout, and preemption handling."""
        obs = self._obs()
        if obs is not None:
            obs.set_context(step=step.id)
        try:
            return self._run_step_impl(
                step=step,
                session=session,
                gpu=gpu,
                run_id=run_id,
                attempt_num=attempt_num,
                attempt_started_iso=attempt_started_iso,
                attempt_start_mono=attempt_start_mono,
                cu_before=cu_before,
                reattach_job=reattach_job,
                vm_born_at_iso=vm_born_at_iso,
                obs=obs,
            )
        finally:
            if obs is not None:
                obs.set_context(step=None)

    def _run_step_impl(
        self,
        *,
        step: StepSpec,
        session: str,
        gpu: str,
        run_id: str,
        attempt_num: int,
        attempt_started_iso: str,
        attempt_start_mono: float,
        cu_before: float | None,
        reattach_job: str | None = None,
        vm_born_at_iso: str | None = None,
        obs: RunObserver | None = None,
    ) -> StepOutcome:
        step_state = self.state.data["steps"][step.id]
        step_attempt = int(step_state.get("attempts", 0))
        if not reattach_job:
            step_attempt += 1
            step_state["attempts"] = step_attempt

        def _preempted_before_launch(exc: RunnerError, stage_label: str) -> StepOutcome:
            if not reattach_job:
                step_state["attempts"] = max(0, step_attempt - 1)
            step_state["status"] = "pending"
            step_state["last_error"] = f"preempted during {stage_label} (404/401): {exc.message}"
            cur = self.state.data.get("current")
            if isinstance(cur, dict):
                cur["active_job"] = None
                cur["active_step"] = None
            self.state.save()
            if obs is not None:
                obs.log_warn(f"step={step.id} session '{session}' lost during {stage_label}: {exc.message}")
            if self.status_callback:
                self.status_callback(
                    f"[mlr] WARNING: session '{session}' lost during {stage_label} (NOT_FOUND); "
                    "treating as preemption for re-acquire."
                )
            return StepOutcome(
                step_id=step.id,
                status="preempted",
                io_quiet_verified=io_quiet_verified,
                error=step_state["last_error"],
            )

        ctrl_delay = 5.0 if self.poll_interval_s > 0 else 0.0
        io_quiet_verified = False
        try:
            _retry_control(
                lambda: self.wait_for_prefetches(session, step.inputs),
                label=f"wait_for_prefetches({step.id})",
                base_delay_s=ctrl_delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )

            if step.io == "quiet":
                io_quiet_verified = _retry_control(
                    lambda: self._enter_quiet_mode(session),
                    label=f"enter_quiet_mode({step.id})",
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
            else:
                self.ensure_watchers(session, run_id)
                if step.prefetch:
                    _retry_control(
                        lambda: self.start_prefetches(session, step.prefetch),
                        label=f"start_prefetches({step.id})",
                        base_delay_s=ctrl_delay,
                        sleep_fn=self.sleep_fn,
                        status_callback=self.status_callback,
                    )
        except RunnerError as exc:
            if is_session_lost_error(exc, check_alive=lambda: self._is_session_alive(session)):
                return _preempted_before_launch(exc, "watch.start/pre-launch")
            raise

        job_name = reattach_job or f"{step.id}-a{step_attempt}"
        stop_file = job_stop_file_path(job_name)
        progress_file = job_progress_file_path(job_name)
        inputs_map = {inp.alias: f"{VM_MLR_ROOT}/inputs/{inp.alias}" for inp in self.plan.inputs}
        step_grace_s = step.effective_stop_grace_s(self.grace_s)

        cur_code_sha = str((self.state.data.get("commit") or {}).get("sha") or "")
        code_revs = self.state.data.get("code_revisions")
        cur_code_rev = str(max(0, len(code_revs) - 1)) if isinstance(code_revs, list) and code_revs else "0"

        step_state["status"] = "running"
        step_state["gpu"] = gpu
        step_state["run_id"] = run_id
        if cur_code_sha:
            step_state["code_sha"] = cur_code_sha
        now_epoch = time.time()
        if step_attempt <= 1 or step_state.get("first_started_epoch") is None:
            step_state["first_started_epoch"] = now_epoch
        step_state["last_started_epoch"] = now_epoch
        self.state.data["current"]["active_step"] = step.id
        self.state.data["current"]["active_job"] = job_name
        self.state.save()

        self.ledger.append(
            "step_start",
            attempt=attempt_num,
            session=session,
            gpu=gpu,
            note=f"step={step.id} io={step.io} attempt={step_attempt}",
        )

        step_env_for_redact: dict[str, str] = {}
        if not reattach_job:
            cmd = build_mlr_step_cmd(
                step=step,
                job_name=job_name,
                run_id=run_id,
                attempt=step_attempt,
                gpu=gpu,
                session=session,
                io_quiet_verified=io_quiet_verified,
                inputs_map=inputs_map,
                venv_path=self.effective_venv,
            )
            # P1-4: Resolve env_from_local from local os.environ (never persisted in plan.toml)
            local_env_resolved: dict[str, str] = {}
            missing_local: list[str] = []
            for k in step.env_from_local:
                val = os.environ.get(k)
                if val is None:
                    missing_local.append(k)
                else:
                    local_env_resolved[k] = val
            if missing_local:
                raise RunnerError(
                    ErrorClass.GUARDRAIL,
                    f"Step '{step.id}' requires local environment variable(s) not set: {', '.join(missing_local)}",
                    exit_code=ExitCode.GUARDRAIL,
                    details={"step": step.id, "missing_env": missing_local},
                )
            # B6, B7 & P1-4: MLR_STOP_FILE matches operator's <job_dir>/STOP; env goes ONLY via --env-file
            env_vars = {
                "HF_HUB_OFFLINE": "1",
                "HF_DATASETS_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "MLR_RUN_ID": run_id,
                "MLR_OUT": f"{VM_MLR_ROOT}/out/{run_id}",
                "MLR_CKPT_DIR": VM_CKPT_DIR,
                "MLR_STOP_FILE": stop_file,
                "MLR_PROGRESS_FILE": progress_file,
                **({"MLR_CODE_SHA": cur_code_sha, "MLR_CODE_REV": cur_code_rev} if cur_code_sha else {}),
                **step.env,
                **local_env_resolved,
            }
            step_env_for_redact = dict(local_env_resolved)
            num_lock = self._effective_numerics_lock()
            if num_lock is not None:
                env_vars["MLR_NUMERICS_LOCK"] = json.dumps(num_lock, ensure_ascii=False)
            elif self.plan.numerics is not None:
                env_vars["MLR_NUMERICS_LOCK"] = "{}"

            try:
                self._idempotent_job_launch(
                    session=session,
                    job_name=job_name,
                    cmd=cmd,
                    env_vars=env_vars,
                )
            except RunnerError as exc:
                if is_session_lost_error(exc, check_alive=lambda: self._is_session_alive(session)):
                    return _preempted_before_launch(exc, "job.launch")
                raise

        step_start_mono = self.clock_fn()
        step_timeout_s = max(1.0, float(step.timeout_min) * 60.0)
        health_monitor = StepHealthMonitor(
            step_id=step.id,
            step_kind=step.kind,
            gpu=gpu,
            start_mono=step_start_mono,
            attempt=step_attempt,
            stall_action=step.stall_action if step.stall_action is not None else self.plan.stall_action,
            stall_timeout_min=(
                step.stall_timeout_min if step.stall_timeout_min is not None else self.plan.stall_timeout_min
            ),
            stall_warn_min=step.stall_warn_min if step.stall_warn_min is not None else self.plan.stall_warn_min,
            gpu_idle_warn_min=(
                step.gpu_idle_warn_min if step.gpu_idle_warn_min is not None else self.plan.gpu_idle_warn_min
            ),
            stall_grace_min=step.stall_grace_min if step.stall_grace_min is not None else self.plan.stall_grace_min,
            ram_warn_pct=step.ram_warn_pct if step.ram_warn_pct is not None else self.plan.ram_warn_pct,
        )
        transient_since: float | None = None
        transient_streak = 0
        exit_code: int | None = None
        stall_kill_reason: str | None = None
        last_log_tail: str = ""
        last_report_mono: float | None = None

        abort_sentinel = self.state.state_path.parent / "ABORT"
        skip_sentinel = self.state.state_path.parent / "SKIP_STEP"
        try:
            while True:
                iter_start = self.clock_fn()

                # Backlog #3: Apply any live `BUDGET_OVERRIDE.json` and ALWAYS sync active step timeout_min
                # from latest `self.plan.steps` (even if consumed earlier during `_check_budget_and_wall`)!
                self.apply_pending_budget_override(
                    active_step_id=step.id,
                    attempt_num=attempt_num,
                    session=session,
                    gpu=gpu,
                    fallback_balance=cu_before,
                )
                for updated_st in self.plan.steps:
                    if updated_st.id == step.id:
                        step = updated_st
                        step_timeout_s = max(1.0, float(step.timeout_min) * 60.0)
                        break

                # P1-7: Cooperative soft-stop when runs/<key>/ABORT sentinel is present
                if abort_sentinel.exists():
                    try:
                        self.operator.job_kill(
                            session=session, job=job_name, grace=f"{step_grace_s}s", base_dir=VM_JOBS_DIR
                        )
                    except RunnerError as exc:
                        if obs is not None:
                            obs.record_swallowed_error(
                                "step.abort_job_kill", exc, fallback="continue_abort", meta={"job": job_name}
                            )
                    step_state["status"] = "stopped"
                    step_state["last_error"] = "aborted via cooperative ABORT sentinel"
                    self.state.save()
                    return StepOutcome(
                        step_id=step.id,
                        status="aborted",
                        exit_code=75,
                        io_quiet_verified=io_quiet_verified,
                        error=step_state["last_error"],
                    )

                # P1: Cooperative skip-step when runs/<key>/SKIP_STEP sentinel is present
                if self._check_skip_sentinel(step.id):
                    try:
                        self.operator.job_kill(
                            session=session, job=job_name, grace=f"{step_grace_s}s", base_dir=VM_JOBS_DIR
                        )
                    except RunnerError as exc:
                        if obs is not None:
                            obs.record_swallowed_error(
                                "step.skip_job_kill", exc, fallback="continue_skip", meta={"job": job_name}
                            )
                    try:
                        skip_sentinel.unlink(missing_ok=True)
                    except OSError as exc:
                        if obs is not None:
                            obs.record_swallowed_error(
                                "step.skip_unlink", exc, fallback="ignore_unlink_error"
                            )
                    try:
                        self.bridge.push(
                            session,
                            src_vm=f"{VM_MLR_ROOT}/out/{run_id}",
                            dest_drive_rel=f"outputs/{run_id}",
                        )
                    except RunnerError as exc:
                        if obs is not None:
                            obs.record_swallowed_error(
                                "step.skip_push_outputs", exc, fallback="continue_skip", meta={"run_id": run_id}
                            )
                    step_state["status"] = "done"
                    step_state["last_error"] = "skipped via SKIP_STEP sentinel"
                    self.state.data["current"]["active_job"] = None
                    self.state.data["current"]["active_step"] = None
                    self.state.save()
                    self.ledger.append(
                        "step_end",
                        attempt=attempt_num,
                        session=session,
                        gpu=gpu,
                        note=f"step={step.id} status=done exit_code=75 skipped=true",
                    )
                    return StepOutcome(
                        step_id=step.id,
                        status="done",
                        exit_code=75,
                        io_quiet_verified=io_quiet_verified,
                        error=step_state["last_error"],
                    )

                # P0-4: Cooperative per-step timeout_min using step_grace_s (not 30s hard kill)
                if (self.clock_fn() - step_start_mono) >= step_timeout_s:
                    if obs is not None:
                        tail_to_log = last_log_tail
                        if not tail_to_log.strip():
                            tail_to_log = self._fetch_remote_step_log_tail(
                                session=session,
                                run_id=run_id,
                                step_id=step.id,
                                step_attempt=step_attempt,
                                job_name=job_name,
                            )
                        obs.record_step_tail(
                            step_id=step.id,
                            job_name=job_name,
                            exit_code=124,
                            tail=tail_to_log,
                            reason=f"step timed out after {step.timeout_min} min",
                            env=step_env_for_redact,
                        )
                    try:
                        self.operator.job_kill(
                            session=session, job=job_name, grace=f"{step_grace_s}s", base_dir=VM_JOBS_DIR
                        )
                    except RunnerError as exc:
                        if obs is not None:
                            obs.record_swallowed_error(
                                "step.timeout_job_kill", exc, fallback="mark_timeout_failed", meta={"job": job_name}
                            )
                    step_state["status"] = "failed"
                    step_state["last_error"] = f"step timed out after {step.timeout_min} min"
                    self._record_step_failure(
                        step_state,
                        attempt=step_attempt,
                        exit_code=124,
                        tail=last_log_tail,
                        duration_s=None if reattach_job else (self.clock_fn() - step_start_mono),
                        error=step_state["last_error"],
                    )
                    self.state.save()
                    return StepOutcome(
                        step_id=step.id,
                        status="failed",
                        exit_code=124,
                        io_quiet_verified=io_quiet_verified,
                        error=step_state["last_error"],
                    )

                try:
                    prog = self.operator.job_progress(
                        session=session,
                        job=job_name,
                        lines=40,
                        timeout=60.0,
                        base_dir=VM_JOBS_DIR,
                    )
                    transient_since = None
                    transient_streak = 0
                except RunnerError as exc:
                    if exc.error_class == ErrorClass.NOT_FOUND or exc.exit_code == ExitCode.NOT_FOUND:
                        # P0-2: Positive-evidence principle — probe _is_session_alive before declaring preemption
                        if not self._is_session_alive(session):
                            step_state["status"] = "pending"
                            step_state["last_error"] = "preempted"
                            self.state.save()
                            return StepOutcome(
                                step_id=step.id,
                                status="preempted",
                                io_quiet_verified=io_quiet_verified,
                                error=exc.message,
                            )
                        transient_streak += 1
                        if transient_since is None:
                            transient_since = self.clock_fn()
                        backoff = min(60.0, 2.0 ** min(transient_streak, 6))
                        if obs is not None:
                            obs.record_retry(
                                label=f"job_progress({job_name}).not_found_live",
                                attempt=transient_streak,
                                max_attempts=0,
                                delay_s=backoff,
                                exc=exc,
                                tool="colab-operator",
                                op="job.progress",
                            )
                        if self.status_callback:
                            self.status_callback(
                                f"[mlr] WARNING: job_progress returned NOT_FOUND but session '{session}' is still alive; retrying"
                            )
                        # HIGH-3: Never bypass budget circuit-breaker or 24h rotation during live NOT_FOUND retry
                        budget_outcome = self._handle_budget_and_wall(
                            step=step,
                            step_state=step_state,
                            session=session,
                            job_name=job_name,
                            gpu=gpu,
                            attempt_num=attempt_num,
                            attempt_started_iso=attempt_started_iso,
                            attempt_start_mono=attempt_start_mono,
                            cu_before=cu_before,
                            step_grace_s=step_grace_s,
                            io_quiet_verified=io_quiet_verified,
                            vm_born_at_iso=vm_born_at_iso,
                        )
                        if budget_outcome is not None:
                            return budget_outcome
                        self.sleep_fn(backoff)
                        continue
                    # B9 & P0-2: Retry transient/network blips; never kill a healthy live VM after 15 min
                    if exc.retryable or exc.error_class == ErrorClass.TRANSIENT:
                        now_m = self.clock_fn()
                        if transient_since is None:
                            transient_since = now_m
                        transient_streak += 1
                        if (now_m - transient_since) < self.max_transient_s:
                            backoff = min(60.0, 2.0 ** min(transient_streak, 6))
                            if obs is not None:
                                obs.record_retry(
                                    label=f"job_progress({job_name}).transient",
                                    attempt=transient_streak,
                                    max_attempts=0,
                                    delay_s=backoff,
                                    exc=exc,
                                    tool="colab-operator",
                                    op="job.progress",
                                )
                            self.sleep_fn(backoff)
                            continue
                        # Exceeded transient window: only declare preemption on positive evidence (session gone)
                        if not self._is_session_alive(session):
                            step_state["status"] = "pending"
                            step_state["last_error"] = "preempted (session lost after transient errors)"
                            self.state.save()
                            return StepOutcome(
                                step_id=step.id,
                                status="preempted",
                                io_quiet_verified=io_quiet_verified,
                                error=step_state["last_error"],
                            )
                        # Session still alive: switch to long backoff + alert rather than destroying healthy GPU
                        self.ledger.append(
                            "control_stall",
                            attempt=attempt_num,
                            session=session,
                            gpu=gpu,
                            note=f"transient errors exceeded {self.max_transient_s:.0f}s but session alive; continuing with long backoff: {exc.message}",
                        )
                        long_backoff = 120.0 if self.poll_interval_s > 0 else 0.0
                        if obs is not None:
                            obs.record_retry(
                                label=f"job_progress({job_name}).control_stall",
                                attempt=transient_streak,
                                max_attempts=0,
                                delay_s=long_backoff,
                                exc=exc,
                                tool="colab-operator",
                                op="job.progress",
                            )
                        if self.status_callback:
                            self.status_callback(
                                f"[mlr] WARNING: control_stall — transient errors >{self.max_transient_s:.0f}s "
                                f"on live session '{session}'; using long backoff instead of teardown"
                            )
                        self.state.touch_heartbeat()
                        # HIGH-3: Enforce budget circuit-breaker and 24h rotation even during control_stall long backoff
                        budget_outcome = self._handle_budget_and_wall(
                            step=step,
                            step_state=step_state,
                            session=session,
                            job_name=job_name,
                            gpu=gpu,
                            attempt_num=attempt_num,
                            attempt_started_iso=attempt_started_iso,
                            attempt_start_mono=attempt_start_mono,
                            cu_before=cu_before,
                            step_grace_s=step_grace_s,
                            io_quiet_verified=io_quiet_verified,
                            vm_born_at_iso=vm_born_at_iso,
                        )
                        if budget_outcome is not None:
                            return budget_outcome
                        self.sleep_fn(long_backoff)
                        continue
                    raise

                prog_tail = self._extract_progress_tail(prog)
                if prog_tail:
                    last_log_tail = prog_tail

                jstate = prog.get("state")
                if jstate in ("exited", "done"):
                    raw_rc = prog.get("exit_code")
                    # B3: NEVER coerce None exit_code (SIGKILL/OOM lost=true) to 0!
                    if raw_rc is None:
                        if not self._is_session_alive(session):
                            step_state["status"] = "pending"
                            step_state["last_error"] = "preempted (job lost and session gone)"
                            self.state.save()
                            return StepOutcome(
                                step_id=step.id,
                                status="preempted",
                                io_quiet_verified=io_quiet_verified,
                                error=step_state["last_error"],
                            )
                        if obs is not None:
                            tail_to_log = last_log_tail
                            if not tail_to_log.strip():
                                tail_to_log = self._fetch_remote_step_log_tail(
                                    session=session,
                                    run_id=run_id,
                                    step_id=step.id,
                                    step_attempt=step_attempt,
                                    job_name=job_name,
                                )
                            obs.record_step_tail(
                                step_id=step.id,
                                job_name=job_name,
                                exit_code=None,
                                tail=tail_to_log,
                                reason="job exited without exit_code (SIGKILL/OOM lost=true)",
                                env=step_env_for_redact,
                            )
                        step_state["status"] = "failed"
                        step_state["last_error"] = "job exited without exit_code (SIGKILL/OOM lost=true)"
                        self._record_step_failure(
                            step_state,
                            attempt=step_attempt,
                            exit_code=-1,
                            tail=last_log_tail,
                            duration_s=None if reattach_job else (self.clock_fn() - step_start_mono),
                            error=step_state["last_error"],
                        )
                        self.state.save()
                        return StepOutcome(
                            step_id=step.id,
                            status="failed",
                            exit_code=-1,
                            io_quiet_verified=io_quiet_verified,
                            error=step_state["last_error"],
                        )
                    exit_code = int(raw_rc)
                    if exit_code != 0:
                        tail_to_log = last_log_tail
                        if not tail_to_log.strip():
                            tail_to_log = self._fetch_remote_step_log_tail(
                                session=session,
                                run_id=run_id,
                                step_id=step.id,
                                step_attempt=step_attempt,
                                job_name=job_name,
                            )
                        if obs is not None:
                            obs.record_step_tail(
                                step_id=step.id,
                                job_name=job_name,
                                exit_code=exit_code,
                                tail=tail_to_log,
                                reason=f"step exited with rc={exit_code}",
                                env=step_env_for_redact,
                            )
                        if exit_code != 78:
                            self._record_step_failure(
                                step_state,
                                attempt=step_attempt,
                                exit_code=exit_code,
                                tail=tail_to_log,
                                duration_s=None if reattach_job else (self.clock_fn() - step_start_mono),
                            )
                    break
                if jstate == "missing":
                    if not self._is_session_alive(session):
                        step_state["status"] = "pending"
                        step_state["last_error"] = "preempted (job missing and session gone)"
                        self.state.save()
                        return StepOutcome(
                            step_id=step.id,
                            status="preempted",
                            io_quiet_verified=io_quiet_verified,
                            error=step_state["last_error"],
                        )
                    if obs is not None:
                        tail_to_log = last_log_tail
                        if not tail_to_log.strip():
                            tail_to_log = self._fetch_remote_step_log_tail(
                                session=session,
                                run_id=run_id,
                                step_id=step.id,
                                step_attempt=step_attempt,
                                job_name=job_name,
                            )
                        obs.record_step_tail(
                            step_id=step.id,
                            job_name=job_name,
                            exit_code=1,
                            tail=tail_to_log,
                            reason=f"Job '{job_name}' went missing on VM",
                            env=step_env_for_redact,
                        )
                    self._record_step_failure(
                        step_state,
                        attempt=step_attempt,
                        exit_code=1,
                        tail=last_log_tail,
                        duration_s=None if reattach_job else (self.clock_fn() - step_start_mono),
                        error=f"Job '{job_name}' went missing on VM",
                    )
                    self.state.save()
                    return StepOutcome(
                        step_id=step.id,
                        status="failed",
                        exit_code=1,
                        io_quiet_verified=io_quiet_verified,
                        error=f"Job '{job_name}' went missing on VM",
                    )

                # Zero-RPC runtime health monitor (cpu_stall / gpu_idle_chatty / ram_high)
                health_decision = health_monitor.observe(
                    prog, now_mono=self.clock_fn(), log_tail=last_log_tail
                )
                if health_decision.alerts:
                    for alert in health_decision.alerts:
                        saved_alert = append_state_alert(self.state.data, alert)
                        if obs is not None:
                            obs.record_step_alert(saved_alert)
                        self.ledger.append(
                            "step_alert",
                            attempt=attempt_num,
                            session=session,
                            gpu=gpu,
                            note=f"seq={saved_alert['seq']} code={saved_alert['code']} step={step.id}: {saved_alert['message']}",
                        )
                        if self.status_callback:
                            self.status_callback(
                                f"[mlr] ALERT({saved_alert['code']}#{saved_alert['seq']}): {saved_alert['message']}"
                            )
                    self.state.save()

                if health_decision.trigger_action in ("hold", "kill"):
                    stall_reason = health_decision.trigger_reason or f"cpu_stall on step '{step.id}'"
                    try:
                        self.operator.job_kill(
                            session=session, job=job_name, grace="30s", base_dir=VM_JOBS_DIR
                        )
                    except RunnerError as kill_exc:
                        if obs is not None:
                            obs.record_swallowed_error(
                                "step.stall_job_kill",
                                kill_exc,
                                fallback="continue_stall_action",
                                meta={"job": job_name, "action": health_decision.trigger_action},
                            )
                    if health_decision.trigger_action == "hold":
                        self._record_step_failure(
                            step_state,
                            attempt=step_attempt,
                            exit_code=124,
                            tail=last_log_tail,
                            duration_s=None if reattach_job else (self.clock_fn() - step_start_mono),
                            error=stall_reason,
                        )
                        step_state["status"] = "failed"
                        step_state["last_error"] = stall_reason
                        self.state.data["current"]["active_job"] = None
                        self.state.data["current"]["active_step"] = None
                        self.state.save()
                        self.ledger.append(
                            "step_end",
                            attempt=attempt_num,
                            session=session,
                            gpu=gpu,
                            note=f"step={step.id} status=stall_hold exit_code=124",
                        )
                        return StepOutcome(
                            step_id=step.id,
                            status="stall_hold",
                            exit_code=124,
                            io_quiet_verified=io_quiet_verified,
                            error=stall_reason,
                            log_tail=last_log_tail,
                        )
                    exit_code = 124
                    stall_kill_reason = stall_reason
                    self._record_step_failure(
                        step_state,
                        attempt=step_attempt,
                        exit_code=124,
                        tail=last_log_tail,
                        duration_s=None if reattach_job else (self.clock_fn() - step_start_mono),
                        error=stall_reason,
                    )
                    self.state.save()
                    break

                budget_outcome = self._handle_budget_and_wall(
                    step=step,
                    step_state=step_state,
                    session=session,
                    job_name=job_name,
                    gpu=gpu,
                    attempt_num=attempt_num,
                    attempt_started_iso=attempt_started_iso,
                    attempt_start_mono=attempt_start_mono,
                    cu_before=cu_before,
                    step_grace_s=step_grace_s,
                    io_quiet_verified=io_quiet_verified,
                    vm_born_at_iso=vm_born_at_iso,
                )
                if budget_outcome is not None:
                    return budget_outcome

                # P1-7: Control loop stall watchdog (>5 min for a single poll iteration)
                iter_dt = self.clock_fn() - iter_start
                if iter_dt > 300.0:
                    self.ledger.append(
                        "control_stall",
                        attempt=attempt_num,
                        session=session,
                        gpu=gpu,
                        note=f"single poll iteration took {iter_dt:.1f}s (>300s) during step={step.id}",
                    )
                    if obs is not None:
                        obs.log_warn(
                            f"control_stall — single poll iteration took {iter_dt:.1f}s (>300s) during step={step.id}"
                        )
                    if self.status_callback:
                        self.status_callback(
                            f"[mlr] WARNING: control_stall — single poll iteration took {iter_dt:.1f}s (>300s)"
                        )

                now_rep = self.clock_fn()
                should_report = (
                    last_report_mono is None
                    or self.report_every_s <= 0
                    or (now_rep - last_report_mono) >= self.report_every_s
                )
                if should_report:
                    last_report_mono = now_rep
                    progress_msg = (
                        f"[mlr] state=RUNNING step={step.id} gpu={gpu} "
                        f"cu={self.state.data['cu']['consumed_total']:.2f}/{self.plan.cu_budget}"
                    )
                    if self.status_callback:
                        self.status_callback(progress_msg)
                    if obs is not None:
                        obs.log_info(progress_msg, routine=True)
                self.sleep_fn(self.poll_interval_s)
        finally:
            if step.io == "quiet":
                try:
                    self._exit_quiet_mode(session, run_id)
                except RunnerError as exc:
                    if obs is not None:
                        obs.record_swallowed_error(
                            "step.exit_quiet_mode", exc, fallback="continue_after_quiet_step", meta={"step": step.id}
                        )

        try:
            self.bridge.push(
                session,
                src_vm=f"{VM_MLR_ROOT}/out/{run_id}",
                dest_drive_rel=f"outputs/{run_id}",
            )
        except RunnerError as exc:
            if obs is not None:
                obs.record_swallowed_error(
                    "step.post_push_outputs", exc, fallback="defer_to_collecting", meta={"step": step.id}
                )

        # Stage 2: Exit 78 (EX_CONFIG) -> GPU incompatible with numerics lock; exclude GPU and do NOT consume step retries
        if exit_code == 78:
            step_state["attempts"] = max(0, step_attempt - 1)
            step_state["status"] = "pending"
            step_state["last_error"] = f"GPU {gpu} incompatible with numerics lock (exit 78)"
            self.state.record_excluded_gpu(gpu, reason=f"step {step.id} exited 78")
            self.state.data["current"]["active_job"] = None
            self.state.data["current"]["active_step"] = None
            self.state.save()
            self.ledger.append(
                "step_end",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                note=f"step={step.id} status=incompatible_gpu exit_code=78",
            )
            return StepOutcome(
                step_id=step.id,
                status="incompatible_gpu",
                exit_code=78,
                io_quiet_verified=io_quiet_verified,
                error=step_state["last_error"],
            )

        if exit_code == 0:
            self._read_and_persist_numerics(run_id, step.id)

        marker = self._read_remote_marker(run_id, step.id)
        if marker is None:
            now = utc_now_iso()
            marker = {
                "schema_version": 1,
                "step_id": step.id,
                "status": "done" if exit_code == 0 else ("stopped" if exit_code == 75 else "failed"),
                "attempt": step_attempt,
                "gpu": gpu,
                "session": session,
                "started_at": now,
                "ended_at": now,
                "exit_code": exit_code,
                "duration_s": 0.0,
                "io_policy": step.io,
                "io_quiet_verified": io_quiet_verified,
                "resumed_from_ckpt": None,
                "env": {
                    **redact_env(
                        {
                            "HF_HUB_OFFLINE": "1",
                            "HF_DATASETS_OFFLINE": "1",
                            "TRANSFORMERS_OFFLINE": "1",
                        }
                    ),
                    **{k: "***" for k in sorted(set(step.env.keys()) | set(step.env_from_local))},
                },
                "outputs": [],
                "log": f"logs/{step.id}.attempt{step_attempt}.log",
                **({"code_sha": cur_code_sha} if cur_code_sha else {}),
            }

        final_status = "done" if exit_code == 0 else ("stopped" if exit_code == 75 else "failed")
        step_state["status"] = final_status
        step_state["kind"] = step.kind
        step_state["marker"] = f"outputs/{run_id}/steps/{step.id}.json"
        # S4: persist actual marker io_quiet_verified so manifest reads from marker rather than inferring
        step_state["io_quiet_verified"] = bool(marker.get("io_quiet_verified", io_quiet_verified))
        if marker.get("duration_s") is not None:
            step_state["duration_s"] = marker.get("duration_s")
        if marker.get("code_sha"):
            step_state["code_sha"] = str(marker["code_sha"])
        marker_outputs = marker.get("outputs")
        if isinstance(marker_outputs, list):
            step_state["outputs"] = [
                str(o["path"]) for o in marker_outputs if isinstance(o, dict) and o.get("path")
            ]
        gpu_metrics = marker.get("gpu_metrics")
        if isinstance(gpu_metrics, dict):
            step_state["gpu_metrics"] = gpu_metrics
        step_state["last_error"] = None if exit_code == 0 else (stall_kill_reason or f"exit_code={exit_code}")
        self.state.data["current"]["active_job"] = None
        self.state.data["current"]["active_step"] = None
        self.state.save()

        if isinstance(gpu_metrics, dict):
            if obs is not None:
                gpu_alert = obs.record_step_metrics(
                    step_id=step.id,
                    kind=step.kind,
                    gpu=gpu,
                    duration_s=marker.get("duration_s"),
                    gpu_metrics=gpu_metrics,
                )
            else:
                gpu_alert = evaluate_step_gpu_alert(
                    step_id=step.id,
                    kind=step.kind,
                    gpu=gpu,
                    duration_s=marker.get("duration_s"),
                    gpu_metrics=gpu_metrics,
                )
            if gpu_alert is not None and self.status_callback:
                self.status_callback(gpu_alert["suggestion"])

        self.ledger.append(
            "step_end",
            attempt=attempt_num,
            session=session,
            gpu=gpu,
            note=f"step={step.id} status={final_status} exit_code={exit_code}",
        )
        return StepOutcome(
            step_id=step.id,
            status=final_status,
            exit_code=exit_code,
            io_quiet_verified=step_state["io_quiet_verified"],
            marker=marker,
            log_tail=last_log_tail,
        )
