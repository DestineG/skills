"""Controlled Live-VM Session Handoff / Run Chaining (Route A MVP).

Decouples experiment reproducibility ledgers (immutable plan_sha256, code.tar, manifest.json,
cu_ledger.jsonl) from Colab compute leases (warm VM, 40 GB pulled inputs, memmap scratch caches,
and venv) via a strict 3-phase atomic ownership transfer:

    O_EXCL HANDOFF_CLAIM.json -> HANDOFF_ACK.json -> HANDOFF_ARMED.json

Safety invariants:
- Default `on_done = "teardown"` preserves existing 0-wait immediate 5-layer teardown unless
  explicitly opted into `"handoff"` or a live claimant pre-queued a valid `HANDOFF_CLAIM.json`.
- `RunState.HANDOFF_WAIT` is entered ONLY after `COLLECTING` verifies `manifest.json` on Drive
  and NEVER transitions back to `RUNNING` / `PROVISIONING` / `ACQUIRING`.
- Run 2 does NOT arm its Layer 1/2 stop hooks until it verifies `HANDOFF_ACK.json` (so Run 2
  Ctrl+C / crash before ACK never kills Run 1's live VM).
- Run 1 does NOT disarm its Layer 1/2 stop hooks until it verifies `HANDOFF_ARMED.json` (within
  `HANDOFF_ARMED_TIMEOUT_S = 15s`, otherwise Run 1 rejects and runs full 5-layer teardown).
- `vm_born_at` is inherited end-to-end across chains so Colab's 23.3h proactive rotation clock
  never resets while each chained run's `cu_budget` and `max_gpu_hours` start cleanly at 0.
- Zero cross-run contamination: `/content/mlr/ckpt/*` and `/content/mlr/jobs/*` are wiped clean,
  GPU processes are verified clean via `nvidia-smi`, `/content/mlr/code` is atomically rebuilt
  from Run 2's SHA256-verified `code.tar`, and `/content/mlr/inputs/<alias>` is reused ONLY on
  exact `(drive_path, revision_sha, bytes)` + on-disk size verification.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.hardware import filter_compatible_gpus
from colab_ml_runner.hot_patch import write_request_atomic
from colab_ml_runner.state import (
    TERMINAL_STATES,
    RunState,
    StateStore,
    _is_pid_alive,
    parse_iso_utc,
    resolve_colab_config,
    utc_now_iso,
)
from colab_ml_runner.wait_event import LISTENER_HEARTBEAT_MAX_AGE_S, active_listeners

HANDOFF_POLICIES: tuple[str, ...] = ("teardown", "handoff")
DEFAULT_ON_DONE = "teardown"
DEFAULT_HANDOFF_TIMEOUT_MIN = 10.0
MAX_HANDOFF_TIMEOUT_MIN = 15.0
HARD_SESSION_ROTATION_CEILING_H: float = 23.3
MIN_HANDOFF_SESSION_HEADROOM_H = 2.0
HANDOFF_POLL_INTERVAL_S = 2.0
HANDOFF_ARMED_TIMEOUT_S = 15.0
HANDOFF_CLAIM_HEARTBEAT_MAX_AGE_S = 180.0

HANDOFF_CLAIM_FILENAME = "HANDOFF_CLAIM.json"
HANDOFF_ACK_FILENAME = "HANDOFF_ACK.json"
HANDOFF_ARMED_FILENAME = "HANDOFF_ARMED.json"
HANDOFF_REJECTED_FILENAME = "HANDOFF_REJECTED.json"

VM_INPUTS_DIR = "/content/mlr/inputs"
VM_INPUT_META_PATH = f"{VM_INPUTS_DIR}/.mlr_input_meta.json"

CLAIMABLE_DONOR_STATES: frozenset[str] = frozenset(
    {
        RunState.PROVISIONING.value,
        RunState.RUNNING.value,
        RunState.COLLECTING.value,
        RunState.HANDOFF_WAIT.value,
    }
)

_DURATION_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(s|sec|m|min|h|hr)?\s*$", re.IGNORECASE)


def parse_handoff_window_min(raw: str | float | int) -> float:
    """Parse `--handoff-window` (e.g. '10m', '300s', '10') into validated minutes in (0, 15]."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        mins = float(raw)
    else:
        s = str(raw or "").strip()
        m = _DURATION_RE.match(s)
        if not m:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --handoff-window {raw!r}; expected minutes or duration like '10m', '300s', or '10'.",
                exit_code=ExitCode.USAGE,
            )
        val = float(m.group(1))
        unit = (m.group(2) or "m").lower()
        if unit in ("s", "sec"):
            mins = val / 60.0
        elif unit in ("h", "hr"):
            mins = val * 60.0
        else:
            mins = val
    if mins <= 0 or mins > MAX_HANDOFF_TIMEOUT_MIN:
        raise RunnerError(
            ErrorClass.USAGE,
            f"Invalid --handoff-window {raw!r} ({mins:g} min); must be in (0, {MAX_HANDOFF_TIMEOUT_MIN:g}] min.",
            exit_code=ExitCode.USAGE,
        )
    return round(mins, 4)


def is_safe_run_key(run_key: Any) -> bool:
    if not isinstance(run_key, str):
        return False
    s = run_key.strip()
    if not s or s in (".", ".."):
        return False
    if "/" in s or "\\" in s or ":" in s or ".." in s:
        return False
    return Path(s).name == s


