"""Priority GPU/CPU acquisition with nvidia-smi verification, rate checks, and status-file reporting."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from colab_operator.colab import (
    ColabResult,
    exec_code,
    list_sessions,
    run_colab,
    stop_session,
)
from colab_operator.config import OperatorConfig, parse_duration
from colab_operator.errors import ErrorClass, ExitCode, OperatorError
from colab_operator.usage import UsageInfo, get_usage

ALLOWED_GPUS: frozenset[str] = frozenset({"T4", "L4", "G4", "H100", "A100"})
ALLOWED_ACCELERATORS: frozenset[str] = ALLOWED_GPUS | {"CPU"}

NEW_SESSION_TIMEOUT_S = 660.0
COLAB_REQUEST_TIMEOUT_ENV = "600"

GPU_NVIDIA_SMI_PATTERNS: dict[str, re.Pattern[str]] = {
    "T4": re.compile(r"\bT4\b", re.IGNORECASE),
    "L4": re.compile(r"\bL4\b", re.IGNORECASE),
    "G4": re.compile(r"(\bG4\b|RTX\s+PRO\s+6000|RTX\s+6000|L40S)", re.IGNORECASE),
    "A100": re.compile(r"\bA100\b", re.IGNORECASE),
    "H100": re.compile(r"\bH100\b", re.IGNORECASE),
}

_GPU_MARKER = "COLAB_OP_GPU_NAME::"
_NVIDIA_SMI_PY = (
    "import subprocess\n"
    "out = subprocess.check_output("
    "['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'], "
    "text=True, stderr=subprocess.STDOUT"
    ").strip()\n"
    "first = out.splitlines()[0].strip() if out else ''\n"
    f"print('{_GPU_MARKER}' + first, flush=True)\n"
)


def parse_priority_list(priority: str | Sequence[str]) -> list[str]:
    """Parse and validate a priority list of accelerators (GPUs in whitelist + CPU)."""
    if isinstance(priority, str):
        raw_items = [p.strip().upper() for p in priority.split(",") if p.strip()]
    else:
        raw_items = [str(p).strip().upper() for p in priority if str(p).strip()]

    if not raw_items:
        raise OperatorError(
            ErrorClass.GUARDRAIL,
            "Priority list cannot be empty. Allowed accelerators: "
            + ", ".join(sorted(ALLOWED_ACCELERATORS)),
            exit_code=ExitCode.GUARDRAIL,
        )

    invalid = [item for item in raw_items if item not in ALLOWED_ACCELERATORS]
    if invalid:
        raise OperatorError(
            ErrorClass.GUARDRAIL,
            f"Unsupported accelerator(s): {', '.join(invalid)}. "
            f"Allowed: {', '.join(sorted(ALLOWED_ACCELERATORS))}",
            exit_code=ExitCode.GUARDRAIL,
        )

    deduped: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if item not in seen:
            deduped.append(item)
            seen.add(item)
    return deduped


def parse_unlock_map(unlock: str | Mapping[str, float | int | str] | None) -> dict[str, float]:
    """Parse delayed unlock thresholds per accelerator, e.g. 'A100=45m,L4=90m' -> {'A100': 2700.0, 'L4': 5400.0}.

    Supports s/m/h/d duration units via `parse_duration`. Validates accelerator names against
    `ALLOWED_ACCELERATORS` (GUARDRAIL / exit 8) and duration syntax (USAGE / exit 2).
    """
    if unlock is None:
        return {}

    result: dict[str, float] = {}
    if isinstance(unlock, Mapping):
        for raw_key, raw_val in unlock.items():
            accel = str(raw_key).strip().upper()
            if accel not in ALLOWED_ACCELERATORS:
                raise OperatorError(
                    ErrorClass.GUARDRAIL,
                    f"Unsupported accelerator in --unlock: {accel}. "
                    f"Allowed: {', '.join(sorted(ALLOWED_ACCELERATORS))}",
                    exit_code=ExitCode.GUARDRAIL,
                )
            result[accel] = parse_duration(raw_val)
        return result

    raw = str(unlock).strip()
    if not raw:
        return {}

    for entry in raw.split(","):
        part = entry.strip()
        if not part:
            continue
        if "=" not in part:
            raise OperatorError(
                ErrorClass.USAGE,
                f"Invalid --unlock entry '{part}'. Expected ACCEL=DURATION (e.g. A100=45m,L4=90m).",
            )
        raw_accel, raw_dur = part.split("=", 1)
        accel = raw_accel.strip().upper()
        dur_str = raw_dur.strip()
        if not accel or not dur_str:
            raise OperatorError(
                ErrorClass.USAGE,
                f"Invalid --unlock entry '{part}'. Expected ACCEL=DURATION (e.g. A100=45m,L4=90m).",
            )
        if accel not in ALLOWED_ACCELERATORS:
            raise OperatorError(
                ErrorClass.GUARDRAIL,
                f"Unsupported accelerator in --unlock: {accel}. "
                f"Allowed: {', '.join(sorted(ALLOWED_ACCELERATORS))}",
                exit_code=ExitCode.GUARDRAIL,
            )
        result[accel] = parse_duration(dur_str)

    return result


def verify_gpu_name(expected_gpu: str, nvidia_smi_name: str) -> bool:
    """Return True if the actual nvidia-smi GPU name matches the requested Colab GPU tier."""
    key = expected_gpu.strip().upper()
    if key == "CPU":
        return True
    pattern = GPU_NVIDIA_SMI_PATTERNS.get(key)
    if pattern is None:
        return False
    return bool(pattern.search(nvidia_smi_name or ""))


def query_nvidia_smi_name(
    session: str,
    *,
    config: OperatorConfig | None = None,
    run_fn: Callable[..., ColabResult] = run_colab,
) -> str:
    """Query `nvidia-smi --query-gpu=name` on the VM and return the GPU name."""
    res = exec_code(
        session,
        _NVIDIA_SMI_PY,
        config=config,
        timeout_s=60.0,
        local_timeout_s=75.0,
        retries=1,
        run_fn=run_fn,
    )
    stdout = res.stdout or ""
    for line in stdout.splitlines():
        if _GPU_MARKER in line:
            return line.split(_GPU_MARKER, 1)[1].strip()
    non_empty = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    return non_empty[-1] if non_empty else ""


def _write_status_file(path: Path | None, payload: dict[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _format_hms(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _safe_get_usage(
    config: OperatorConfig | None,
    run_fn: Callable[..., ColabResult],
) -> UsageInfo | None:
    try:
        return get_usage(config=config, run_fn=run_fn)
    except OperatorError as exc:
        if exc.error_class == ErrorClass.AUTH:
            raise
        return None


def acquire_session(
    session: str,
    priority: str | Sequence[str],
    *,
    high_mem: bool = False,
    max_wait_s: float = 14400.0,
    poll_s: float = 120.0,
    report_every_s: float = 600.0,
    max_rate: float | None = None,
    unlock: str | Mapping[str, float | int | str] | None = None,
    status_file: Path | None = None,
    reuse: bool = False,
    disconnect_threshold: int = 2,
    config: OperatorConfig | None = None,
    run_fn: Callable[..., ColabResult] = run_colab,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    stderr_stream: Any = None,
) -> dict[str, Any]:
    """Acquire a Colab VM according to accelerator priority (e.g. H100,G4,A100 or CPU).

    - Validates accelerator names against whitelist (GUARDRAIL / exit 8 on invalid).
    - Rejects duplicate session name unless `reuse=True` (GUARDRAIL / exit 8).
    - Aborts immediately on AUTH error (exit 3) without trying remaining accelerators.
    - Uses >= 600s timeout and COLAB_CLI_REQUEST_TIMEOUT for `colab new`; on TRANSIENT
      errors checks `sessions` + `usage` and aborts with `orphan_suspected=True` if an
      unknown assignment appeared on the backend.
    - Verifies GPU model via `nvidia-smi` and stops+retries on mismatch.
    - Enforces `max_rate` if given (stops+retries if usage rate exceeds cap).
    - Enforces `max_wait_s` (exit 10) and cleans up any created session before exiting.
    - Writes periodic JSON updates to `status_file` and progress lines to stderr.
    """
    err_out = stderr_stream if stderr_stream is not None else sys.stderr
    priority_list = parse_priority_list(priority)
    unlock_s = parse_unlock_map(unlock)

    existing_sessions = list_sessions(config=config, run_fn=run_fn)
    existing = next((s for s in existing_sessions if s["name"] == session), None)
    if existing is not None:
        if not reuse:
            raise OperatorError(
                ErrorClass.GUARDRAIL,
                f"Session '{session}' already exists. Pass --reuse to attach to it or choose another name.",
                exit_code=ExitCode.GUARDRAIL,
            )
        usage_now = _safe_get_usage(config, run_fn)
        gpu_label = (existing.get("gpu") or priority_list[0]).upper()
        smi_name = ""
        if gpu_label != "CPU":
            try:
                smi_name = query_nvidia_smi_name(session, config=config, run_fn=run_fn)
            except OperatorError:
                smi_name = existing.get("gpu") or ""
        result_data = {
            "session": session,
            "gpu": gpu_label,
            "nvidia_smi_name": smi_name,
            "reused": True,
            "attempts": [],
            "waited_s": 0.0,
            "usage_before": usage_now.to_dict() if usage_now else None,
            "usage_after": usage_now.to_dict() if usage_now else None,
        }
        _write_status_file(
            status_file,
            {
                "state": "acquired",
                "session": session,
                "gpu": gpu_label,
                "nvidia_smi_name": smi_name,
                "round": 0,
                "waited_s": 0.0,
                "updated_at": _utc_now_iso(),
            },
        )
        return result_data

    baseline_session_keys = {(s["name"], s.get("endpoint", "")) for s in existing_sessions}
    usage_before = _safe_get_usage(config, run_fn)
    baseline_assignments = (
        usage_before.active_assignments if usage_before is not None else len(existing_sessions)
    )

    start_ts = clock_fn()
    last_report_ts = start_ts
    attempts: list[dict[str, Any]] = []
    created_sessions: set[str] = set()
    round_num = 0
    verify_disconnect_limit = max(1, int(disconnect_threshold))
    consecutive_verify_disconnects = 0

    def _cleanup_created() -> None:
        for sess_name in list(created_sessions):
            try:
                stop_session(
                    sess_name,
                    config=config,
                    verify=True,
                    run_fn=run_fn,
                    sleep_fn=sleep_fn,
                )
            except OperatorError:
                pass
            finally:
                created_sessions.discard(sess_name)

    def _emit_status(
        state: str,
        round_last: dict[str, str],
        next_in_s: float | None,
        *,
        orphan_suspected: bool = False,
    ) -> None:
        elapsed = max(0.0, clock_fn() - start_ts)
        payload: dict[str, Any] = {
            "state": state,
            "session": session,
            "priority": priority_list,
            "round": round_num,
            "elapsed_s": round(elapsed, 2),
            "max_wait_s": max_wait_s,
            "last": round_last,
            "next_in_s": round(next_in_s, 1) if next_in_s is not None else None,
            "attempts_count": len(attempts),
            "updated_at": _utc_now_iso(),
        }
        if unlock_s:
            payload["unlock_s"] = unlock_s
        if orphan_suspected:
            payload["orphan_suspected"] = True
        _write_status_file(status_file, payload)

    try:
        while True:
            round_num += 1
            round_last: dict[str, str] = {}
            if round_num > 1:
                refreshed_before = _safe_get_usage(config, run_fn)
                if refreshed_before is not None:
                    usage_before = refreshed_before
                    baseline_assignments = refreshed_before.active_assignments

            for accel in priority_list:
                elapsed = clock_fn() - start_ts
                if round_num > 1 and elapsed >= max_wait_s:
                    break

                unlock_at = unlock_s.get(accel, 0.0)
                if elapsed < unlock_at:
                    round_last[accel] = f"LOCKED({int(max(1.0, unlock_at - elapsed))}s)"
                    continue

                new_args = ["new", "-s", session]
                if accel != "CPU":
                    new_args.extend(["--gpu", accel])
                if high_mem:
                    new_args.append("--high-mem")

                attempt_ts = _utc_now_iso()
                try:
                    run_fn(
                        new_args,
                        config=config,
                        timeout_s=NEW_SESSION_TIMEOUT_S,
                        env_extra={"COLAB_CLI_REQUEST_TIMEOUT": COLAB_REQUEST_TIMEOUT_ENV},
                        retries=0,
                    )
                except OperatorError as exc:
                    if exc.error_class == ErrorClass.AUTH:
                        attempts.append({"ts": attempt_ts, "gpu": accel, "result": "AUTH"})
                        round_last[accel] = "AUTH"
                        _emit_status("auth_error", round_last, None)
                        raise
                    if exc.error_class == ErrorClass.TRANSIENT:
                        # O-4: Verify whether backend silently allocated a VM before timeout/disconnect.
                        post_sessions = list_sessions(config=config, run_fn=run_fn)
                        post_usage = _safe_get_usage(config, run_fn)
                        post_keys = {(s["name"], s.get("endpoint", "")) for s in post_sessions}
                        new_unknown = post_keys - baseline_session_keys
                        assignments_increased = (
                            post_usage is not None
                            and post_usage.active_assignments > baseline_assignments
                        )
                        if new_unknown or assignments_increased:
                            attempts.append(
                                {
                                    "ts": attempt_ts,
                                    "gpu": accel,
                                    "result": "ORPHAN_SUSPECTED",
                                }
                            )
                            round_last[accel] = "ORPHAN_SUSPECTED"
                            _emit_status("orphan_suspected", round_last, None, orphan_suspected=True)
                            raise OperatorError(
                                ErrorClass.TRANSIENT,
                                f"Transient error during `colab new` for '{session}' ({accel}) "
                                f"and backend shows unexpected active assignment(s); aborting to prevent duplicate VMs.",
                                retryable=False,
                                exit_code=ExitCode.TRANSIENT,
                                details={
                                    "orphan_suspected": True,
                                    "session": session,
                                    "gpu": accel,
                                    "baseline_assignments": baseline_assignments,
                                    "active_assignments": (
                                        post_usage.active_assignments if post_usage else None
                                    ),
                                    "sessions": post_sessions,
                                },
                            ) from exc

                        attempts.append({"ts": attempt_ts, "gpu": accel, "result": "TRANSIENT"})
                        round_last[accel] = "TRANSIENT"
                        _emit_status("acquiring", round_last, None)
                        continue
                    if exc.error_class == ErrorClass.UNAVAILABLE:
                        attempts.append({"ts": attempt_ts, "gpu": accel, "result": "UNAVAILABLE"})
                        round_last[accel] = "UNAVAILABLE"
                        _emit_status("acquiring", round_last, None)
                        continue
                    attempts.append(
                        {"ts": attempt_ts, "gpu": accel, "result": exc.error_class.value}
                    )
                    round_last[accel] = exc.error_class.value
                    _emit_status("failed", round_last, None)
                    raise

                # Session was created on Colab backend; track it for guaranteed cleanup.
                created_sessions.add(session)

                # Verify actual GPU hardware via nvidia-smi (protects against silent fallback).
                nvidia_smi_name = ""
                if accel != "CPU":
                    try:
                        nvidia_smi_name = query_nvidia_smi_name(
                            session, config=config, run_fn=run_fn
                        )
                    except OperatorError as exc:
                        if exc.error_class == ErrorClass.AUTH:
                            _cleanup_created()
                            raise
                        _cleanup_created()
                        attempts.append(
                            {
                                "ts": attempt_ts,
                                "gpu": accel,
                                "result": f"VERIFY_ERROR:{exc.error_class.value}",
                            }
                        )
                        round_last[accel] = "VERIFY_ERROR"
                        if exc.error_class == ErrorClass.NOT_FOUND:
                            consecutive_verify_disconnects += 1
                            print(
                                f"[acquire] ALERT: session '{session}' lost right after acquire "
                                f"({consecutive_verify_disconnects}/{verify_disconnect_limit}, 404/401): {exc.message}",
                                file=err_out,
                                flush=True,
                            )
                            if consecutive_verify_disconnects >= verify_disconnect_limit:
                                print(
                                    f"[acquire] FAST-FAIL: {consecutive_verify_disconnects} consecutive session-lost "
                                    "(404/401) responses during GPU verification; aborting to avoid hammering Colab backend "
                                    "(check proxy IP / browser CAPTCHA).",
                                    file=err_out,
                                    flush=True,
                                )
                                _emit_status("disconnect_fast_fail", round_last, None)
                                raise OperatorError(
                                    ErrorClass.NOT_FOUND,
                                    f"Session '{session}' was lost right after acquire "
                                    f"{consecutive_verify_disconnects} consecutive times (404/401); "
                                    "aborting acquire (check proxy exit IP or browser CAPTCHA).",
                                    retryable=False,
                                    exit_code=ExitCode.NOT_FOUND,
                                    raw_output=exc.raw_output,
                                    details={
                                        "disconnect_fast_fail": True,
                                        "consecutive_disconnects": consecutive_verify_disconnects,
                                        "session": session,
                                        "gpu": accel,
                                        "attempts": attempts,
                                    },
                                ) from exc
                        else:
                            consecutive_verify_disconnects = 0
                        _emit_status("acquiring", round_last, None)
                        continue
                    consecutive_verify_disconnects = 0

                    if not verify_gpu_name(accel, nvidia_smi_name):
                        _cleanup_created()
                        attempts.append(
                            {
                                "ts": attempt_ts,
                                "gpu": accel,
                                "result": "MISMATCH",
                                "nvidia_smi_name": nvidia_smi_name,
                            }
                        )
                        round_last[accel] = f"MISMATCH({nvidia_smi_name or 'empty'})"
                        _emit_status("acquiring", round_last, None)
                        continue

                # Check CU burn rate cap if requested (concurrent-safe: use delta_rate when other VMs are active).
                usage_after = _safe_get_usage(config, run_fn)
                effective_vm_rate: float | None = None
                if max_rate is not None and usage_after is not None:
                    if usage_after.active_assignments <= 1:
                        effective_vm_rate = usage_after.rate_per_hr
                    elif (
                        usage_before is not None
                        and usage_after.active_assignments == usage_before.active_assignments + 1
                    ):
                        delta_r = usage_after.rate_per_hr - usage_before.rate_per_hr
                        if delta_r > 0:
                            effective_vm_rate = round(delta_r, 4)
                    # If concurrent VMs changed during wait so delta_rate is unavailable, do NOT falsely
                    # reject this newly acquired VM based on another VM's summed account rate.
                if (
                    max_rate is not None
                    and effective_vm_rate is not None
                    and effective_vm_rate > max_rate
                ):
                    _cleanup_created()
                    attempts.append(
                        {
                            "ts": attempt_ts,
                            "gpu": accel,
                            "result": "RATE_EXCEEDED",
                            "rate_per_hr": effective_vm_rate,
                            "account_rate_per_hr": usage_after.rate_per_hr if usage_after else None,
                        }
                    )
                    round_last[accel] = f"RATE_EXCEEDED({effective_vm_rate})"
                    _emit_status("acquiring", round_last, None)
                    continue

                waited_s = round(max(0.0, clock_fn() - start_ts), 3)
                attempts.append(
                    {
                        "ts": attempt_ts,
                        "gpu": accel,
                        "result": "OK",
                        "nvidia_smi_name": nvidia_smi_name,
                    }
                )
                round_last[accel] = "OK"
                created_sessions.discard(session)
                _emit_status("acquired", round_last, 0.0)
                return {
                    "session": session,
                    "gpu": accel,
                    "nvidia_smi_name": nvidia_smi_name,
                    "reused": False,
                    "attempts": attempts,
                    "waited_s": waited_s,
                    "usage_before": usage_before.to_dict() if usage_before else None,
                    "usage_after": usage_after.to_dict() if usage_after else None,
                }

            elapsed = clock_fn() - start_ts
            remaining = max_wait_s - elapsed
            if remaining <= 0:
                _cleanup_created()
                _emit_status("timeout", round_last, None)
                raise OperatorError(
                    ErrorClass.WAIT_TIMEOUT,
                    f"Timed out after {elapsed:.1f}s waiting to acquire any of {priority_list}",
                    retryable=True,
                    exit_code=ExitCode.WAIT_TIMEOUT,
                )

            sleep_for = min(poll_s, remaining)
            _emit_status("waiting", round_last, sleep_for)

            now_ts = clock_fn()
            if round_num == 1 or (now_ts - last_report_ts) >= report_every_s:
                last_summary = ",".join(f"{k}:{v}" for k, v in round_last.items())
                print(
                    f"[acquire] {_format_hms(elapsed)} round={round_num} "
                    f"last={{{last_summary}}} next_in={int(sleep_for)}s",
                    file=err_out,
                    flush=True,
                )
                last_report_ts = now_ts

            sleep_fn(sleep_for)
    except Exception:
        _cleanup_created()
        raise
