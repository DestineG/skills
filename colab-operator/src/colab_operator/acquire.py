"""Priority GPU/CPU acquisition with nvidia-smi verification, rate checks, and status-file reporting."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, NoReturn, Sequence

from colab_operator.colab import (
    ColabResult,
    exec_code,
    list_sessions,
    run_colab,
    stop_session,
)
from colab_operator.config import OperatorConfig, parse_duration
from colab_operator.errors import ErrorClass, ExitCode, OperatorError
from colab_operator.ownership import (
    DEFAULT_ACCOUNT_LOCK_TIMEOUT_S,
    DEFAULT_SIBLING_RECHECK_S,
    OrphanAssessment,
    SiblingEndpoint,
    account_file_lock,
    assess_transient_orphan,
    evaluate_recheck_orphan,
    has_sibling_config_sources,
    read_session_endpoint_from_config,
    read_sibling_endpoints,
    resolve_account_lock_path,
    resolve_account_lock_timeout_s,
    resolve_sibling_config_paths,
)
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
    serialized = json.dumps(payload, indent=2, ensure_ascii=False)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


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


def _safe_list_sessions(
    config: OperatorConfig | None,
    run_fn: Callable[..., ColabResult],
) -> list[dict[str, Any]] | None:
    try:
        return list_sessions(config=config, run_fn=run_fn)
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
    sibling_configs: Sequence[str | Path] | None = None,
    sibling_config_dir: str | Path | None = None,
    sibling_recheck_s: float = DEFAULT_SIBLING_RECHECK_S,
    account_lock: str | Path | None = None,
    account_lock_timeout_s: float | str | None = None,
    env: Mapping[str, str] | None = None,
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
      errors checks `sessions` + `usage` against known sibling `--colab-config` endpoints
      (with optional `sibling_recheck_s` grace wait) and aborts with `orphan_suspected=True`
      only if an unexplained assignment appeared on the backend.
    - Optionally serializes the `colab new` critical window with `account_lock` (never held
      across backoff sleeps).
    - Verifies GPU model via `nvidia-smi` and stops+retries on mismatch.
    - Enforces `max_rate` if given (stops+retries if usage rate exceeds cap).
    - Enforces `max_wait_s` (exit 10) and cleans up any created session before exiting,
      including if writing the final `status_file` fails.
    - Writes periodic JSON updates to `status_file` and progress lines to stderr.
    """
    err_out = stderr_stream if stderr_stream is not None else sys.stderr
    priority_list = parse_priority_list(priority)
    unlock_s = parse_unlock_map(unlock)
    resolved_account_lock_timeout_s = resolve_account_lock_timeout_s(
        account_lock_timeout_s,
        env=env,
        default=DEFAULT_ACCOUNT_LOCK_TIMEOUT_S,
    )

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

    own_colab_config = config.colab_config if config is not None else None
    sibling_sources_configured = has_sibling_config_sources(
        sibling_configs=sibling_configs,
        sibling_config_dir=sibling_config_dir,
        exclude_config=own_colab_config,
        env=env,
    )
    resolved_account_lock = resolve_account_lock_path(account_lock, env=env)
    recheck_wait_s = max(0.0, float(sibling_recheck_s))

    def _load_sibling_endpoints() -> dict[str, SiblingEndpoint]:
        if not sibling_sources_configured:
            return {}
        paths = resolve_sibling_config_paths(
            sibling_configs=sibling_configs,
            sibling_config_dir=sibling_config_dir,
            exclude_config=own_colab_config,
            env=env,
        )
        return read_sibling_endpoints(paths, exclude_config=own_colab_config)

    initial_baseline_keys: set[tuple[str, str]] = {
        (s["name"], s.get("endpoint", "")) for s in existing_sessions
    }
    known_baseline_sibling_keys: set[tuple[str, str]] = set()
    usage_before = _safe_get_usage(config, run_fn)
    baseline_assignments = (
        usage_before.active_assignments if usage_before is not None else len(existing_sessions)
    )

    start_ts = clock_fn()
    last_report_ts = start_ts
    attempts: list[dict[str, Any]] = []
    created_sessions: set[str] = set()
    created_session_endpoints: dict[str, str] = {}
    round_num = 0
    current_round_last: dict[str, str] = {}
    had_prior_transient = False
    last_transient_gpu: str | None = None
    verify_disconnect_limit = max(1, int(disconnect_threshold))
    consecutive_verify_disconnects = 0

    def _find_live_endpoint(sess_name: str, cleanup_exc: BaseException) -> str | None:
        if isinstance(cleanup_exc, OperatorError):
            raw_ep = cleanup_exc.details.get("endpoint")
            if isinstance(raw_ep, str) and raw_ep.strip():
                return raw_ep.strip()
            raw_eps = cleanup_exc.details.get("surviving_endpoints")
            if isinstance(raw_eps, list):
                for item in raw_eps:
                    if isinstance(item, str) and item.strip():
                        return item.strip()
        try:
            live_sessions = _safe_list_sessions(config, run_fn)
        except Exception:
            live_sessions = None
        if live_sessions:
            for rec in live_sessions:
                if rec.get("name") == sess_name and isinstance(rec.get("endpoint"), str):
                    ep = rec["endpoint"].strip()
                    if ep:
                        return ep
        recorded_ep = created_session_endpoints.get(sess_name)
        if recorded_ep:
            return recorded_ep
        return read_session_endpoint_from_config(own_colab_config, sess_name)

    def _cleanup_created() -> list[dict[str, Any]]:
        unverified: list[dict[str, Any]] = []
        for sess_name in list(created_sessions):
            try:
                stop_session(
                    sess_name,
                    config=config,
                    verify=True,
                    expected_endpoint=created_session_endpoints.get(sess_name),
                    run_fn=run_fn,
                    sleep_fn=sleep_fn,
                )
                created_sessions.discard(sess_name)
                created_session_endpoints.pop(sess_name, None)
            except Exception as cleanup_exc:
                # Retain ownership in `created_sessions` when stop cannot be verified!
                live_endpoint = _find_live_endpoint(sess_name, cleanup_exc)
                record: dict[str, Any] = {
                    "session": sess_name,
                    "endpoint": live_endpoint,
                    "error": str(cleanup_exc),
                    "error_class": (
                        cleanup_exc.error_class.value
                        if isinstance(cleanup_exc, OperatorError)
                        else type(cleanup_exc).__name__
                    ),
                    "verified": False,
                }
                unverified.append(record)
                print(
                    f"[acquire] ERROR: cleanup stop UNVERIFIED for live session '{sess_name}' "
                    f"(endpoint={live_endpoint or 'unknown'}): {cleanup_exc}",
                    file=err_out,
                    flush=True,
                )
        return unverified

    def _emit_status(
        state: str,
        round_last: dict[str, str],
        next_in_s: float | None,
        *,
        orphan_suspected: bool = False,
        extra_fields: Mapping[str, Any] | None = None,
        best_effort: bool = False,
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
        if extra_fields:
            payload.update(extra_fields)
        try:
            _write_status_file(status_file, payload)
        except OSError as io_exc:
            if not best_effort:
                raise
            print(
                f"[acquire] WARNING: failed to write status file '{status_file}' "
                f"(state={state}): {io_exc}",
                file=err_out,
                flush=True,
            )

    def _raise_cleanup_unverified(
        unverified: list[dict[str, Any]],
        *,
        cause: BaseException | None,
        round_last: dict[str, str],
        reason: str = "",
    ) -> NoReturn:
        surviving_endpoints = [
            str(item["endpoint"])
            for item in unverified
            if isinstance(item.get("endpoint"), str) and str(item["endpoint"]).strip()
        ]
        sess_names = ", ".join(str(item["session"]) for item in unverified)
        ep_note = f" (surviving_endpoints={surviving_endpoints})" if surviving_endpoints else ""
        cause_desc = f"{type(cause).__name__}: {cause}" if cause is not None else reason
        details: dict[str, Any] = {
            "cleanup_unverified": True,
            "session": session,
            "unverified_sessions": unverified,
            "surviving_endpoints": surviving_endpoints,
            "remaining_created_sessions": sorted(created_sessions),
        }
        if cause is not None:
            details["cause_type"] = type(cause).__name__
            details["cause_message"] = str(cause)
            if isinstance(cause, OperatorError) and cause.details:
                details["cause_details"] = dict(cause.details)
        elif reason:
            details["reason"] = reason

        if not isinstance(cause, OSError):
            _emit_status(
                "cleanup_unverified",
                round_last,
                None,
                extra_fields={
                    "cleanup_unverified": True,
                    "surviving_endpoints": surviving_endpoints,
                    "unverified_sessions": unverified,
                },
                best_effort=True,
            )

        err_class = (
            cause.error_class
            if isinstance(cause, OperatorError) and cause.error_class == ErrorClass.AUTH
            else ErrorClass.TRANSIENT
        )
        exit_code = (
            cause.exit_code
            if isinstance(cause, OperatorError) and cause.error_class == ErrorClass.AUTH
            else ExitCode.TRANSIENT
        )
        raise OperatorError(
            err_class,
            f"Cleanup stop could not be verified for live session(s) [{sess_names}]{ep_note} "
            f"after {cause_desc}; aborting without releasing ownership to prevent billing leak.",
            retryable=False,
            exit_code=exit_code,
            details=details,
        ) from cause

    def _check_and_abort_if_orphan(
        post_sessions: list[dict[str, Any]],
        post_usage: UsageInfo | None,
        *,
        accel_label: str,
        attempt_ts: str,
        round_last: dict[str, str],
        cause_exc: OperatorError | None,
        delayed_from_prior_transient: bool = False,
    ) -> tuple[OrphanAssessment, list[dict[str, Any]], UsageInfo | None]:
        effective_baseline_keys = initial_baseline_keys | known_baseline_sibling_keys
        sibling_eps = _load_sibling_endpoints()
        initial_assessment: OrphanAssessment = assess_transient_orphan(
            post_sessions,
            post_usage,
            baseline_session_keys=effective_baseline_keys,
            baseline_assignments=baseline_assignments,
            sibling_endpoints=sibling_eps,
        )

        assessment = initial_assessment
        final_sessions = post_sessions
        final_usage = post_usage
        recheck_error: str | None = None

        if (
            initial_assessment.orphan_suspected
            and sibling_sources_configured
            and recheck_wait_s > 0
        ):
            sleep_fn(recheck_wait_s)
            recheck_sessions: list[dict[str, Any]] | None = None
            recheck_usage: UsageInfo | None = None
            try:
                recheck_sessions = list_sessions(config=config, run_fn=run_fn)
            except Exception as recheck_exc:
                recheck_error = f"sessions_recheck_failed: {recheck_exc}"
            if recheck_sessions is not None:
                try:
                    recheck_usage = get_usage(config=config, run_fn=run_fn)
                except Exception as recheck_exc:
                    recheck_error = f"usage_recheck_failed: {recheck_exc}"

            # Fail-closed: ONLY re-evaluate when BOTH sessions and usage probes succeed cleanly,
            # and NEVER clear an initially observed unknown endpoint unless a valid sibling claims it.
            if recheck_sessions is not None and recheck_usage is not None:
                recheck_sib_eps = _load_sibling_endpoints()
                recheck_assessment, unclaimed_initial = evaluate_recheck_orphan(
                    initial_assessment,
                    recheck_sessions,
                    recheck_usage,
                    baseline_session_keys=effective_baseline_keys,
                    baseline_assignments=baseline_assignments,
                    sibling_endpoints=recheck_sib_eps,
                )
                assessment = recheck_assessment
                final_usage = recheck_usage
                if unclaimed_initial:
                    recheck_error = "unclaimed_initial_unknown_persists"
                    final_sessions = recheck_sessions if recheck_sessions else post_sessions
                else:
                    final_sessions = recheck_sessions

        if assessment.orphan_suspected:
            attempts.append(
                {
                    "ts": attempt_ts,
                    "gpu": accel_label,
                    "result": "ORPHAN_SUSPECTED",
                }
            )
            round_last[accel_label] = "ORPHAN_SUSPECTED"
            _emit_status(
                "orphan_suspected",
                round_last,
                None,
                orphan_suspected=True,
                best_effort=True,
            )
            orphan_details: dict[str, Any] = {
                "orphan_suspected": True,
                "session": session,
                "gpu": accel_label,
                "baseline_assignments": baseline_assignments,
                "expected_max_assignments": assessment.expected_max_assignments,
                "active_assignments": assessment.active_assignments,
                "new_unknown_sessions": [
                    {"name": name, "endpoint": ep}
                    for name, ep in sorted(assessment.new_unknown)
                ],
                "known_sibling_endpoints": sorted(
                    assessment.active_sibling_endpoints.keys()
                ),
                "sessions": final_sessions,
            }
            if delayed_from_prior_transient:
                orphan_details["delayed_from_prior_transient"] = True
            if recheck_error is not None:
                orphan_details["recheck_error"] = recheck_error
            msg = (
                f"Delayed unexpected active assignment(s) detected on round {round_num} after "
                f"prior transient `colab new` failure for '{session}' ({accel_label}); "
                f"aborting to prevent duplicate VMs."
                if delayed_from_prior_transient
                else f"Transient error during `colab new` for '{session}' ({accel_label}) "
                f"and backend shows unexpected active assignment(s); aborting to prevent duplicate VMs."
            )
            err = OperatorError(
                ErrorClass.TRANSIENT,
                msg,
                retryable=False,
                exit_code=ExitCode.TRANSIENT,
                details=orphan_details,
            )
            if cause_exc is not None:
                raise err from cause_exc
            raise err

        return assessment, final_sessions, final_usage

    try:
        while True:
            round_num += 1
            round_last: dict[str, str] = {}
            current_round_last = round_last
            if round_num > 1:
                need_round_sessions = sibling_sources_configured or had_prior_transient
                round_sessions = (
                    _safe_list_sessions(config, run_fn) if need_round_sessions else None
                )
                refreshed_before = _safe_get_usage(config, run_fn)

                if had_prior_transient:
                    # Never silently absorb a delayed unknown orphan from a prior round's TRANSIENT
                    # failure into baseline before issuing another `colab new`!
                    delayed_assessment, _, delayed_usage = _check_and_abort_if_orphan(
                        round_sessions if round_sessions is not None else [],
                        refreshed_before,
                        accel_label=last_transient_gpu or priority_list[0],
                        attempt_ts=_utc_now_iso(),
                        round_last=round_last,
                        cause_exc=None,
                        delayed_from_prior_transient=True,
                    )
                    if delayed_usage is not None:
                        usage_before = delayed_usage
                        baseline_assignments = delayed_usage.active_assignments
                    elif round_sessions is not None:
                        baseline_assignments = len(round_sessions)
                    initial_baseline_keys &= set(delayed_assessment.post_keys)
                    known_baseline_sibling_keys = (
                        (known_baseline_sibling_keys & set(delayed_assessment.post_keys))
                        | set(delayed_assessment.known_new_siblings)
                    )
                else:
                    if refreshed_before is not None:
                        usage_before = refreshed_before
                        baseline_assignments = refreshed_before.active_assignments
                    elif round_sessions is not None:
                        baseline_assignments = len(round_sessions)
                    if sibling_sources_configured and round_sessions is not None:
                        round_keys = {
                            (s["name"], s.get("endpoint", "")) for s in round_sessions
                        }
                        round_sib_eps = _load_sibling_endpoints()
                        initial_baseline_keys &= round_keys
                        known_baseline_sibling_keys = {
                            (name, ep)
                            for name, ep in round_keys
                            if name == "?" and ep and ep in round_sib_eps
                        }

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
                post_lock_timed_out_elapsed: float | None = None
                try:
                    effective_lock_timeout_s = resolved_account_lock_timeout_s
                    if resolved_account_lock is not None:
                        remaining_before_lock = max(0.0, max_wait_s - (clock_fn() - start_ts))
                        effective_lock_timeout_s = min(
                            resolved_account_lock_timeout_s, remaining_before_lock
                        )
                    with account_file_lock(
                        resolved_account_lock,
                        timeout_s=effective_lock_timeout_s,
                        clock_fn=clock_fn,
                        sleep_fn=sleep_fn,
                    ):
                        if resolved_account_lock is not None:
                            post_lock_elapsed = clock_fn() - start_ts
                            if post_lock_elapsed >= max_wait_s:
                                post_lock_timed_out_elapsed = post_lock_elapsed
                            elif had_prior_transient:
                                lock_sessions = _safe_list_sessions(config, run_fn)
                                lock_usage = _safe_get_usage(config, run_fn)
                                lock_assessment, _, lock_final_usage = _check_and_abort_if_orphan(
                                    lock_sessions if lock_sessions is not None else [],
                                    lock_usage,
                                    accel_label=last_transient_gpu or accel,
                                    attempt_ts=_utc_now_iso(),
                                    round_last=round_last,
                                    cause_exc=None,
                                    delayed_from_prior_transient=True,
                                )
                                if lock_final_usage is not None:
                                    usage_before = lock_final_usage
                                    baseline_assignments = lock_final_usage.active_assignments
                                elif lock_sessions is not None:
                                    baseline_assignments = len(lock_sessions)
                                initial_baseline_keys &= set(lock_assessment.post_keys)
                                known_baseline_sibling_keys = (
                                    (known_baseline_sibling_keys & set(lock_assessment.post_keys))
                                    | set(lock_assessment.known_new_siblings)
                                )
                        if post_lock_timed_out_elapsed is None:
                            run_fn(
                                new_args,
                                config=config,
                                timeout_s=NEW_SESSION_TIMEOUT_S,
                                env_extra={
                                    "COLAB_CLI_REQUEST_TIMEOUT": COLAB_REQUEST_TIMEOUT_ENV
                                },
                                retries=0,
                            )
                            # Session was created on Colab backend; track it immediately for guaranteed cleanup.
                            created_sessions.add(session)
                            created_ep = read_session_endpoint_from_config(
                                own_colab_config, session
                            )
                            if created_ep:
                                created_session_endpoints[session] = created_ep
                except OperatorError as exc:
                    if exc.details.get("orphan_suspected"):
                        raise
                    if exc.details.get("account_lock_timeout"):
                        now_elapsed = clock_fn() - start_ts
                        if now_elapsed >= max_wait_s:
                            _emit_status("timeout", round_last, None, best_effort=True)
                            raise OperatorError(
                                ErrorClass.WAIT_TIMEOUT,
                                f"Timed out after {now_elapsed:.1f}s waiting for account lock "
                                f"'{resolved_account_lock}' (max_wait_s={max_wait_s}s exceeded)",
                                retryable=True,
                                exit_code=ExitCode.WAIT_TIMEOUT,
                                details={
                                    "account_lock_timeout": True,
                                    "lock_path": str(resolved_account_lock),
                                },
                            ) from exc
                        attempts.append(
                            {"ts": attempt_ts, "gpu": accel, "result": "ACCOUNT_LOCK_TIMEOUT"}
                        )
                        round_last[accel] = "ACCOUNT_LOCK_TIMEOUT"
                        _emit_status("failed", round_last, None, best_effort=True)
                        raise
                    if exc.error_class == ErrorClass.AUTH:
                        attempts.append({"ts": attempt_ts, "gpu": accel, "result": "AUTH"})
                        round_last[accel] = "AUTH"
                        _emit_status("auth_error", round_last, None, best_effort=True)
                        raise
                    if exc.error_class == ErrorClass.TRANSIENT:
                        # O-4 + concurrent sibling awareness: verify whether backend silently allocated
                        # an unexplained VM before timeout/503/disconnect.
                        post_sessions = list_sessions(config=config, run_fn=run_fn)
                        post_usage = _safe_get_usage(config, run_fn)
                        assessment, post_sessions, post_usage = _check_and_abort_if_orphan(
                            post_sessions,
                            post_usage,
                            accel_label=accel,
                            attempt_ts=attempt_ts,
                            round_last=round_last,
                            cause_exc=exc,
                        )
                        had_prior_transient = True
                        last_transient_gpu = accel

                        if post_usage is not None:
                            initial_baseline_keys &= set(assessment.post_keys)
                            known_baseline_sibling_keys = (
                                (known_baseline_sibling_keys & set(assessment.post_keys))
                                | set(assessment.known_new_siblings)
                            )
                            usage_before = post_usage
                            baseline_assignments = post_usage.active_assignments

                        attempt_entry: dict[str, Any] = {
                            "ts": attempt_ts,
                            "gpu": accel,
                            "result": "TRANSIENT",
                        }
                        if assessment.active_sibling_endpoints:
                            matched_eps = sorted(assessment.active_sibling_endpoints.keys())
                            attempt_entry["sibling_endpoints"] = matched_eps
                            print(
                                f"[acquire] Transient error on {accel}; active backend endpoint(s) "
                                f"{', '.join(matched_eps)} matched sibling config(s); continuing.",
                                file=err_out,
                                flush=True,
                            )
                        attempts.append(attempt_entry)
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
                    _emit_status("failed", round_last, None, best_effort=True)
                    raise

                if post_lock_timed_out_elapsed is not None:
                    _emit_status("timeout", round_last, None, best_effort=True)
                    raise OperatorError(
                        ErrorClass.WAIT_TIMEOUT,
                        f"Timed out after {post_lock_timed_out_elapsed:.1f}s waiting for account lock "
                        f"before `colab new` (max_wait_s={max_wait_s}s exceeded)",
                        retryable=True,
                        exit_code=ExitCode.WAIT_TIMEOUT,
                        details={
                            "account_lock_timeout": True,
                            "lock_path": str(resolved_account_lock),
                        },
                    )

                # Verify actual GPU hardware via nvidia-smi (protects against silent fallback).
                nvidia_smi_name = ""
                if accel != "CPU":
                    try:
                        nvidia_smi_name = query_nvidia_smi_name(
                            session, config=config, run_fn=run_fn
                        )
                    except OperatorError as exc:
                        if exc.error_class == ErrorClass.AUTH:
                            unverified = _cleanup_created()
                            if unverified:
                                _raise_cleanup_unverified(unverified, cause=exc, round_last=round_last)
                            raise
                        unverified = _cleanup_created()
                        if unverified:
                            _raise_cleanup_unverified(unverified, cause=exc, round_last=round_last)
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
                                _emit_status(
                                    "disconnect_fast_fail", round_last, None, best_effort=True
                                )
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
                        unverified = _cleanup_created()
                        if unverified:
                            _raise_cleanup_unverified(
                                unverified,
                                cause=None,
                                round_last=round_last,
                                reason=f"GPU mismatch (expected {accel}, got '{nvidia_smi_name}')",
                            )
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
                    unverified = _cleanup_created()
                    if unverified:
                        _raise_cleanup_unverified(
                            unverified,
                            cause=None,
                            round_last=round_last,
                            reason=f"CU burn rate {effective_vm_rate}/hr exceeded max_rate {max_rate}/hr",
                        )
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
                result_payload = {
                    "session": session,
                    "gpu": accel,
                    "nvidia_smi_name": nvidia_smi_name,
                    "reused": False,
                    "attempts": attempts,
                    "waited_s": waited_s,
                    "usage_before": usage_before.to_dict() if usage_before else None,
                    "usage_after": usage_after.to_dict() if usage_after else None,
                }
                # Retain cleanup ownership until the final status file is durably written;
                # if writing fails (e.g. Windows PermissionError), except BaseException stops the VM.
                _emit_status("acquired", round_last, 0.0)
                created_sessions.discard(session)
                return result_payload

            elapsed = clock_fn() - start_ts
            remaining = max_wait_s - elapsed
            if remaining <= 0:
                unverified = _cleanup_created()
                if unverified:
                    _raise_cleanup_unverified(
                        unverified,
                        cause=None,
                        round_last=round_last,
                        reason=f"max_wait_s ({max_wait_s}s) expired",
                    )
                _emit_status("timeout", round_last, None, best_effort=True)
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
    except BaseException as exc:
        if isinstance(exc, OperatorError) and exc.details.get("cleanup_unverified"):
            raise
        unverified = _cleanup_created()
        if unverified:
            if isinstance(exc, Exception):
                _raise_cleanup_unverified(unverified, cause=exc, round_last=current_round_last)
            surviving_eps = [
                str(item["endpoint"])
                for item in unverified
                if isinstance(item.get("endpoint"), str) and str(item["endpoint"]).strip()
            ]
            print(
                f"[acquire] CRITICAL: cleanup_unverified=True after {type(exc).__name__}; "
                f"remaining_created_sessions={sorted(created_sessions)} surviving_endpoints={surviving_eps}",
                file=err_out,
                flush=True,
            )
        raise