def normalize_config_identity(colab_config: str | None) -> str | None:
    """Normalize a colab_config path for cross-process equality checks (case-insensitive on Windows)."""
    if colab_config is None:
        return None
    s = str(colab_config).strip()
    if not s:
        return None
    try:
        resolved = str(Path(s).expanduser().resolve())
    except OSError:
        resolved = str(Path(s).expanduser())
    return os.path.normcase(resolved)


def same_colab_config(cfg_a: str | None, cfg_b: str | None) -> bool:
    return normalize_config_identity(cfg_a) == normalize_config_identity(cfg_b)


def compute_file_sha256(path: Path | None) -> str | None:
    if path is None or not path.is_file():
        return None
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def handoff_listener_alive(
    state_root: Path,
    run_key: str,
    *,
    max_age_s: float = LISTENER_HEARTBEAT_MAX_AGE_S,
    wall_fn: Callable[[], float] = time.time,
    pid_alive: Callable[[int], bool] = _is_pid_alive,
) -> bool:
    """True iff at least one live `wait-event` listener is watching *run_key* for `HANDOFF_WAIT`."""
    listeners = active_listeners(
        state_root, run_key, max_age_s=max_age_s, wall_fn=wall_fn, pid_alive=pid_alive
    )
    for item in listeners:
        until = item.get("until")
        if isinstance(until, list) and any(str(s).upper() == RunState.HANDOFF_WAIT.value for s in until):
            return True
    return False


def is_session_owned_by_other_live_run(
    state_root: Path,
    *,
    session: str | None,
    exclude_run_key: str,
    max_age_s: float = 600.0,
    now_dt: datetime | None = None,
    pid_alive: Callable[[int], bool] = _is_pid_alive,
    current_host: str | None = None,
) -> str | None:
    """Return another live non-terminal run_key holding *session*, or None.

    Used as a safety interlock in `resume`, `teardown`, and `abort` so a handed-off donor run
    can never stop a live VM already owned by a successor run.
    """
    if not session:
        return None
    runs_dir = Path(state_root) / "runs"
    if not runs_dir.is_dir():
        return None
    ref_now = now_dt or datetime.now(timezone.utc)
    host = current_host if current_host is not None else socket.gethostname()
    for state_file in sorted(runs_dir.glob("*/run_state.json")):
        try:
            store = StateStore.load(state_file)
        except Exception:
            continue
        if store.run_key == exclude_run_key:
            continue
        if store.state in TERMINAL_STATES:
            continue
        # Only count a run that has actually armed/taken ownership (not merely pre-claiming)
        if store.state == RunState.ACQUIRING:
            ho = store.data.get("handoff") if isinstance(store.data.get("handoff"), dict) else {}
            if ho.get("role") == "claimant" and ho.get("phase") != "armed":
                continue
        cur = store.data.get("current") or {}
        if str(cur.get("session") or "") != str(session):
            continue
        if store.is_lock_expired(max_age_s=max_age_s, now=ref_now):
            continue
        lock = store.data.get("lock") or {}
        lock_pid = lock.get("pid")
        lock_host = lock.get("host")
        if lock_pid is None:
            continue
        if (not lock_host or str(lock_host) == host) and not pid_alive(int(lock_pid)):
            continue
        return store.run_key
    return None


# ---------------------------------------------------------------- atomic O_EXCL claim & file I/O


