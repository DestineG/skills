"""Strict finite state machine, atomic run_state.json persistence, and lock heartbeats."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping

from colab_ml_runner.errors import ErrorClass, ExitCode, InvalidTransitionError, RunnerError


class RunState(str, Enum):
    INIT = "INIT"
    PREFLIGHT = "PREFLIGHT"
    STAGE0 = "STAGE0"
    ACQUIRING = "ACQUIRING"
    AWAITING_DECISION = "AWAITING_DECISION"
    PROVISIONING = "PROVISIONING"
    RUNNING = "RUNNING"
    HOLDING = "HOLDING"
    PREEMPTED = "PREEMPTED"
    COLLECTING = "COLLECTING"
    HANDOFF_WAIT = "HANDOFF_WAIT"
    TEARDOWN = "TEARDOWN"
    DONE = "DONE"
    FAILED = "FAILED"
    ABORTED = "ABORTED"


TERMINAL_STATES = frozenset({RunState.DONE, RunState.FAILED, RunState.ABORTED})
GPU_HOLDING_STATES = frozenset(
    {
        RunState.PROVISIONING,
        RunState.RUNNING,
        RunState.HOLDING,
        RunState.PREEMPTED,
        RunState.COLLECTING,
        RunState.HANDOFF_WAIT,
    }
)

ALLOWED_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.INIT: frozenset({RunState.PREFLIGHT, RunState.FAILED}),
    RunState.PREFLIGHT: frozenset({RunState.STAGE0, RunState.ACQUIRING, RunState.FAILED, RunState.ABORTED}),
    RunState.STAGE0: frozenset({RunState.ACQUIRING, RunState.FAILED, RunState.ABORTED}),
    RunState.ACQUIRING: frozenset(
        {RunState.PROVISIONING, RunState.AWAITING_DECISION, RunState.TEARDOWN, RunState.FAILED, RunState.ABORTED}
    ),
    RunState.AWAITING_DECISION: frozenset({RunState.ACQUIRING, RunState.FAILED, RunState.ABORTED}),
    RunState.PROVISIONING: frozenset(
        {RunState.RUNNING, RunState.HOLDING, RunState.ACQUIRING, RunState.PREEMPTED, RunState.TEARDOWN}
    ),
    RunState.RUNNING: frozenset(
        {RunState.COLLECTING, RunState.HOLDING, RunState.PREEMPTED, RunState.ACQUIRING, RunState.TEARDOWN}
    ),
    RunState.HOLDING: frozenset(
        {
            RunState.RUNNING,
            RunState.PROVISIONING,
            RunState.ACQUIRING,
            RunState.COLLECTING,
            RunState.PREEMPTED,
            RunState.TEARDOWN,
        }
    ),
    RunState.PREEMPTED: frozenset({RunState.ACQUIRING, RunState.TEARDOWN}),
    RunState.COLLECTING: frozenset({RunState.HANDOFF_WAIT, RunState.TEARDOWN}),
    RunState.HANDOFF_WAIT: frozenset({RunState.DONE, RunState.TEARDOWN}),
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


def _normalize_local_path_str(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    try:
        return str(Path(cleaned).expanduser().resolve())
    except OSError:
        return str(Path(cleaned).expanduser())


def _is_safe_config_basename(name: Any) -> bool:
    if not isinstance(name, str):
        return False
    s = name.strip()
    if not s or s in (".", ".."):
        return False
    if "/" in s or "\\" in s or ":" in s:
        return False
    return Path(s).name == s


def normalize_colab_config_fields(
    colab_config: str | None,
    *,
    host: str | None = None,
) -> dict[str, str | None]:
    """Build host-scoped local path + portable basename metadata for `run_state.config`."""
    norm = _normalize_local_path_str(colab_config)
    if not norm:
        return {
            "colab_config": None,
            "colab_config_host": None,
            "colab_config_name": None,
        }
    return {
        "colab_config": norm,
        "colab_config_host": host if host is not None else socket.gethostname(),
        "colab_config_name": Path(norm).name or None,
    }


def sanitize_state_for_drive(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return a Drive-safe copy of `run_state.json` stripping host-local `colab_config` paths.

    Preserves only portable `config.colab_config_name` so Windows/Linux absolute paths and
    usernames never leak into Drive or collide across hosts.
    """
    cloned = json.loads(json.dumps(data, ensure_ascii=False))
    cfg = cloned.get("config")
    if isinstance(cfg, dict):
        cfg.pop("colab_config", None)
        cfg.pop("colab_config_host", None)
    return cloned


