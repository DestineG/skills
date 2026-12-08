"""Step scheduling, IO policy (quiet/overlap), prefetching, and remote job polling."""

from __future__ import annotations

import json
import os
import shlex
import time
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

from colab_ml_runner.adapters.bridge import BridgeAdapter
from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import redact_env
from colab_ml_runner.ledger import CULedger, evaluate_budget
from colab_ml_runner.plan import ExperimentPlan, StepSpec
from colab_ml_runner.state import StateStore, parse_iso_utc, utc_now_iso

T = TypeVar("T")

VM_MLR_ROOT = "/content/mlr"
VM_CODE_DIR = f"{VM_MLR_ROOT}/code"
VM_CKPT_DIR = f"{VM_MLR_ROOT}/ckpt"
VM_JOBS_DIR = f"{VM_MLR_ROOT}/jobs"
VM_STEP_SCRIPT = f"{VM_MLR_ROOT}/mlr_step.py"


def _retry_control(
    fn: Callable[[], T],
    *,
    label: str,
    max_attempts: int = 4,
    base_delay_s: float = 5.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    status_callback: Callable[[str], None] | None = None,
) -> T:
    """Unified control-plane retry wrapper for transient/retryable errors (P0-2)."""
    last_exc: RunnerError | None = None
    for attempt in range(max(1, max_attempts)):
        try:
            return fn()
        except RunnerError as exc:
            last_exc = exc
            if not (exc.retryable or exc.error_class == ErrorClass.TRANSIENT) or attempt == max_attempts - 1:
                raise
            delay = min(60.0, base_delay_s * (2**attempt)) if base_delay_s > 0 else 0.0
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