def read_json_file_retry(
    path: Path,
    *,
    retries: int = 3,
    delay_s: float = 0.05,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    """Read a JSON object file with Windows PermissionError/half-write retry.

    Returns ``(exists, payload_or_none, error_or_none)``.
    """
    if not path.exists():
        return False, None, None
    last_err: str | None = None
    for attempt in range(max(1, retries)):
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                return True, None, "JSON root must be an object"
            return True, data, None
        except FileNotFoundError:
            return False, None, None
        except (PermissionError, OSError, ValueError, json.JSONDecodeError) as exc:
            last_err = str(exc)
            if attempt < retries - 1 and delay_s > 0:
                time.sleep(delay_s * (attempt + 1))
    return True, None, last_err or "unreadable JSON file"


def _is_claim_stale(
    claim_path: Path,
    *,
    state_root: Path | None,
    current_host: str,
    pid_alive: Callable[[int], bool],
    wall_fn: Callable[[], float],
) -> tuple[bool, str]:
    """Check whether an existing HANDOFF_CLAIM.json belongs to a dead/terminal/corrupt claimant."""
    exists, data, err = read_json_file_retry(claim_path, retries=3, delay_s=0.05)
    if not exists:
        return True, "claim disappeared"
    if data is None:
        try:
            age_s = max(0.0, float(wall_fn()) - claim_path.stat().st_mtime)
        except OSError:
            return True, "claim vanished"
        if age_s >= 2.0:
            return True, f"corrupt claim older than 2s ({err})"
        return False, f"claim is currently being written ({err})"

    pid_raw = data.get("run2_pid")
    host_raw = str(data.get("run2_host") or "")
    run2_key = str(data.get("run2_key") or "")
    try:
        pid = int(pid_raw)
    except (TypeError, ValueError):
        return True, "claim missing valid run2_pid"

    if (not host_raw or host_raw == current_host) and not pid_alive(pid):
        return True, f"claimant pid={pid} is no longer alive"

    if state_root is not None and is_safe_run_key(run2_key):
        r2_path = Path(state_root) / "runs" / run2_key / "run_state.json"
        if r2_path.is_file():
            try:
                r2_store = StateStore.load(r2_path)
                if r2_store.state in TERMINAL_STATES:
                    return True, f"claimant '{run2_key}' is terminal ({r2_store.state.value})"
                if r2_store.is_lock_expired(max_age_s=HANDOFF_CLAIM_HEARTBEAT_MAX_AGE_S):
                    return True, f"claimant '{run2_key}' heartbeat expired"
            except Exception:
                pass
    return False, f"active claim held by '{run2_key}' (pid={pid})"


def _create_and_write_exclusive(claim_path: Path, encoded: bytes) -> Path:
    """Create *claim_path* with OS `O_CREAT | O_EXCL` and write *encoded* bytes completely."""
    fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        view = memoryview(encoded)
        written = 0
        while written < len(encoded):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write creating HANDOFF_CLAIM.json")
            written += n
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            claim_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.close(fd)
    return claim_path


def create_claim_exclusive(
    claim_path: Path,
    payload: Mapping[str, Any],
    *,
    state_root: Path | None = None,
    pid_alive: Callable[[int], bool] = _is_pid_alive,
    current_host: str | None = None,
    wall_fn: Callable[[], float] = time.time,
) -> Path:
    """Atomically create `HANDOFF_CLAIM.json` via OS `O_CREAT | O_EXCL` so at most one claimant wins.

    Stale-claim reaping AND replacement creation are serialized inside an exclusive `.reap.lock`
    file: the lock holder only renames a verified-stale existing file (never when `claim_path`
    already disappeared) and immediately creates + writes its own fresh `O_EXCL` claim BEFORE
    releasing `.reap.lock`, eliminating all TOCTOU double-reap windows.
    """
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    host = current_host if current_host is not None else socket.gethostname()
    encoded = (json.dumps(dict(payload), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    reap_lock = claim_path.with_name(f".{claim_path.stem}.reap.lock")
    last_reason = "active claim already exists"

    for _attempt in range(6):
        try:
            return _create_and_write_exclusive(claim_path, encoded)
        except FileExistsError:
            stale, stale_reason = _is_claim_stale(
                claim_path,
                state_root=state_root,
                current_host=host,
                pid_alive=pid_alive,
                wall_fn=wall_fn,
            )
            last_reason = stale_reason
            if not stale:
                raise RunnerError(
                    ErrorClass.GUARDRAIL,
                    f"Cannot claim VM handoff ({claim_path.parent.name}): {stale_reason}.",
                    exit_code=ExitCode.GUARDRAIL,
                    retryable=False,
                    details={"claim_path": str(claim_path), "reason": stale_reason},
                )

            # Serialize stale-claim reaping + replacement creation via O_EXCL .reap.lock
            lock_fd: int | None = None
            try:
                lock_fd = os.open(str(reap_lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    if (float(wall_fn()) - reap_lock.stat().st_mtime) > 30.0:
                        reap_lock.unlink(missing_ok=True)
                except OSError:
                    pass
                time.sleep(0.05)
                continue

            try:
                still_stale, recheck_reason = _is_claim_stale(
                    claim_path,
                    state_root=state_root,
                    current_host=host,
                    pid_alive=pid_alive,
                    wall_fn=wall_fn,
                )
                last_reason = recheck_reason
                if not still_stale:
                    raise RunnerError(
                        ErrorClass.GUARDRAIL,
                        f"Cannot claim VM handoff ({claim_path.parent.name}): {recheck_reason}.",
                        exit_code=ExitCode.GUARDRAIL,
                        retryable=False,
                        details={"claim_path": str(claim_path), "reason": recheck_reason},
                    )
                # Only remove claim_path if it genuinely existed as a stale file (never rename after "disappeared"!)
                if recheck_reason not in ("claim disappeared", "claim vanished"):
                    reaped = claim_path.with_name(f".{claim_path.stem}.stale.{os.getpid()}.{time.time_ns()}.json")
                    try:
                        os.replace(claim_path, reaped)
                        reaped.unlink(missing_ok=True)
                    except (FileNotFoundError, PermissionError, OSError):
                        pass
                # Immediately create + write our fresh O_EXCL claim WHILE STILL HOLDING .reap.lock
                try:
                    return _create_and_write_exclusive(claim_path, encoded)
                except FileExistsError:
                    # Another winner created a live claim right before our O_EXCL -> re-check on next pass
                    continue
            finally:
                if lock_fd is not None:
                    try:
                        os.close(lock_fd)
                    except OSError:
                        pass
                try:
                    reap_lock.unlink(missing_ok=True)
                except OSError:
                    pass

    raise RunnerError(
        ErrorClass.GUARDRAIL,
        f"Failed to acquire exclusive handoff claim at '{claim_path}': {last_reason}.",
        exit_code=ExitCode.GUARDRAIL,
        retryable=False,
        details={"claim_path": str(claim_path), "reason": last_reason},
    )


def release_claim_if_owned(claim_path: Path, claim_id: str) -> bool:
    """Unlink `HANDOFF_CLAIM.json` ONLY if its `claim_id` matches *claim_id*."""
    exists, data, _err = read_json_file_retry(claim_path, retries=2, delay_s=0.02)
    if not exists or not isinstance(data, dict):
        return False
    if str(data.get("claim_id") or "") != str(claim_id):
        return False
    try:
        claim_path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def write_handoff_json(path: Path, payload: Mapping[str, Any]) -> Path:
    """Atomically write ACK / ARMED / REJECTED JSON via temp + os.replace (Windows retry-safe)."""
    return write_request_atomic(path, payload)


# ---------------------------------------------------------------- eligibility & compatibility gates


def evaluate_handoff_eligibility(
    *,
    on_done: str,
    handoff_timeout_min: float,
    has_prequeued_claim: bool,
    listener_ok: bool,
    gpu: str,
    vm_age_h: float,
    session_max_hours: float,
    attempt_elapsed_h: float,
    max_gpu_hours: float,
    cu_budget: float,
    consumed_cu: float,
    own_rate_per_hr: float,
    min_account_balance: float,
    last_balance: float | None,
    account_delta_cap: float | None,
    account_delta: float | None,
    cu_tripped: bool,
    abort_exists: bool,
    session_alive: bool,
    runtime_override: bool = False,
) -> tuple[bool, str]:
    """Return ``(eligible, reason)`` deciding whether Run 1 may enter `HANDOFF_WAIT` after `COLLECTING`."""
    policy = str(on_done or DEFAULT_ON_DONE)
    if policy != "handoff" and not has_prequeued_claim:
        return False, "on_done is 'teardown' (default) and no pre-queued claim exists"
    if policy == "handoff" and (handoff_timeout_min <= 0 or handoff_timeout_min > MAX_HANDOFF_TIMEOUT_MIN):
        return False, f"handoff_timeout_min={handoff_timeout_min} outside (0, {MAX_HANDOFF_TIMEOUT_MIN}]"
    if abort_exists:
        return False, "ABORT sentinel present"
    if cu_tripped:
        return False, "CU budget already tripped"
    if not session_alive:
        return False, "session is not alive"

    # Hard 24h rotation headroom gate (>= 2.0h remaining before min(session_max_hours, 23.3h))
    eff_session_max_h = min(float(session_max_hours), HARD_SESSION_ROTATION_CEILING_H)
    remaining_rot_h = eff_session_max_h - float(vm_age_h)
    if remaining_rot_h < MIN_HANDOFF_SESSION_HEADROOM_H:
        return (
            False,
            f"remaining 24h session rotation headroom ({remaining_rot_h:.2f}h) < {MIN_HANDOFF_SESSION_HEADROOM_H:.1f}h "
            f"(effective ceiling={eff_session_max_h:.2f}h)",
        )

    eff_window_h = (
        (HANDOFF_ARMED_TIMEOUT_S / 3600.0)
        if (policy != "handoff" and has_prequeued_claim)
        else (float(handoff_timeout_min) / 60.0)
    )
    if float(vm_age_h) + eff_window_h >= eff_session_max_h:
        return (
            False,
            f"handoff window exceeds session rotation ceiling ({vm_age_h:.2f}h + {eff_window_h:.2f}h >= {eff_session_max_h:.2f}h)",
        )

    rate = max(0.0, float(own_rate_per_hr))
    window_cu_needed = rate * eff_window_h * 1.5
    if last_balance is not None and min_account_balance > 0 and (float(last_balance) - window_cu_needed) <= float(min_account_balance):
        return (
            False,
            f"account balance ({last_balance:.2f}) too close to min_account_balance ({min_account_balance:.2f}) for handoff",
        )
    if (
        account_delta_cap is not None
        and account_delta is not None
        and (float(account_delta_cap) - float(account_delta)) < window_cu_needed
    ):
        return (
            False,
            f"account_delta_cap headroom ({account_delta_cap - account_delta:.2f}) < 1.5x handoff window cost ({window_cu_needed:.2f})",
        )

    # Interactive idle wait (no pre-queued claim yet) additionally checks listener, own CU & wall headroom
    if not has_prequeued_claim:
        if float(attempt_elapsed_h) + eff_window_h >= float(max_gpu_hours):
            return (
                False,
                f"insufficient run max_gpu_hours headroom ({attempt_elapsed_h:.2f}h + {eff_window_h:.2f}h >= {max_gpu_hours:.2f}h)",
            )
        remaining_cu = float(cu_budget) - float(consumed_cu)
        if remaining_cu < window_cu_needed:
            return (
                False,
                f"remaining CU budget ({remaining_cu:.2f}) < 1.5x handoff window cost ({window_cu_needed:.2f})",
            )
        if not listener_ok and not runtime_override:
            return False, "no live wait-event listener watching for HANDOFF_WAIT and no pre-queued claim (unattended run -> teardown)"

    if has_prequeued_claim:
        mode_label = "prequeued_claim"
    elif runtime_override:
        mode_label = f"runtime_override({handoff_timeout_min:g}m)"
    else:
        mode_label = f"interactive({handoff_timeout_min:g}m)"
    return (
        True,
        f"eligible ({mode_label}, gpu={str(gpu).upper()}, remaining_rotation_h={remaining_rot_h:.2f}h)",
    )


def validate_claim_from_donor(
    claim: Mapping[str, Any],
    *,
    donor_run_key: str,
    donor_session: str,
    donor_gpu: str,
    donor_colab_config: str | None,
    state_root: Path,
    now_dt: datetime | None = None,
    pid_alive: Callable[[int], bool] = _is_pid_alive,
    current_host: str | None = None,
    max_heartbeat_age_s: float = HANDOFF_CLAIM_HEARTBEAT_MAX_AGE_S,
) -> tuple[bool, str]:
    """Run 1 verifies a `HANDOFF_CLAIM.json` before cleaning VM and issuing `HANDOFF_ACK.json`."""
    claim_id = str(claim.get("claim_id") or "").strip()
    run2_key = str(claim.get("run2_key") or "").strip()
    claim_session = str(claim.get("session") or "").strip()
    claim_gpu = str(claim.get("gpu") or "").strip().upper()
    claim_host = str(claim.get("run2_host") or "").strip()
    host = current_host if current_host is not None else socket.gethostname()
    ref_now = now_dt or datetime.now(timezone.utc)

    if not claim_id:
        return False, "claim missing claim_id"
    if not is_safe_run_key(run2_key):
        return False, f"claim has unsafe run2_key {run2_key!r}"
    if run2_key == donor_run_key:
        return False, "run cannot hand off VM to itself"
    if claim_session != donor_session:
        return False, f"claim targets session '{claim_session}', but donor holds '{donor_session}'"
    if claim_gpu and claim_gpu != donor_gpu.strip().upper():
        return False, f"claim targets GPU '{claim_gpu}', but donor holds '{donor_gpu}'"

    try:
        run2_pid = int(claim.get("run2_pid"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False, "claim missing valid integer run2_pid"

    if claim_host and claim_host != host:
        return False, f"claimant host '{claim_host}' differs from donor host '{host}'"
    if not pid_alive(run2_pid):
        return False, f"claimant pid={run2_pid} is not alive"

    r2_state_path = Path(state_root) / "runs" / run2_key / "run_state.json"
    if not r2_state_path.is_file():
        return False, f"claimant run_state.json not found for '{run2_key}'"
    try:
        r2_store = StateStore.load(r2_state_path)
    except Exception as exc:
        return False, f"failed to load claimant run_state.json for '{run2_key}': {exc}"

    if r2_store.run_key != run2_key:
        return False, f"claimant run_key mismatch ({r2_store.run_key!r} != {run2_key!r})"
    if r2_store.state != RunState.ACQUIRING:
        return False, f"claimant '{run2_key}' is in state '{r2_store.state.value}', expected ACQUIRING"
    if r2_store.is_lock_expired(max_age_s=max_heartbeat_age_s, now=ref_now):
        return False, f"claimant '{run2_key}' heartbeat is stale (> {max_heartbeat_age_s:.0f}s)"
    r2_lock_pid = (r2_store.data.get("lock") or {}).get("pid")
    if r2_lock_pid is None or int(r2_lock_pid) != run2_pid:
        return False, f"claimant '{run2_key}' lock pid ({r2_lock_pid}) != claim pid ({run2_pid})"

    r2_cur = r2_store.data.get("current") or {}
    if str(r2_cur.get("session") or "") != donor_session:
        return False, f"claimant '{run2_key}' current.session ({r2_cur.get('session')!r}) != donor session ({donor_session!r})"

    r2_cfg_raw = (r2_store.data.get("config") or {}).get("colab_config")
    r2_cfg_resolved = str(r2_cfg_raw) if r2_cfg_raw else resolve_colab_config(None, r2_store.data, env={})[0]
    claim_cfg = claim.get("colab_config")
    eff_r2_cfg = str(claim_cfg) if claim_cfg is not None else r2_cfg_resolved
    if not same_colab_config(donor_colab_config, eff_r2_cfg):
        return (
            False,
            f"colab_config mismatch between donor ({donor_colab_config!r}) and claimant ({eff_r2_cfg!r})",
        )

    return True, "ok"


def _load_source_plan_fallback(source_run_dir: Path) -> dict[str, Any]:
    """Read optional fallback fields from `runs/<run1>/plan.toml` if absent in `run_state.json`."""
    p = source_run_dir / "plan.toml"
    if not p.is_file():
        return {}
    try:
        import tomllib

        data = tomllib.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def validate_source_for_claimant(
    *,
    source_run_key: str,
    state_root: Path,
    plan: Any,
    claimant_colab_config: str | None,
    claimant_repo_dir: Path | None = None,
    gpu_override: list[str] | None = None,
    now_dt: datetime | None = None,
    pid_alive: Callable[[int], bool] = _is_pid_alive,
    current_host: str | None = None,
) -> dict[str, Any]:
    """Run 2 preflight compatibility & liveness validation of Run 1 before writing `HANDOFF_CLAIM.json` (0 CU)."""
    if not is_safe_run_key(source_run_key):
        raise RunnerError(
            ErrorClass.USAGE,
            f"Invalid --reuse-vm-from run_key {source_run_key!r}.",
            exit_code=ExitCode.USAGE,
        )

    src_dir = Path(state_root) / "runs" / source_run_key
    src_state_path = src_dir / "run_state.json"
    if not src_state_path.is_file():
        raise RunnerError(
            ErrorClass.NOT_FOUND,
            f"Source run '{source_run_key}' not found ({src_state_path}).",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
        )

    src_store = StateStore.load(src_state_path)
    src_state_val = src_store.state.value
    if src_state_val not in CLAIMABLE_DONOR_STATES:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Source run '{source_run_key}' is in state '{src_state_val}' and cannot hand off a VM "
            f"(expected one of {', '.join(sorted(CLAIMABLE_DONOR_STATES))}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"source_run_key": source_run_key, "source_state": src_state_val},
        )

    ref_now = now_dt or datetime.now(timezone.utc)
    host = current_host if current_host is not None else socket.gethostname()
    if src_store.is_lock_expired(max_age_s=600.0, now=ref_now):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Source run '{source_run_key}' lock heartbeat is expired; cannot hand off a stale/dead VM.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
        )
    src_lock = src_store.data.get("lock") or {}
    src_pid = src_lock.get("pid")
    src_host = src_lock.get("host")
    if src_pid is None or ((not src_host or str(src_host) == host) and not pid_alive(int(src_pid))):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Source run '{source_run_key}' owner process (pid={src_pid}) is not alive.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
        )

    cur = src_store.data.get("current") or {}
    src_session = str(cur.get("session") or "").strip()
    src_gpu = str(cur.get("gpu") or "").strip().upper()
    if not src_session or not src_gpu:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Source run '{source_run_key}' does not currently hold an active GPU session.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
        )

    # 1. colab_config match (same config file / account session scope)
    src_cfg = src_store.data.get("config") if isinstance(src_store.data.get("config"), dict) else {}
    src_colab_raw = src_cfg.get("colab_config")
    src_colab_cfg = str(src_colab_raw) if src_colab_raw else resolve_colab_config(None, src_store.data, env={})[0]
    if not same_colab_config(src_colab_cfg, claimant_colab_config):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot reuse VM from '{source_run_key}': --colab-config mismatch "
            f"(source={src_colab_cfg!r}, target={claimant_colab_config!r}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "colab_config_mismatch"},
        )

    # 2. Hardware ([requires], [numerics], GPU pool, high_mem) compatibility
    segments = plan.build_segments()
    first_seg = segments[0] if segments else None
    profile = plan.profile_for_name(first_seg.profile_name if first_seg else None)
    raw_pool = [g.strip().upper() for g in (gpu_override if gpu_override else profile.all_gpus())]
    num_lock = plan.numerics.initial_lock() if plan.numerics else None
    allow_change = plan.numerics.allow_change if plan.numerics else "never"
    if (
        allow_change == "eval_only"
        and first_seg is not None
        and all(st.kind in ("eval", "bench_latency", "bench_throughput") for st in first_seg.steps)
    ):
        num_lock = None
    compat_pool = filter_compatible_gpus(
        raw_pool,
        requires=plan.requires,
        numerics_lock=num_lock,
        excluded_gpus=set(),
        allow_numerics_change=allow_change,
    )
    if src_gpu not in compat_pool:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot reuse VM from '{source_run_key}': source GPU '{src_gpu}' is incompatible with "
            f"target plan's GPU pool/[requires]/[numerics] (compatible={compat_pool}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "hardware_incompatible", "source_gpu": src_gpu, "compatible_gpus": compat_pool},
        )

    src_plan_fb = _load_source_plan_fallback(src_dir)
    src_high_mem = bool(src_cfg.get("high_mem") if "high_mem" in src_cfg else src_plan_fb.get("high_mem", False))
    if bool(plan.high_mem) and not src_high_mem:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot reuse VM from '{source_run_key}': target plan requires high_mem=true, "
            "but source VM was acquired with high_mem=false.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "high_mem_incompatible"},
        )

    # 3. Environment (env_snapshot, requirements_file + sha256, venv_path) compatibility
    src_env_snap = src_cfg.get("env_snapshot") if "env_snapshot" in src_cfg else src_plan_fb.get("env_snapshot")
    src_req_file = (
        src_cfg.get("requirements_file") if "requirements_file" in src_cfg else src_plan_fb.get("requirements_file")
    )
    src_venv_path = src_cfg.get("venv_path") if "venv_path" in src_cfg else src_plan_fb.get("venv_path")
    src_req_sha = src_cfg.get("requirements_sha256")

    if (src_env_snap or None) != (plan.env_snapshot or None):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot reuse VM from '{source_run_key}': env_snapshot mismatch "
            f"(source={src_env_snap!r} != target={plan.env_snapshot!r}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "env_incompatible", "field": "env_snapshot"},
        )
    if (src_venv_path or None) != (plan.venv_path or None):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot reuse VM from '{source_run_key}': venv_path mismatch "
            f"(source={src_venv_path!r} != target={plan.venv_path!r}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "env_incompatible", "field": "venv_path"},
        )
    if (src_req_file or None) != (plan.requirements_file or None):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot reuse VM from '{source_run_key}': requirements_file mismatch "
            f"(source={src_req_file!r} != target={plan.requirements_file!r}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "env_incompatible", "field": "requirements_file"},
        )
    if plan.requirements_file and src_req_sha and claimant_repo_dir is not None:
        target_req_sha = compute_file_sha256(claimant_repo_dir / plan.requirements_file)
        if target_req_sha != src_req_sha:
            target_display = target_req_sha[:12] if target_req_sha else "missing"
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Cannot reuse VM from '{source_run_key}': requirements_file '{plan.requirements_file}' content changed "
                f"(source sha={str(src_req_sha)[:12]} != target sha={target_display}).",
                exit_code=ExitCode.GUARDRAIL,
                retryable=False,
                details={"gate": "env_incompatible", "field": "requirements_sha256"},
            )

    # 4. Inherited vm_born_at & 24h rotation headroom (>= 2.0h)
    src_att_num = int(cur.get("attempt") or 0)
    src_att = next(
        (a for a in (src_store.data.get("attempts") or []) if int(a.get("attempt") or 0) == src_att_num),
        {},
    )
    vm_born_at = str(
        cur.get("vm_born_at") or src_att.get("vm_born_at") or src_att.get("acquired_at") or ""
    ).strip()
    if not vm_born_at:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Source run '{source_run_key}' has no recorded vm_born_at/acquired_at timestamp.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
        )
    src_sess_max_h = float(
        src_cfg.get("session_max_hours")
        if src_cfg.get("session_max_hours") is not None
        else src_plan_fb.get("session_max_hours", HARD_SESSION_ROTATION_CEILING_H)
    )
    eff_sess_max_h = min(src_sess_max_h, float(plan.session_max_hours), HARD_SESSION_ROTATION_CEILING_H)
    vm_age_h = max(0.0, (ref_now - parse_iso_utc(vm_born_at)).total_seconds()) / 3600.0
    remaining_rot_h = eff_sess_max_h - vm_age_h
    if remaining_rot_h < MIN_HANDOFF_SESSION_HEADROOM_H:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Cannot reuse VM from '{source_run_key}': remaining 24h rotation headroom "
            f"({remaining_rot_h:.2f}h) < minimum {MIN_HANDOFF_SESSION_HEADROOM_H:.1f}h (vm_born_at={vm_born_at}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={
                "gate": "session_headroom",
                "vm_born_at": vm_born_at,
                "remaining_rotation_h": round(remaining_rot_h, 3),
            },
        )

    return {
        "source_run_key": source_run_key,
        "source_state": src_state_val,
        "session": src_session,
        "gpu": src_gpu,
        "vm_born_at": vm_born_at,
        "remaining_rotation_h": round(remaining_rot_h, 3),
        "colab_config": src_colab_cfg,
        "env_snapshot": src_env_snap,
        "requirements_file": src_req_file,
        "requirements_sha256": src_req_sha,
        "venv_path": src_venv_path,
        "high_mem": src_high_mem,
    }


