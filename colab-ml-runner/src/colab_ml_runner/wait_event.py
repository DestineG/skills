"""Read-only run-state listener (`colab-ml-runner wait-event`) and listener heartbeats.

`wait-event` lets an agent that launched `colab-ml-runner run` in the background get woken up within a few
seconds when the run reaches a state that needs attention (e.g. ``HOLDING``, ``AWAITING_DECISION``) or ends.
It NEVER touches the GPU / Colab session: it only reads ``run_state.json`` and writes its own heartbeat file.

Heartbeats live OUTSIDE the run directory (``<state_root>/listeners/<run_key>/wait_event.<pid>.json``) so they
never block the run-dir archive rename on Windows. The main runner can call :func:`listener_alive` to decide
whether somebody is actually watching (e.g. before entering an opt-in ``HOLDING`` state).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.health import KNOWN_ALERT_CODES
from colab_ml_runner.state import TERMINAL_STATES, RunState, _is_pid_alive, utc_now_iso

LISTENERS_DIRNAME = "listeners"
LISTENER_FILE_PREFIX = "wait_event."
LISTENER_HEARTBEAT_MAX_AGE_S = 15.0
# Reserved future states beyond RunState (HOLDING is now a first-class RunState in Step B).
RESERVED_STATES: frozenset[str] = frozenset()
DEFAULT_UNTIL: tuple[str, ...] = ("HOLDING", "HANDOFF_WAIT", "AWAITING_DECISION", "DONE", "FAILED", "ABORTED")
_TERMINAL_VALUES = frozenset(s.value for s in TERMINAL_STATES)


def known_state_names() -> frozenset[str]:
    return frozenset(s.value for s in RunState) | RESERVED_STATES


def parse_until(raw: str | None) -> tuple[str, ...]:
    """Parse a comma-separated state list (case-insensitive) and validate against the FSM (+ reserved)."""
    if raw is None or not str(raw).strip():
        return DEFAULT_UNTIL
    names: list[str] = []
    known = known_state_names()
    for tok in str(raw).split(","):
        name = tok.strip().upper()
        if not name:
            continue
        if name not in known:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Unknown state {tok.strip()!r} in --until; expected any of: {', '.join(sorted(known))}",
                exit_code=ExitCode.USAGE,
            )
        if name not in names:
            names.append(name)
    if not names:
        return DEFAULT_UNTIL
    return tuple(names)


def parse_until_alert(raw: str | None) -> tuple[str, ...]:
    """Parse a comma-separated alert-code list for ``wait-event --until-alert`` (``all``/``any`` expands all)."""
    if raw is None or not str(raw).strip():
        return ()
    codes: list[str] = []
    for tok in str(raw).split(","):
        code = tok.strip().lower()
        if not code:
            continue
        if code in ("all", "any"):
            for k in sorted(KNOWN_ALERT_CODES):
                if k not in codes:
                    codes.append(k)
            continue
        if code not in KNOWN_ALERT_CODES:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Unknown alert code {tok.strip()!r} in --until-alert; "
                f"expected any of: {', '.join(sorted(KNOWN_ALERT_CODES))}, all",
                exit_code=ExitCode.USAGE,
            )
        if code not in codes:
            codes.append(code)
    return tuple(codes)


def listener_dir(state_root: Path, run_key: str) -> Path:
    return Path(state_root) / LISTENERS_DIRNAME / run_key


def _heartbeat_path(state_root: Path, run_key: str, pid: int) -> Path:
    return listener_dir(state_root, run_key) / f"{LISTENER_FILE_PREFIX}{int(pid)}.json"


def write_listener_heartbeat(
    state_root: Path,
    run_key: str,
    *,
    pid: int,
    until: tuple[str, ...],
    started_at: str,
    until_alert: tuple[str, ...] = (),
    wall_fn: Callable[[], float] = time.time,
) -> Path:
    """Atomically (tmp + os.replace) write/refresh this listener's heartbeat file."""
    path = _heartbeat_path(state_root, run_key, pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "kind": "wait_event",
        "pid": int(pid),
        "run_key": run_key,
        "until": list(until),
        "started_at": started_at,
        "updated_at": utc_now_iso(),
        "updated_epoch": float(wall_fn()),
    }
    if until_alert:
        payload["until_alert"] = list(until_alert)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    for i in range(5):
        try:
            os.replace(tmp, path)
            break
        except PermissionError:
            if i == 4:
                raise
            time.sleep(0.05 * (i + 1))
    return path


