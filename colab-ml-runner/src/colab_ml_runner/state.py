"""Strict finite state machine, atomic run_state.json persistence, and lock heartbeats."""

from __future__ import annotations

import json
import os
import socket
import threading
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from colab_ml_runner.errors import ErrorClass, ExitCode, InvalidTransitionError, RunnerError


class RunState(str, Enum):
    INIT = "INIT"
    PREFLIGHT = "PREFLIGHT"
    STAGE0 = "STAGE0"
    ACQUIRING = "ACQUIRING"
    AWAITING_DECISION = "AWAITING_DECISION"
    PROVISIONING = "PROVISIONING"
    RUNNING = "RUNNING"
    PREEMPTED = "PREEMPTED"
    COLLECTING = "COLLECTING"
    TEARDOWN = "TEARDOWN"
    DONE = "DONE"
    FAILED = "FAILED"
    ABORTED = "ABORTED"


TERMINAL_STATES = frozenset({RunState.DONE, RunState.FAILED, RunState.ABORTED})
GPU_HOLDING_STATES = frozenset(
    {RunState.PROVISIONING, RunState.RUNNING, RunState.PREEMPTED, RunState.COLLECTING}
)

ALLOWED_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.INIT: frozenset({RunState.PREFLIGHT, RunState.FAILED}),
    RunState.PREFLIGHT: frozenset({RunState.STAGE0, RunState.ACQUIRING, RunState.FAILED, RunState.ABORTED}),
    RunState.STAGE0: frozenset({RunState.ACQUIRING, RunState.FAILED, RunState.ABORTED}),
    RunState.ACQUIRING: frozenset(
        {RunState.PROVISIONING, RunState.AWAITING_DECISION, RunState.TEARDOWN, RunState.FAILED, RunState.ABORTED}
    ),
    RunState.AWAITING_DECISION: frozenset({RunState.ACQUIRING, RunState.FAILED, RunState.ABORTED}),
    RunState.PROVISIONING: frozenset({RunState.RUNNING, RunState.ACQUIRING, RunState.TEARDOWN}),
    RunState.RUNNING: frozenset({RunState.COLLECTING, RunState.PREEMPTED, RunState.ACQUIRING, RunState.TEARDOWN}),
    RunState.PREEMPTED: frozenset({RunState.ACQUIRING, RunState.TEARDOWN}),
    RunState.COLLECTING: frozenset({RunState.TEARDOWN}),
    RunState.TEARDOWN: frozenset({RunState.DONE, RunState.FAILED, RunState.ABORTED}),
    RunState.DONE: frozenset(),
    RunState.FAILED: frozenset(),
    RunState.ABORTED: frozenset(),
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return datetime.fromisoformat(ts)