# ---------------------------------------------------------------- VM-side hygiene & input-meta scripts


def build_handoff_clean_script(
    *,
    ckpt_dir: str,
    jobs_dir: str,
    out_dir: str,
    smoke_dir: str,
    mlr_root: str,
) -> str:
    """Zero-contamination VM cleanup executed by Run 1 after COLLECTING before handing off VM.

    Wipes `/content/mlr/ckpt/*`, `/content/mlr/jobs/*`, Run 1's `out/<run1_id>`, `smoke/<run1_id>`,
    `manifest_meta.json`, and `code_snapshot/*` while preserving `/content/mlr/inputs/` (with
    `.mlr_input_meta.json`), `$MLR_SCRATCH_DIR`, `/dev/shm`, and the venv.
    """
    return (
        "import os, shutil\n"
        f"ckpt_dir = {ckpt_dir!r}\n"
        f"jobs_dir = {jobs_dir!r}\n"
        f"out_dir = {out_dir!r}\n"
        f"smoke_dir = {smoke_dir!r}\n"
        f"mlr_root = {mlr_root!r}\n"
        "def _wipe_contents(d):\n"
        "    os.makedirs(d, exist_ok=True)\n"
        "    for name in os.listdir(d):\n"
        "        p = os.path.join(d, name)\n"
        "        if os.path.isdir(p) and not os.path.islink(p):\n"
        "            shutil.rmtree(p)\n"
        "        else:\n"
        "            os.remove(p)\n"
        "_wipe_contents(ckpt_dir)\n"
        "_wipe_contents(jobs_dir)\n"
        "if out_dir and os.path.exists(out_dir):\n"
        "    shutil.rmtree(out_dir, ignore_errors=True)\n"
        "if smoke_dir and os.path.exists(smoke_dir):\n"
        "    shutil.rmtree(smoke_dir, ignore_errors=True)\n"
        "code_snap_dir = os.path.join(mlr_root, 'code_snapshot')\n"
        "if os.path.isdir(code_snap_dir):\n"
        "    _wipe_contents(code_snap_dir)\n"
        "meta_p = os.path.join(mlr_root, 'manifest_meta.json')\n"
        "if os.path.exists(meta_p):\n"
        "    try:\n"
        "        os.remove(meta_p)\n"
        "    except OSError:\n"
        "        pass\n"
        "rem_ckpt = os.listdir(ckpt_dir) if os.path.isdir(ckpt_dir) else []\n"
        "rem_jobs = os.listdir(jobs_dir) if os.path.isdir(jobs_dir) else []\n"
        "if rem_ckpt or rem_jobs:\n"
        "    print(f'HANDOFF_CLEAN_ERR ckpt={len(rem_ckpt)} jobs={len(rem_jobs)}')\n"
        "else:\n"
        "    print('HANDOFF_CLEAN_OK')\n"
    )