def resolve_colab_config(
    cli_opt: str | None = None,
    state_data: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    current_host: str | None = None,
    home_dir: Path | None = None,
) -> tuple[str | None, str | None]:
    """Resolve effective `COLAB_CLI_CONFIG` path and optional stderr hint.

    Precedence:
    - New/global commands (`state_data is None`):
      `--colab-config` > `$COLAB_CLI_CONFIG` > `None`
    - Existing-run commands (`state_data is not None`):
      1. Explicit `--colab-config`
      2. Persisted `config.colab_config` when `colab_config_host in (None, current_host)` and file exists
         (intentionally takes priority over ambient `$COLAB_CLI_CONFIG` to prevent cross-track Track A/B mismatch)
      3. Ambient `$COLAB_CLI_CONFIG` (cross-machine fallback)
      4. Portable `~/.config/colab-cli/<colab_config_name>` (strictly basename-validated against path traversal)
      5. `None` (with actionable warning if persisted config was recorded on another host or deleted)
    """
    env_map = os.environ if env is None else env
    host = current_host if current_host is not None else socket.gethostname()
    home = home_dir if home_dir is not None else Path.home()

    cli_norm = _normalize_local_path_str(cli_opt)
    if cli_norm:
        return cli_norm, None

    env_norm = _normalize_local_path_str(env_map.get("COLAB_CLI_CONFIG"))

    if state_data is None:
        return env_norm, None

    cfg = state_data.get("config") if isinstance(state_data, Mapping) else None
    cfg_dict = cfg if isinstance(cfg, Mapping) else {}
    persisted_raw = cfg_dict.get("colab_config")
    persisted_host = cfg_dict.get("colab_config_host")
    persisted_name = cfg_dict.get("colab_config_name")

    if isinstance(persisted_raw, str) and persisted_raw.strip():
        same_host = (persisted_host is None) or (str(persisted_host) == host)
        p_path = Path(persisted_raw).expanduser()
        if same_host and p_path.is_file():
            resolved = _normalize_local_path_str(str(p_path))
            warn: str | None = None
            if env_norm and resolved and os.path.normcase(env_norm) != os.path.normcase(resolved):
                warn = (
                    f"[mlr] INFO: using run's persisted colab_config '{resolved}' instead of ambient "
                    f"COLAB_CLI_CONFIG '{env_norm}' (pass --colab-config to override)."
                )
            return resolved, warn

    if env_norm:
        return env_norm, None

    if _is_safe_config_basename(persisted_name):
        candidate = home / ".config" / "colab-cli" / str(persisted_name).strip()
        if candidate.is_file():
            return _normalize_local_path_str(str(candidate)), None

    if (isinstance(persisted_raw, str) and persisted_raw.strip()) or (
        isinstance(persisted_name, str) and persisted_name.strip()
    ):
        hint_target = str(persisted_name or persisted_raw)
        return None, (
            f"[mlr] WARNING: persisted colab_config '{hint_target}' is not available on host '{host}'; "
            "falling back to default colab-cli config (pass --colab-config <path> to specify explicitly)."
        )

    return None, None