class StateStore:
    """Manages a single run's `run_state.json` with strict transitions and atomic writes."""

    def __init__(self, state_path: Path, data: dict[str, Any]) -> None:
        self.state_path = state_path
        self.data = data
        self._io_lock = threading.RLock()

    @classmethod
    def create_initial(
        cls,
        *,
        state_path: Path,
        run_key: str,
        task: str,
        commit_sha: str,
        commit_short: str,
        branch: str,
        dirty: bool,
        patch_sha256: str | None,
        plan_sha256: str,
        gpu_priority: list[str],
        cu_budget: float,
        max_gpu_hours: float,
        step_ids: list[str],
    ) -> "StateStore":
        now = utc_now_iso()
        data: dict[str, Any] = {
            "schema_version": 1,
            "run_key": run_key,
            "task": task,
            "commit": {
                "sha": commit_sha,
                "short": commit_short,
                "branch": branch,
                "dirty": dirty,
                "patch_sha256": patch_sha256,
            },
            "plan_sha256": plan_sha256,
            "state": RunState.INIT.value,
            "state_history": [{"state": RunState.INIT.value, "ts": now, "note": "initialized"}],
            "config": {
                "gpu_priority": list(gpu_priority),
                "cu_budget": cu_budget,
                "max_gpu_hours": max_gpu_hours,
            },
            "stage0": {
                "status": "pending",
                "session": None,
                "code_snapshot": None,
                "inputs": {},
            },
            "attempts": [],
            "current": None,
            "steps": {
                sid: {
                    "status": "pending",
                    "attempts": 0,
                    "last_error": None,
                    "gpu": None,
                    "marker": None,
                    "run_id": None,
                }
                for sid in step_ids
            },
            "cu": {
                "budget": cu_budget,
                "consumed_prior_attempts": 0.0,
                "consumed_total": 0.0,
                "tripped": False,
                "contaminated": False,
            },
            "teardown": {
                "required": False,
                "done": False,
                "verified_at": None,
                "collected": False,
            },
            "lock": {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "heartbeat_at": now,
            },
            "gpu_history": [],
            "numerics_lock": None,
            "gpu_overrides": [],
            "excluded_gpus": [],
            "awaiting_decision": None,
        }
        store = cls(state_path, data)
        store.save()
        return store

    @classmethod
    def load(cls, state_path: Path) -> "StateStore":
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        return cls(state_path, raw)

    @property
    def state(self) -> RunState:
        return RunState(self.data["state"])

    @property
    def run_key(self) -> str:
        return str(self.data["run_key"])

    def transition(self, target: RunState, *, note: str = "") -> None:
        current = self.state
        if target not in ALLOWED_TRANSITIONS[current]:
            raise InvalidTransitionError(current.value, target.value)
        now = utc_now_iso()
        self.data["state"] = target.value
        self.data["state_history"].append({"state": target.value, "ts": now, "note": note})
        if target in GPU_HOLDING_STATES:
            self.data["teardown"]["required"] = True
        self.touch_heartbeat(save=False)
        self.save()

    def touch_heartbeat(self, *, save: bool = True) -> None:
        with self._io_lock:
            self.data["lock"] = {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "heartbeat_at": utc_now_iso(),
            }
            if save:
                self.save()

    def release_lock(self, *, save: bool = True) -> None:
        with self._io_lock:
            self.data["lock"] = {
                "pid": None,
                "host": None,
                "heartbeat_at": None,
            }
            if save:
                self.save()

    def is_lock_expired(self, *, max_age_s: float = 600.0, now: datetime | None = None) -> bool:
        lock = self.data.get("lock") or {}
        hb = lock.get("heartbeat_at")
        if not hb:
            return True
        ref = now or datetime.now(timezone.utc)
        age_s = (ref - parse_iso_utc(hb)).total_seconds()
        return age_s > max_age_s

    def check_active_lock_conflict(self, *, max_age_s: float = 600.0, force: bool = False) -> None:
        """Refuse resume if another live process holds a fresh lock (unless --force, B10)."""
        if force:
            return
        if self.is_lock_expired(max_age_s=max_age_s):
            return
        lock = self.data.get("lock") or {}
        lock_pid = lock.get("pid")
        lock_host = lock.get("host")
        if lock_pid is None or lock_pid == os.getpid():
            return
        if lock_host and lock_host != socket.gethostname():
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Run '{self.run_key}' has a fresh lock held by pid={lock_pid} on host '{lock_host}'. Pass --force to override.",
                exit_code=ExitCode.GUARDRAIL,
            )
        if _is_pid_alive(int(lock_pid)):
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Run '{self.run_key}' is currently locked by live process pid={lock_pid}. Pass --force to override.",
                exit_code=ExitCode.GUARDRAIL,
            )

    def start_heartbeat_thread(self, *, interval_s: float = 60.0) -> "HeartbeatHandle":
        """Start a daemon thread that refreshes lock.heartbeat_at every `interval_s` seconds (B10)."""
        stop_event = threading.Event()

        def _loop() -> None:
            while not stop_event.wait(interval_s):
                try:
                    self.touch_heartbeat(save=True)
                except Exception:
                    pass

        thread = threading.Thread(target=_loop, name=f"mlr-hb-{self.run_key}", daemon=True)
        thread.start()
        return HeartbeatHandle(stop_event=stop_event, thread=thread)

    def record_gpu(self, gpu: str) -> None:
        history = self.data.setdefault("gpu_history", [])
        if not history or history[-1] != gpu:
            history.append(gpu)

    def record_gpu_override(self, gpus: list[str], *, reason: str = "cli --gpu-override") -> None:
        overrides = self.data.setdefault("gpu_overrides", [])
        overrides.append({"gpus": list(gpus), "ts": utc_now_iso(), "reason": reason})

    def record_excluded_gpu(self, gpu: str, *, reason: str = "exit 78 incompatible") -> None:
        excluded = self.data.setdefault("excluded_gpus", [])
        name = gpu.strip().upper()
        if name not in excluded:
            excluded.append(name)
        self.data.setdefault("state_history", []).append(
            {"state": self.state.value, "ts": utc_now_iso(), "note": f"excluded GPU {name}: {reason}"}
        )

    def save(self) -> None:
        """Atomically write run_state.json via temp file + os.replace."""
        with self._io_lock:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_path.with_suffix(".json.tmp")
            content = json.dumps(self.data, indent=2, ensure_ascii=False) + "\n"
            tmp_path.write_text(content, encoding="utf-8")
            os.replace(tmp_path, self.state_path)


class HeartbeatHandle:
    def __init__(self, *, stop_event: threading.Event, thread: threading.Thread) -> None:
        self._stop_event = stop_event
        self._thread = thread

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=2.0)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return int(exit_code.value) == STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