def build_write_input_meta_script(
    inputs_meta: Mapping[str, Mapping[str, Any]],
    *,
    inputs_dir: str = VM_INPUTS_DIR,
    meta_path: str = VM_INPUT_META_PATH,
) -> str:
    """Atomically merge pulled input metadata `(drive_path, revision_sha, bytes)` into `.mlr_input_meta.json`."""
    entries: dict[str, dict[str, Any]] = {}
    now_iso = utc_now_iso()
    for alias, meta in inputs_meta.items():
        if not meta or not meta.get("drive_path"):
            continue
        entries[str(alias)] = {
            "id": str(meta.get("id") or ""),
            "drive_path": str(meta["drive_path"]),
            "revision_sha": str(meta.get("revision_sha") or ""),
            "bytes": int(meta.get("bytes") or 0),
            "pulled_at": now_iso,
        }
    return (
        "import json, os\n"
        f"inputs_dir = {inputs_dir!r}\n"
        f"meta_path = {meta_path!r}\n"
        f"updates = {json.dumps(entries, ensure_ascii=False)!r}\n"
        "os.makedirs(inputs_dir, exist_ok=True)\n"
        "existing = {}\n"
        "if os.path.isfile(meta_path):\n"
        "    try:\n"
        "        with open(meta_path, 'r', encoding='utf-8') as fh:\n"
        "            loaded = json.load(fh)\n"
        "            if isinstance(loaded, dict):\n"
        "                existing = loaded\n"
        "    except Exception:\n"
        "        existing = {}\n"
        "existing.update(json.loads(updates))\n"
        "tmp = meta_path + '.tmp'\n"
        "with open(tmp, 'w', encoding='utf-8') as fh:\n"
        "    json.dump(existing, fh, indent=2, ensure_ascii=False)\n"
        "    fh.write('\\n')\n"
        "os.replace(tmp, meta_path)\n"
        "print('MLR_INPUT_META_WRITTEN=' + str(len(existing)))\n"
    )