def check_rclone_idle(operator: OperatorAdapter, session: str) -> bool:
    """Verify no active `rclone` process is running on the VM before a `quiet` step (R8, S3, P1-6).

    Stopped (`T`/`t` from `watch pause` SIGSTOP) and zombie (`Z`) rclone processes are treated as idle.
    Fail-closed if the `RCLONE_PIDS=` sentinel line is missing.
    """
    code = (
        "import subprocess\n"
        "p = subprocess.run(['pgrep', '-x', 'rclone'], capture_output=True, text=True)\n"
        "pids = [x.strip() for x in p.stdout.splitlines() if x.strip()]\n"
        "active = []\n"
        "for pid in pids:\n"
        "    try:\n"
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
    # Fail-closed (S3): if sentinel line is missing, do not assume rclone is idle
    return False


def job_stop_file_path(job_name: str, base_dir: str = VM_JOBS_DIR) -> str:
    """Unified STOP file path matching `colab-operator job kill` (<base_dir>/<job>/STOP, B6)."""
    return f"{base_dir.rstrip('/')}/{job_name}/STOP"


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
        "--stop-file",
        shlex.quote(stop_file),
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
        self._active_prefetches: dict[str, str] = {}  # alias -> job tag
        self._watchers_started: bool = False
        self._usage_fail_streak: int = 0

    def reset_session_state(self) -> None:
        """Reset per-VM watcher and prefetch tracking after preemption or VM replacement (P0-1)."""
        self._watchers_started = False
        self._active_prefetches.clear()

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
        for tag in self._watcher_tags():
            try:
                self.bridge.watch_stop(session, tag=tag, grace=30)
            except RunnerError:
                pass
        for tag in list(self._active_prefetches.values()):
            try:
                self.bridge.jobs_stop(session, tag=tag, grace=30)
            except RunnerError:
                pass
        self._active_prefetches.clear()
        self._watchers_started = False

    def wait_for_prefetches(self, session: str, aliases: tuple[str, ...]) -> None:
        """Wait for any background prefetch jobs needed by the upcoming step; fallback to foreground pull (R9)."""
        targets = list(aliases) if aliases else list(self._active_prefetches.keys())
        for alias in targets:
            tag = self._active_prefetches.pop(alias, None)
            if not tag:
                continue
            try:
                self.bridge.jobs_wait(session, tag=tag, poll=15, timeout=3600)
            except RunnerError:
                inp_meta = (self.state.data.get("stage0", {}).get("inputs") or {}).get(alias)
                if inp_meta and inp_meta.get("drive_path"):
                    self.bridge.pull(
                        session,
                        src_drive_rel=inp_meta["drive_path"],
                        dest_vm=f"{VM_MLR_ROOT}/inputs/{alias}",
                        background=False,
                    )
                else:
                    raise

    def start_prefetches(self, session: str, aliases: tuple[str, ...]) -> None:
        """Launch background pulls for upcoming inputs listed in `step.prefetch` (R9)."""
        stage0_inputs = self.state.data.get("stage0", {}).get("inputs") or {}
        for alias in aliases:
            if alias in self._active_prefetches:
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
        except (RunnerError, json.JSONDecodeError):
            return None

    def _is_session_alive(self, session: str) -> bool:
        try:
            live = {s["name"] for s in (self.operator.sessions().get("sessions") or [])}
            return session in live
        except RunnerError:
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
    ) -> str:
        """Returns 'ok' | 'soft_stop' | 'hard_abort' | 'session_rotate'. Uses non-compounding prior_attempts (B5)."""
        wall_s_mono = max(0.0, self.clock_fn() - attempt_start_mono)
        now_dt = parse_iso_utc(utc_now_iso())
        wall_s_iso = max(0.0, (now_dt - parse_iso_utc(attempt_started_iso)).total_seconds())
        elapsed_h = max(wall_s_mono, wall_s_iso) / 3600.0

        # P0-4: Proactive Colab 24h session rotation (default 23.3h) before hard preemption
        if (
            self.plan.session_max_hours > 0
            and elapsed_h >= self.plan.session_max_hours
            and elapsed_h < self.plan.max_gpu_hours
        ):
            self.ledger.append(
                "session_rotate",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                note=f"proactive 24h rotation triggered ({elapsed_h:.2f}h >= {self.plan.session_max_hours}h)",
            )
            return "session_rotate"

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
            # Fall back to known official_rate_per_hr * elapsed_hours if available so circuit-breaker stays active
            known_rate: float | None = None
            for att in self.state.data.get("attempts", []):
                if att["attempt"] == attempt_num and att.get("official_rate_per_hr"):
                    known_rate = float(att["official_rate_per_hr"])
                    break
            if known_rate is not None and known_rate > 0:
                prior_attempts = float(self.state.data["cu"].get("consumed_prior_attempts") or 0.0)
                decision = evaluate_budget(
                    cu_budget=self.plan.cu_budget,
                    balance_start=cu_before,
                    balance_now=None,
                    rate_per_hr=known_rate,
                    elapsed_hours=elapsed_h,
                    prior_consumed=prior_attempts,
                )
                self.state.data["cu"]["consumed_total"] = decision.consumed
                self.state.touch_heartbeat()
                if decision.action != "ok":
                    self.ledger.append(
                        "budget_trip",
                        attempt=attempt_num,
                        session=session,
                        gpu=gpu,
                        rate_per_hr=known_rate,
                        own_sessions=1,
                        note=f"budget {decision.action} (rate fallback after usage error): {decision.consumed:.2f}/{decision.budget:.2f} CU",
                    )
                    self.state.data["cu"]["tripped"] = True
                    self.state.save()
                return decision.action
            self.state.touch_heartbeat()
            return "ok"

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
        if self.ledger.contaminated:
            self.state.data["cu"]["contaminated"] = True

        for att in self.state.data.get("attempts", []):
            if att["attempt"] == attempt_num and att.get("official_rate_per_hr") is None and rate and float(rate) > 0:
                att["official_rate_per_hr"] = float(rate)

        # B5: Always compute total from frozen prior_attempts + current attempt (never compound!)
        prior_attempts = float(self.state.data["cu"].get("consumed_prior_attempts") or 0.0)
        decision = evaluate_budget(
            cu_budget=self.plan.cu_budget,
            balance_start=cu_before,
            balance_now=bal,
            rate_per_hr=rate,
            elapsed_hours=elapsed_h,
            prior_consumed=prior_attempts,
        )
        self.state.data["cu"]["consumed_total"] = decision.consumed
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
                note=f"budget {decision.action}: {decision.consumed:.2f}/{decision.budget:.2f} CU",
            )
            self.state.data["cu"]["tripped"] = True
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
        except (RunnerError, json.JSONDecodeError):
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
                except RunnerError:
                    pass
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
    ) -> StepOutcome | None:
        """Evaluate budget/wall/24h-rotation and return terminal StepOutcome if triggered, else None."""
        budget_action = self._check_budget_and_wall(
            attempt_num=attempt_num,
            session=session,
            gpu=gpu,
            attempt_started_iso=attempt_started_iso,
            attempt_start_mono=attempt_start_mono,
            cu_before=cu_before,
        )
        if budget_action == "session_rotate":
            # P0-4 & CRITICAL-2: Send cooperative STOP only; final watcher-stop + single push runs in _release_session_for_reacquire
            try:
                self.operator.job_kill(
                    session=session, job=job_name, grace=f"{step_grace_s}s", base_dir=VM_JOBS_DIR
                )
            except RunnerError:
                pass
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
            except RunnerError:
                pass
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
            except RunnerError:
                pass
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
        except (OSError, json.JSONDecodeError):
            pass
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
    ) -> StepOutcome:
        """Run (or reattach to) a single step with IO policy, budget checks, timeout, and preemption handling."""
        step_state = self.state.data["steps"][step.id]
        step_attempt = int(step_state.get("attempts", 0))
        if not reattach_job:
            step_attempt += 1
            step_state["attempts"] = step_attempt

        ctrl_delay = 5.0 if self.poll_interval_s > 0 else 0.0
        _retry_control(
            lambda: self.wait_for_prefetches(session, step.inputs),
            label=f"wait_for_prefetches({step.id})",
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )

        io_quiet_verified = False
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

        job_name = reattach_job or f"{step.id}-a{step_attempt}"
        stop_file = job_stop_file_path(job_name)
        inputs_map = {inp.alias: f"{VM_MLR_ROOT}/inputs/{inp.alias}" for inp in self.plan.inputs}
        step_grace_s = step.effective_stop_grace_s(self.grace_s)

        step_state["status"] = "running"
        step_state["gpu"] = gpu
        step_state["run_id"] = run_id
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
                **step.env,
                **local_env_resolved,
            }
            num_lock = self._effective_numerics_lock()
            if num_lock is not None:
                env_vars["MLR_NUMERICS_LOCK"] = json.dumps(num_lock, ensure_ascii=False)
            elif self.plan.numerics is not None:
                env_vars["MLR_NUMERICS_LOCK"] = "{}"

            self._idempotent_job_launch(
                session=session,
                job_name=job_name,
                cmd=cmd,
                env_vars=env_vars,
            )

        step_start_mono = self.clock_fn()
        step_timeout_s = max(1.0, float(step.timeout_min) * 60.0)
        transient_since: float | None = None
        transient_streak = 0
        exit_code: int | None = None

        abort_sentinel = self.state.state_path.parent / "ABORT"
        skip_sentinel = self.state.state_path.parent / "SKIP_STEP"
        try:
            while True:
                iter_start = self.clock_fn()

                # P1-7: Cooperative soft-stop when runs/<key>/ABORT sentinel is present
                if abort_sentinel.exists():
                    try:
                        self.operator.job_kill(
                            session=session, job=job_name, grace=f"{step_grace_s}s", base_dir=VM_JOBS_DIR
                        )
                    except RunnerError:
                        pass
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
                    except RunnerError:
                        pass
                    try:
                        skip_sentinel.unlink(missing_ok=True)
                    except OSError:
                        pass
                    try:
                        self.bridge.push(
                            session,
                            src_vm=f"{VM_MLR_ROOT}/out/{run_id}",
                            dest_drive_rel=f"outputs/{run_id}",
                        )
                    except RunnerError:
                        pass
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
                    try:
                        self.operator.job_kill(
                            session=session, job=job_name, grace=f"{step_grace_s}s", base_dir=VM_JOBS_DIR
                        )
                    except RunnerError:
                        pass
                    step_state["status"] = "failed"
                    step_state["last_error"] = f"step timed out after {step.timeout_min} min"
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
                        )
                        if budget_outcome is not None:
                            return budget_outcome
                        self.sleep_fn(min(60.0, 2.0 ** min(transient_streak, 6)))
                        continue
                    # B9 & P0-2: Retry transient/network blips; never kill a healthy live VM after 15 min
                    if exc.retryable or exc.error_class == ErrorClass.TRANSIENT:
                        now_m = self.clock_fn()
                        if transient_since is None:
                            transient_since = now_m
                        transient_streak += 1
                        if (now_m - transient_since) < self.max_transient_s:
                            backoff = min(60.0, 2.0 ** min(transient_streak, 6))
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
                        )
                        if budget_outcome is not None:
                            return budget_outcome
                        self.sleep_fn(120.0 if self.poll_interval_s > 0 else 0.0)
                        continue
                    raise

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
                        step_state["status"] = "failed"
                        step_state["last_error"] = "job exited without exit_code (SIGKILL/OOM lost=true)"
                        self.state.save()
                        return StepOutcome(
                            step_id=step.id,
                            status="failed",
                            exit_code=-1,
                            io_quiet_verified=io_quiet_verified,
                            error=step_state["last_error"],
                        )
                    exit_code = int(raw_rc)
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
                    return StepOutcome(
                        step_id=step.id,
                        status="failed",
                        exit_code=1,
                        io_quiet_verified=io_quiet_verified,
                        error=f"Job '{job_name}' went missing on VM",
                    )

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
                    if self.status_callback:
                        self.status_callback(
                            f"[mlr] WARNING: control_stall — single poll iteration took {iter_dt:.1f}s (>300s)"
                        )

                if self.status_callback:
                    self.status_callback(
                        f"[mlr] state=RUNNING step={step.id} gpu={gpu} cu={self.state.data['cu']['consumed_total']:.2f}/{self.plan.cu_budget}"
                    )
                self.sleep_fn(self.poll_interval_s)
        finally:
            if step.io == "quiet":
                try:
                    self._exit_quiet_mode(session, run_id)
                except RunnerError:
                    pass

        try:
            self.bridge.push(
                session,
                src_vm=f"{VM_MLR_ROOT}/out/{run_id}",
                dest_drive_rel=f"outputs/{run_id}",
            )
        except RunnerError:
            pass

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
            }

        final_status = "done" if exit_code == 0 else ("stopped" if exit_code == 75 else "failed")
        step_state["status"] = final_status
        step_state["marker"] = f"outputs/{run_id}/steps/{step.id}.json"
        # S4: persist actual marker io_quiet_verified so manifest reads from marker rather than inferring
        step_state["io_quiet_verified"] = bool(marker.get("io_quiet_verified", io_quiet_verified))
        step_state["last_error"] = None if exit_code == 0 else f"exit_code={exit_code}"
        self.state.data["current"]["active_job"] = None
        self.state.data["current"]["active_step"] = None
        self.state.save()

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
        )