class StateStore:
    """Manages a single run's `run_state.json` with strict transitions and atomic writes."""

    def __init__(
        self,
        state_path: Path,
        data: dict[str, Any],
        *,
        on_transition: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.state_path = state_path
        self.data = data
        self._io_lock = threading.RLock()
        self._on_transition = on_transition

    def set_transition_callback(self, cb: Callable[[str, str, str], None] | None) -> None:
        self._on_transition = cb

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
        colab_config: str | None = None,
        transfer_backend: str | None = None,
        cu_budget_mode: str = "per_vm",
        min_account_balance: float | None = None,
        account_delta_cap: float | None = None,
        account_id: str | None = None,
    ) -> "StateStore":
        now = utc_now_iso()
        config_block: dict[str, Any] = {
            "gpu_priority": list(gpu_priority),
            "cu_budget": cu_budget,
            "max_gpu_hours": max_gpu_hours,
        }
        if colab_config:
            config_block.update(normalize_colab_config_fields(colab_config))
        if transfer_backend:
            config_block["transfer_backend"] = transfer_backend
        eff_acct = (account_id or os.environ.get("COLAB_MLR_ACCOUNT_ID") or "").strip()
        if eff_acct:
            config_block["account_id"] = eff_acct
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
            "config": config_block,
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
                "mode": cu_budget_mode,
                "consumed_prior_attempts": 0.0,
                "consumed_total": 0.0,
                "consumed_own_est": 0.0,
                "account_delta_prior_attempts": 0.0,
                "account_delta_total": 0.0,
                "current_attempt_num": 0,
                "current_attempt_integrated_cu": 0.0,
                "current_attempt_contaminated": False,
                "last_check_ts": None,
                "rate_source": None,
                "effective_rate_per_hr": None,
                "last_balance": None,
                "last_active_assignments": None,
                "last_api_rate_per_hr": None,
                "min_account_balance": min_account_balance,
                "account_delta_cap": account_delta_cap,
                "untracked_vm_burn_warnings": 0,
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
        for delay_s in (0.02, 0.05, 0.15, None):
            try:
                raw = json.loads(state_path.read_text(encoding="utf-8"))
                return cls(state_path, raw)
            except PermissionError:
                if delay_s is None:
                    raise
                time.sleep(delay_s)
        raise AssertionError("unreachable")  # pragma: no cover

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
        if self._on_transition is not None:
            try:
                self._on_transition(current.value, target.value, note)
            except Exception:
                pass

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

    def start_heartbeat_thread(
        self,
        *,
        interval_s: float = 60.0,
        error_callback: Callable[[Exception], None] | None = None,
    ) -> "HeartbeatHandle":
        """Start a daemon thread that refreshes lock.heartbeat_at every `interval_s` seconds (B10)."""
        stop_event = threading.Event()

        def _loop() -> None:
            while not stop_event.wait(interval_s):
                try:
                    self.touch_heartbeat(save=True)
                except Exception as exc:
                    if error_callback is not None:
                        try:
                            error_callback(exc)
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

    def set_colab_config(self, colab_config: str | None, *, save: bool = True) -> None:
        """Persist host-scoped `colab_config` + portable `colab_config_name` under `config`."""
        fields = normalize_colab_config_fields(colab_config)
        if not fields["colab_config"]:
            return
        with self._io_lock:
            cfg = self.data.setdefault("config", {})
            changed = any(cfg.get(k) != v for k, v in fields.items())
            if changed:
                cfg.update(fields)
                if save:
                    self.save()

    def save(self) -> None:
        """Atomically write run_state.json via temp file + os.replace with Windows PermissionError retry."""
        with self._io_lock:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_path.with_suffix(".json.tmp")
            content = json.dumps(self.data, indent=2, ensure_ascii=False) + "\n"
            tmp_path.write_text(content, encoding="utf-8")
            for delay_s in (0.05, 0.15, 0.30, None):
                try:
                    os.replace(tmp_path, self.state_path)
                    return
                except PermissionError:
                    if delay_s is None:
                        raise
                    time.sleep(delay_s)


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