def build_verify_reused_inputs_script(
    expected_inputs: Mapping[str, Mapping[str, Any]],
    *,
    inputs_dir: str = VM_INPUTS_DIR,
    meta_path: str = VM_INPUT_META_PATH,
    prune_unused: bool = False,
) -> str:
    """Verify resident `/content/mlr/inputs/<alias>` entries against `(drive_path, revision_sha, bytes)`.

    - Exact triple match + non-empty path + actual_bytes >= expected_bytes -> `hit` (0s skip!).
    - Any mismatch / missing path / truncated size -> removes stale `/content/mlr/inputs/<alias>`
      and reports `miss` with reason so incremental pull starts completely clean.
    - When `prune_unused=True`, deletes aliases under `inputs_dir` not in `expected_inputs` to free SSD.
    """
    spec_map: dict[str, dict[str, Any]] = {}
    for alias, meta in expected_inputs.items():
        if not meta or not meta.get("drive_path"):
            continue
        spec_map[str(alias)] = {
            "drive_path": str(meta["drive_path"]),
            "revision_sha": str(meta.get("revision_sha") or ""),
            "bytes": int(meta.get("bytes") or 0),
        }
    return (
        "import json, os, pathlib, shutil\n"
        f"inputs_dir = {inputs_dir!r}\n"
        f"meta_path = {meta_path!r}\n"
        f"expected = json.loads({json.dumps(spec_map, ensure_ascii=False)!r})\n"
        f"prune_unused = {bool(prune_unused)!r}\n"
        "meta = {}\n"
        "if os.path.isfile(meta_path):\n"
        "    try:\n"
        "        with open(meta_path, 'r', encoding='utf-8') as fh:\n"
        "            loaded = json.load(fh)\n"
        "            if isinstance(loaded, dict):\n"
        "                meta = loaded\n"
        "    except Exception:\n"
        "        meta = {}\n"
        "def _path_bytes_and_nonempty(p):\n"
        "    if p.is_file():\n"
        "        return p.stat().st_size, True\n"
        "    if p.is_dir():\n"
        "        tot = 0\n"
        "        has_file = False\n"
        "        for f in p.rglob('*'):\n"
        "            if f.is_file():\n"
        "                has_file = True\n"
        "                tot += f.stat().st_size\n"
        "        return tot, has_file\n"
        "    return -1, False\n"
        "def _rm_path(p):\n"
        "    if os.path.isdir(p) and not os.path.islink(p):\n"
        "        shutil.rmtree(p, ignore_errors=True)\n"
        "    elif os.path.exists(p) or os.path.islink(p):\n"
        "        try:\n"
        "            os.remove(p)\n"
        "        except OSError:\n"
        "            pass\n"
        "hits = []\n"
        "misses = {}\n"
        "pruned = []\n"
        "meta_changed = False\n"
        "for alias, exp in expected.items():\n"
        "    rec = meta.get(alias) if isinstance(meta.get(alias), dict) else None\n"
        "    target = pathlib.Path(inputs_dir) / alias\n"
        "    reason = None\n"
        "    if rec is None:\n"
        "        reason = 'meta_missing'\n"
        "    elif str(rec.get('drive_path') or '') != exp['drive_path']:\n"
        "        reason = 'drive_path_changed'\n"
        "    elif str(rec.get('revision_sha') or '') != exp['revision_sha']:\n"
        "        reason = 'revision_changed'\n"
        "    elif int(rec.get('bytes', -1)) != int(exp['bytes']):\n"
        "        reason = 'bytes_changed'\n"
        "    else:\n"
        "        actual_b, nonempty = _path_bytes_and_nonempty(target)\n"
        "        exp_b = int(exp['bytes'])\n"
        "        if not nonempty:\n"
        "            reason = 'target_missing_or_empty'\n"
        "        elif exp_b > 0 and actual_b < exp_b:\n"
        "            reason = f'target_truncated({actual_b}<{exp_b})'\n"
        "    if reason is None:\n"
        "        hits.append(alias)\n"
        "    else:\n"
        "        misses[alias] = reason\n"
        "        _rm_path(str(target))\n"
        "        if alias in meta:\n"
        "            meta.pop(alias, None)\n"
        "            meta_changed = True\n"
        "if prune_unused and os.path.isdir(inputs_dir):\n"
        "    for name in sorted(os.listdir(inputs_dir)):\n"
        "        if name.startswith('.mlr_input_meta'):\n"
        "            continue\n"
        "        if name not in expected:\n"
        "            _rm_path(os.path.join(inputs_dir, name))\n"
        "            meta.pop(name, None)\n"
        "            pruned.append(name)\n"
        "            meta_changed = True\n"
        "if meta_changed and os.path.isdir(inputs_dir):\n"
        "    tmp = meta_path + '.tmp'\n"
        "    with open(tmp, 'w', encoding='utf-8') as fh:\n"
        "        json.dump(meta, fh, indent=2, ensure_ascii=False)\n"
        "        fh.write('\\n')\n"
        "    os.replace(tmp, meta_path)\n"
        "print('MLR_INPUT_META_RESULT=' + json.dumps({'hits': sorted(hits), 'misses': misses, 'pruned': pruned}, ensure_ascii=False))\n"
    )