def remove_listener_heartbeat(state_root: Path, run_key: str, *, pid: int) -> None:
    path = _heartbeat_path(state_root, run_key, pid)
    for p in (path, path.with_name(f".{path.name}.tmp")):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def active_listeners(
    state_root: Path,
    run_key: str,
    *,
    max_age_s: float = LISTENER_HEARTBEAT_MAX_AGE_S,
    wall_fn: Callable[[], float] = time.time,
    pid_alive: Callable[[int], bool] = _is_pid_alive,
) -> list[dict[str, Any]]:
    """Return heartbeat payloads of listeners that refreshed within *max_age_s* and whose PID is alive."""
    d = listener_dir(state_root, run_key)
    if not d.is_dir():
        return []
    now = float(wall_fn())
    alive: list[dict[str, Any]] = []
    for f in sorted(d.glob(f"{LISTENER_FILE_PREFIX}*.json")):
        try:
            payload = json.loads(f.read_text(encoding="utf-8"))
            updated = float(payload.get("updated_epoch"))
            pid = int(payload.get("pid"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
        if now - updated > float(max_age_s) or updated - now > 60.0:
            continue
        try:
            if not pid_alive(pid):
                continue
        except Exception:
            continue
        alive.append(payload)
    return alive


def listener_alive(
    state_root: Path,
    run_key: str,
    *,
    max_age_s: float = LISTENER_HEARTBEAT_MAX_AGE_S,
    wall_fn: Callable[[], float] = time.time,
    pid_alive: Callable[[int], bool] = _is_pid_alive,
) -> bool:
    """True if at least one `wait-event` listener for *run_key* is alive (fresh heartbeat + live PID)."""
    return bool(active_listeners(state_root, run_key, max_age_s=max_age_s, wall_fn=wall_fn, pid_alive=pid_alive))


def _read_state(state_path: Path) -> tuple[str | None, int | None, dict[str, Any] | None]:
    """Return ``(state_value, mtime_ns, data)``; tolerate transient read errors during atomic replace."""
    try:
        st = state_path.stat()
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None, None, None
    val = data.get("state") if isinstance(data, dict) else None
    return (str(val) if val is not None else None), int(st.st_mtime_ns), data


def wait_for_state(
    state_path: Path,
    *,
    run_key: str,
    state_root: Path,
    until: tuple[str, ...] = DEFAULT_UNTIL,
    until_alert: tuple[str, ...] = (),
    after_alert_seq: int = 0,
    timeout_s: float = 0.0,
    poll_s: float = 2.0,
    appear_timeout_s: float = 120.0,
    require_change: bool = False,
    pid: int | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    wall_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Block until the run reaches one of *until*, emits a matching alert in *until_alert*, or ends.

    - ``timeout_s <= 0`` waits without limit; otherwise raises ``WAIT_TIMEOUT`` (exit 10).
    - If ``run_state.json`` does not exist within *appear_timeout_s*, raises ``NOT_FOUND`` (exit 5).
    - ``require_change``: ignore the state observed at start until the state value changes at least once
      (useful when a new ``run`` re-uses a ``run_key`` whose previous terminal run dir is about to be archived).
    - ``until_alert`` + ``after_alert_seq``: wake immediately (exit 0, ``matched_by="alert"``) when
      ``run_state.json -> current.alerts[]`` contains an alert with ``code in until_alert`` and
      ``seq > after_alert_seq``, without altering RunState or touching the GPU.
    """
    my_pid = int(pid if pid is not None else os.getpid())
    until_set = {u.upper() for u in until}
    alert_set = {a.lower() for a in until_alert}
    min_alert_seq = max(0, int(after_alert_seq))
    started_at = utc_now_iso()
    t0 = clock_fn()
    poll = max(0.2, float(poll_s))
    initial_state: str | None = None
    seen_change = False
    last_state: str | None = None
    try:
        while True:
            write_listener_heartbeat(
                state_root,
                run_key,
                pid=my_pid,
                until=tuple(until_set),
                until_alert=tuple(sorted(alert_set)),
                started_at=started_at,
                wall_fn=wall_fn,
            )
            elapsed = clock_fn() - t0
            state_val, _mtime_ns, data = _read_state(state_path)
            if state_val is None:
                if initial_state is None and not state_path.exists() and elapsed >= float(appear_timeout_s):
                    raise RunnerError(
                        ErrorClass.NOT_FOUND,
                        f"run_state.json for '{run_key}' did not appear within {appear_timeout_s:.0f}s ({state_path})",
                        exit_code=ExitCode.NOT_FOUND,
                        details={"run_key": run_key, "state_path": str(state_path)},
                    )
            else:
                last_state = state_val
                if initial_state is None:
                    initial_state = state_val
                if not seen_change and state_val != initial_state:
                    seen_change = True
                eligible = seen_change or not require_change
                is_terminal = state_val in _TERMINAL_VALUES
                cur = (data or {}).get("current") or {}
                if eligible and (state_val in until_set or is_terminal):
                    return {
                        "run_key": run_key,
                        "state": state_val,
                        "matched": state_val in until_set,
                        "matched_by": "state" if state_val in until_set else "terminal",
                        "terminal": is_terminal,
                        "until": sorted(until_set),
                        "waited_s": round(elapsed, 3),
                        "active_step": cur.get("active_step"),
                        "session": cur.get("session"),
                        "alert_seq": int(cur.get("alert_seq") or 0),
                        "observed_at": utc_now_iso(),
                    }
                if eligible and alert_set:
                    alerts = cur.get("alerts") if isinstance(cur, dict) else None
                    if isinstance(alerts, list):
                        matched_alert: dict[str, Any] | None = None
                        for item in alerts:
                            if not isinstance(item, dict):
                                continue
                            seq_val = int(item.get("seq") or 0)
                            code_val = str(item.get("code") or "").lower()
                            if seq_val > min_alert_seq and code_val in alert_set:
                                matched_alert = item
                        if matched_alert is not None:
                            return {
                                "run_key": run_key,
                                "state": state_val,
                                "matched": True,
                                "matched_by": "alert",
                                "terminal": is_terminal,
                                "until": sorted(until_set),
                                "until_alert": sorted(alert_set),
                                "alert_seq": int(matched_alert.get("seq") or 0),
                                "alert": matched_alert,
                                "waited_s": round(elapsed, 3),
                                "active_step": cur.get("active_step"),
                                "session": cur.get("session"),
                                "observed_at": utc_now_iso(),
                            }
            if float(timeout_s) > 0 and elapsed >= float(timeout_s):
                raise RunnerError(
                    ErrorClass.WAIT_TIMEOUT,
                    f"wait-event timed out after {timeout_s:.0f}s (last state={last_state})",
                    exit_code=ExitCode.WAIT_TIMEOUT,
                    details={"run_key": run_key, "last_state": last_state, "until": sorted(until_set)},
                )
            sleep_fn(poll)
    finally:
        remove_listener_heartbeat(state_root, run_key, pid=my_pid)
