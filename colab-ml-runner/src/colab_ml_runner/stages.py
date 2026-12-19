"""Top-level Stage 0 / Stage 1 / Stage 2 orchestrator with 5-layer GPU teardown guarantee."""

from __future__ import annotations

import atexit
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shlex
import signal
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from colab_ml_runner.adapters.bridge import BridgeAdapter
from colab_ml_runner.adapters.git import GitAdapter
from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.failure_policy import should_retry_failed_step
from colab_ml_runner.guards import make_run_id, make_run_key, redact_text_secrets, validate_gpu_priority
from colab_ml_runner.handoff import (
    HANDOFF_ACK_FILENAME,
    HANDOFF_ARMED_FILENAME,
    HANDOFF_ARMED_TIMEOUT_S,
    HANDOFF_CLAIM_FILENAME,
    HANDOFF_POLL_INTERVAL_S,
    HANDOFF_REJECTED_FILENAME,
    HARD_SESSION_ROTATION_CEILING_H,
    MAX_HANDOFF_TIMEOUT_MIN,
    MIN_HANDOFF_SESSION_HEADROOM_H,
    build_handoff_clean_script,
    build_verify_reused_inputs_script,
    build_write_input_meta_script,
    compute_file_sha256,
    create_claim_exclusive,
    evaluate_handoff_eligibility,
    handoff_listener_alive,
    is_safe_run_key,
    is_session_owned_by_other_live_run,
    read_json_file_retry,
    release_claim_if_owned,
    validate_claim_from_donor,
    validate_source_for_claimant,
    write_handoff_json,
)
from colab_ml_runner.hardware import filter_compatible_gpus, resolve_gpu_spec
from colab_ml_runner.hot_patch import (
    HOLD_POLL_INTERVAL_S,
    MAX_HOLD_TIMEOUT_MIN,
    PATCH_REQUEST_FILENAME,
    RELEASE_REQUEST_FILENAME,
    build_clean_failed_artifacts_script,
    build_editable_check_script,
    build_gpu_clean_script,
    build_pip_freeze_probe_script,
    build_prune_invalidated_ckpts_script,
    claim_request_file,
    evaluate_hold_eligibility,
    hold_listener_alive,
    validate_patch_gates,
)
from colab_ml_runner.ledger import (
    CULedger,
    account_scope_key,
    discover_sibling_colab_configs,
    resolve_clean_acquire_rate,
    resolve_min_account_balance,
    resolve_prior_gpu_rate,
    settle_usage,
)
from colab_ml_runner.observability import (
    DIAGNOSE_SUMMARY_MAX_BYTES,
    DRIVE_EVENTS_UPLOAD_MAX_BYTES,
    RunObserver,
    diagnose_run,
    get_current_observer,
    observer_scope,
    prepare_truncated_events_file,
)
from colab_ml_runner.plan import ExperimentPlan, GpuProfileSpec, StepSegment, write_plan_copy
from colab_ml_runner.runtime_overrides import (
    HANDOFF_OVERRIDE_FILENAME,
    apply_budget_override_if_present,
    read_handoff_override,
    restore_plan_from_state,
)
from colab_ml_runner.state import (
    TERMINAL_STATES,
    HeartbeatHandle,
    RunState,
    StateStore,
    _is_pid_alive,
    parse_iso_utc,
    sanitize_state_for_drive,
    utc_now_iso,
)
from colab_ml_runner.steps import (
    VM_CKPT_DIR,
    VM_CODE_DIR,
    VM_JOBS_DIR,
    VM_MLR_ROOT,
    VM_SCRATCH_DIR,
    VM_STEP_SCRIPT,
    StepExecutor,
    _retry_control,
    is_session_lost_error,
)
from colab_ml_runner.smoke import (
    VM_SMOKE_JOB,
    LocalRunner,
    build_vm_smoke_cmd,
    build_vm_smoke_env,
    raise_vm_smoke_failure,
    run_local_smoke,
)
from colab_ml_runner.telemetry import safe_upsert_telemetry

REMOTE_MLR_STEP_PATH = Path(__file__).resolve().parent / "remote" / "mlr_step.py"
_CKPT_STEP_RE = re.compile(
    r"(?:^|[/\\._-])(?:step|ckpt|model|optim|meta|checkpoint)[_-]?(\d+)(?:[^0-9]|$)", re.IGNORECASE
)


def _is_best_ckpt(rel: str) -> bool:
    """Return True if *rel* is a best-weight checkpoint (`*_best.pt`, `*_best.*`, or `best.pt`)."""
    name = rel.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    return name.endswith("_best.pt") or "_best." in name or name == "best.pt"


def _select_ckpt_entries(entries: list[dict[str, Any]], *, keep_latest: int = 2) -> tuple[list[str], int]:
    """Select all best-weight checkpoints + latest `keep_latest` step checkpoint groups + non-step files (P0-1).

    Best checkpoints (`*_best.pt`, filenames containing `_best.`, or `best.pt`) are always retained
    outside `step_groups` pruning so multi-seed runs never lose earlier seeds' best weights across
    preemptions, even when their path/filename matches `_CKPT_STEP_RE`.

    Supports both rclone `lsjson` PascalCase keys (`Path`, `Name`, `Size`, `IsDir`) and lowercase keys.
    Skips directory entries (`IsDir=True`) and `.tmp` files so only complete real files are selected.
    """
    step_groups: dict[int, list[tuple[str, int]]] = {}
    always_keep: list[tuple[str, int]] = []
    for item in entries:
        if item.get("IsDir") or item.get("is_dir"):
            continue
        rel = str(
            item.get("Path") or item.get("path") or item.get("Name") or item.get("name") or ""
        ).strip().lstrip("/")
        if not rel or rel.lower().endswith(".tmp"):
            continue
        raw_size = (
            item.get("Size")
            if item.get("Size") is not None
            else (item.get("size") if item.get("size") is not None else item.get("bytes"))
        )
        try:
            size = max(0, int(raw_size or 0))
        except (TypeError, ValueError):
            size = 0
        if _is_best_ckpt(rel):
            always_keep.append((rel, size))
            continue
        m = _CKPT_STEP_RE.search(rel)
        if m:
            step_num = int(m.group(1))
            step_groups.setdefault(step_num, []).append((rel, size))
        else:
            always_keep.append((rel, size))

    selected: list[str] = []
    total_bytes = 0
    for rel, size in always_keep:
        selected.append(rel)
        total_bytes += size
    for step_num in sorted(step_groups.keys(), reverse=True)[:keep_latest]:
        for rel, size in step_groups[step_num]:
            selected.append(rel)
            total_bytes += size
    return selected, total_bytes


def default_state_root() -> Path:
    env_root = os.environ.get("MLR_STATE_DIR")
    if env_root:
        return Path(env_root)
    return Path.home() / ".colab-ml-runner"


def _assert_job_wait_ok(wait_res: dict[str, Any], label: str) -> None:
    """Require `job_wait` result to have exit_code == 0 (B4)."""
    rc = wait_res.get("exit_code")
    if rc != 0:
        obs = get_current_observer()
        if obs is not None:
            obs.record_step_tail(
                step_id=label,
                job_name=label,
                exit_code=int(rc) if isinstance(rc, int) else None,
                tail=(wait_res.get("log_tail") or wait_res.get("tail") or ""),
                reason=f"job_wait failed (exit_code={rc}, state={wait_res.get('state')})",
            )
        raise RunnerError(
            ErrorClass.UNKNOWN,
            f"Remote job '{label}' failed (exit_code={rc}, state={wait_res.get('state')}).",
            exit_code=ExitCode.UNKNOWN,
            details={"job": label, "wait_result": wait_res},
        )


_BG_PULL_AUTH_RE = re.compile(
    r"(?i)(AUTH_EXPIRED|invalid_grant|HTTP\s+401|error_class[\"']?\s*[:=]\s*[\"']?AUTH)"
)
_BG_PULL_INTEGRITY_RE = re.compile(r"(?i)(INTEGRITY_ERROR|md5\s+mismatch|sha256\s+mismatch)")
_BG_PULL_GUARDRAIL_RE = re.compile(r"(?i)(GUARDRAIL|path\s+traversal|targets\s+FUSE|DUPLICATE_PARENT)")
_BG_PULL_NOT_FOUND_RE = re.compile(
    r"(?i)(Drive\s+path\s+not\s+found|directory\s+not\s+found|error_class[\"']?\s*[:=]\s*[\"']?NOT_FOUND)"
)
_PULL_ERR_SEVERITY: dict[ErrorClass, tuple[int, ExitCode]] = {
    ErrorClass.AUTH: (0, ExitCode.AUTH),
    ErrorClass.GUARDRAIL: (1, ExitCode.GUARDRAIL),
    ErrorClass.INTEGRITY: (2, ExitCode.INTEGRITY),
    ErrorClass.NOT_FOUND: (3, ExitCode.NOT_FOUND),
    ErrorClass.BUDGET: (4, ExitCode.BUDGET),
    ErrorClass.TRANSIENT: (5, ExitCode.TRANSIENT),
    ErrorClass.UNKNOWN: (6, ExitCode.UNKNOWN),
}


@dataclass
class _ProvPullTask:
    alias: str
    meta: dict[str, Any]
    tag: str
    attempts: int = 0
    max_attempts: int = 3
    ready_at: float = 0.0
    started_at: float = 0.0
    missing_polls: int = 0


def _classify_bg_pull_failure(
    alias: str,
    tag: str,
    jstate: str,
    exit_code: int | None,
    log_tail: str,
) -> RunnerError:
    """Classify a failed VM-side background pull job into a structured RunnerError."""
    redacted = redact_text_secrets(log_tail or "")
    tail_clean = redacted[-600:].strip()
    snippet = " ".join(tail_clean.splitlines()[-4:]).strip()
    if len(snippet) > 240:
        snippet = snippet[-240:]
    tail_part = f" | tail: {snippet}" if snippet else ""
    details: dict[str, Any] = {
        "alias": alias,
        "tag": tag,
        "state": jstate,
        "exit_code": exit_code,
        "log_tail": tail_clean,
    }

    if _BG_PULL_AUTH_RE.search(tail_clean):
        return RunnerError(
            ErrorClass.AUTH,
            f"Drive authentication failed pulling input '{alias}' (tag={tag}, exit_code={exit_code}){tail_part}",
            exit_code=ExitCode.AUTH,
            retryable=False,
            details=details,
        )
    if _BG_PULL_INTEGRITY_RE.search(tail_clean):
        return RunnerError(
            ErrorClass.INTEGRITY,
            f"Checksum/integrity failure pulling input '{alias}' (tag={tag}, exit_code={exit_code}){tail_part}",
            exit_code=ExitCode.INTEGRITY,
            retryable=False,
            details=details,
        )
    if _BG_PULL_GUARDRAIL_RE.search(tail_clean):
        return RunnerError(
            ErrorClass.GUARDRAIL,
            f"Guardrail rejected pull for input '{alias}' (tag={tag}, exit_code={exit_code}){tail_part}",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details=details,
        )
    if exit_code == 3 or _BG_PULL_NOT_FOUND_RE.search(tail_clean):
        # Message & flag mark this explicitly as a Drive artifact 404 (not Colab VM session loss).
        return RunnerError(
            ErrorClass.NOT_FOUND,
            f"Drive input '{alias}' not found during pull (tag={tag}, exit_code={exit_code}){tail_part}",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
            details={**details, "drive_not_found": True},
        )
    return RunnerError(
        ErrorClass.TRANSIENT,
        f"Background pull for input '{alias}' (tag={tag}) failed (state={jstate}, exit_code={exit_code}){tail_part}",
        exit_code=ExitCode.TRANSIENT,
        retryable=True,
        details=details,
    )


def _aggregate_pull_errors(
    failed: list[tuple[str, RunnerError]],
    succeeded: set[str],
) -> RunnerError:
    """Aggregate one or more parallel input pull failures, prioritizing session-lost errors."""
    for _, err in failed:
        if is_session_lost_error(err):
            return err

    failed_records: list[dict[str, Any]] = []
    for alias, err in failed:
        rec: dict[str, Any] = {
            "alias": alias,
            "error_class": err.error_class.value,
            "exit_code": int(err.exit_code),
            "retryable": bool(err.retryable),
            "message": err.message,
        }
        if isinstance(err.details, dict):
            for k, v in err.details.items():
                if k not in ("failed_inputs", "succeeded_inputs") and k not in rec:
                    rec[k] = v
        failed_records.append(rec)

    succeeded_list = sorted(succeeded)
    if len(failed) == 1:
        alias, err = failed[0]
        merged_details = dict(err.details) if isinstance(err.details, dict) else {}
        merged_details["alias"] = alias
        merged_details["failed_inputs"] = failed_records
        merged_details["succeeded_inputs"] = succeeded_list
        return RunnerError(
            err.error_class,
            err.message,
            exit_code=err.exit_code,
            retryable=err.retryable,
            details=merged_details,
        )

    top_class = ErrorClass.UNKNOWN
    top_rank, top_code = _PULL_ERR_SEVERITY[ErrorClass.UNKNOWN]
    for _, err in failed:
        rank, code = _PULL_ERR_SEVERITY.get(err.error_class, (99, err.exit_code))
        if rank < top_rank:
            top_rank = rank
            top_class = err.error_class
            top_code = code

    all_retryable = all(bool(err.retryable) for _, err in failed)
    summary = "; ".join(f"{a} [{e.error_class.value}]: {e.message}" for a, e in failed)
    agg_details: dict[str, Any] = {"failed_inputs": failed_records, "succeeded_inputs": succeeded_list}
    if top_class == ErrorClass.NOT_FOUND and all(
        isinstance(err.details, dict) and err.details.get("drive_not_found") is True
        for _, err in failed
        if err.error_class == ErrorClass.NOT_FOUND
    ):
        agg_details["drive_not_found"] = True
    return RunnerError(
        top_class,
        f"PROVISIONING input pull failed for {len(failed)} input(s): {summary}",
        exit_code=top_code,
        retryable=all_retryable,
        details=agg_details,
    )


def sweep_orphans(
    *,
    operator: OperatorAdapter,
    state_root: Path | None = None,
    lock_expiry_s: float = 600.0,
    ledger: CULedger | None = None,
) -> dict[str, Any]:
    """Stop `mlr-*` and `prep-*` sessions whose run lock heartbeat has expired (> 10 min) (R11).

    Never touches sessions belonging to active runs with fresh lock heartbeats.
    Marks ledger contaminated if unnamed `[?]` orphans are reported by operator.
    """
    root = state_root or default_state_root()
    active_sessions_to_exclude: set[str] = set()

    runs_dir = root / "runs"
    if runs_dir.is_dir():
        for state_file in runs_dir.glob("*/run_state.json"):
            try:
                store = StateStore.load(state_file)
            except Exception as exc:
                obs = get_current_observer()
                if obs is not None:
                    obs.record_swallowed_error(
                        "sweep.load_state",
                        exc,
                        fallback="skip_corrupt_state",
                        meta={"path": str(state_file)},
                    )
                continue
            if store.state in TERMINAL_STATES:
                continue
            lock_expired = store.is_lock_expired(max_age_s=lock_expiry_s)
            if store.state == RunState.HOLDING:
                hold_info = store.data.get("hold") or {}
                exp_ts = hold_info.get("expires_at")
                lock_info = store.data.get("lock") or {}
                lock_pid = lock_info.get("pid")
                lock_host = lock_info.get("host")
                pid_dead_locally = lock_pid is None or (
                    (not lock_host or lock_host == socket.gethostname()) and not _is_pid_alive(int(lock_pid))
                )
                hold_expired = False
                if exp_ts:
                    try:
                        hold_expired = datetime.now(timezone.utc) > parse_iso_utc(str(exp_ts))
                    except ValueError:
                        pass
                # O1: Only reap an expired HOLDING early if lock expired OR owner PID is dead;
                # never kill a live runner actively applying a hot-patch (hold.applying=True / live PID).
                if hold_expired and (lock_expired or pid_dead_locally):
                    continue
            if store.state == RunState.HANDOFF_WAIT:
                ho_info = store.data.get("handoff") or {}
                exp_ts = ho_info.get("expires_at")
                lock_info = store.data.get("lock") or {}
                lock_pid = lock_info.get("pid")
                lock_host = lock_info.get("host")
                pid_dead_locally = lock_pid is None or (
                    (not lock_host or lock_host == socket.gethostname()) and not _is_pid_alive(int(lock_pid))
                )
                ho_expired = False
                if exp_ts:
                    try:
                        ho_expired = datetime.now(timezone.utc) > parse_iso_utc(str(exp_ts))
                    except ValueError:
                        pass
                # Reap an expired HANDOFF_WAIT only if lock expired or owner PID is dead (never kill live transfer).
                if ho_expired and (lock_expired or pid_dead_locally):
                    continue
            if store.state == RunState.ACQUIRING:
                ho_info = store.data.get("handoff") or {}
                if ho_info.get("role") == "claimant":
                    lock_info = store.data.get("lock") or {}
                    lock_pid = lock_info.get("pid")
                    lock_host = lock_info.get("host")
                    if lock_pid is None or (
                        (not lock_host or lock_host == socket.gethostname()) and not _is_pid_alive(int(lock_pid))
                    ):
                        continue
            if not lock_expired:
                cur = store.data.get("current") or {}
                if cur.get("session"):
                    active_sessions_to_exclude.add(str(cur["session"]))
                s0 = store.data.get("stage0") or {}
                if s0.get("status") == "running" and s0.get("session"):
                    active_sessions_to_exclude.add(str(s0["session"]))

    exclude_list = sorted(active_sessions_to_exclude)
    mlr_res = operator.stop_orphans(prefix="mlr-", exclude=exclude_list, verify=True)
    prep_res = operator.stop_orphans(prefix="prep-", exclude=exclude_list, verify=True)

    unstoppable = list(mlr_res.get("unstoppable_orphans") or [])
    for item in prep_res.get("unstoppable_orphans") or []:
        if item not in unstoppable:
            unstoppable.append(item)

    if unstoppable and ledger is not None:
        ledger.append(
            "preflight",
            attempt=0,
            unstoppable_orphans=unstoppable,
            note=f"unstoppable [?] orphans detected: {len(unstoppable)}",
        )

    return {
        "excluded_active_sessions": exclude_list,
        "mlr": mlr_res,
        "prep": prep_res,
        "unstoppable_orphans": unstoppable,
        "contaminated": bool(unstoppable),
    }


class RunOrchestrator:
    """Orchestrates PREFLIGHT -> STAGE0 -> ACQUIRING -> PROVISIONING -> RUNNING -> COLLECTING -> TEARDOWN."""

    def __init__(
        self,
        *,
        operator: OperatorAdapter,
        bridge: BridgeAdapter,
        git: GitAdapter,
        state_root: Path | None = None,
        poll_interval_s: float = 30.0,
        settle_poll_s: float = 60.0,
        settle_min_stable_s: float = 60.0,
        settle_max_wait_s: float = 600.0,
        heartbeat_interval_s: float = 60.0,
        max_transient_s: float = 900.0,
        grace_s: int = 600,
        max_provisioning_retries: int = 2,
        max_preemptions: int = 5,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        fault_hook: Callable[[str], None] | None = None,
        status_callback: Callable[[str], None] | None = None,
        hf_resolver: Callable[[str, str, str], str] | None = None,
        report_every_s: float = 900.0,
        observer: RunObserver | None = None,
        local_smoke_runner: LocalRunner | None = None,
        hold_poll_interval_s: float = HOLD_POLL_INTERVAL_S,
        wall_now_fn: Callable[[], datetime] | None = None,
        listener_check: Callable[[Path, str], bool] | None = None,
        pull_input_timeout_s: float = 1800.0,
        handoff_poll_interval_s: float = HANDOFF_POLL_INTERVAL_S,
        handoff_armed_timeout_s: float = HANDOFF_ARMED_TIMEOUT_S,
        handoff_wait_timeout_s: float = 0.0,
        handoff_listener_check: Callable[[Path, str], bool] | None = None,
        pid_alive: Callable[[int], bool] = _is_pid_alive,
    ) -> None:
        self.operator = operator
        self.bridge = bridge
        self.git = git
        self.state_root = state_root or default_state_root()
        self.poll_interval_s = poll_interval_s
        self.settle_poll_s = settle_poll_s
        self.settle_min_stable_s = settle_min_stable_s
        self.settle_max_wait_s = settle_max_wait_s
        self.heartbeat_interval_s = heartbeat_interval_s
        self.max_transient_s = max_transient_s
        self.grace_s = grace_s
        self.max_provisioning_retries = max_provisioning_retries
        self.max_preemptions = max_preemptions
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.fault_hook = fault_hook
        self.status_callback = status_callback
        self.hf_resolver = hf_resolver
        self.report_every_s = float(report_every_s)
        self.observer = observer
        self.local_smoke_runner = local_smoke_runner
        self.hold_poll_interval_s = float(hold_poll_interval_s)
        self.wall_now_fn = wall_now_fn or (lambda: datetime.now(timezone.utc))
        self.listener_check = listener_check
        self.pull_input_timeout_s = float(pull_input_timeout_s)
        self.handoff_poll_interval_s = float(handoff_poll_interval_s)
        self.handoff_armed_timeout_s = float(handoff_armed_timeout_s)
        self.handoff_wait_timeout_s = float(handoff_wait_timeout_s)
        self.handoff_listener_check = handoff_listener_check
        self.pid_alive = pid_alive

    def _obs(self) -> RunObserver | None:
        return get_current_observer() or self.observer

    def _run_dir(self, run_key: str) -> Path:
        return self.state_root / "runs" / run_key

    def _build_acquire_sibling_kwargs(self, state: StateStore) -> dict[str, Any]:
        """Discover same-account sibling `--colab-config` paths and explicit lock/recheck overrides for `colab-operator acquire` (Backlog #2)."""
        cfg = state.data.get("config") if isinstance(state.data.get("config"), dict) else {}
        own_colab_cfg = cfg.get("colab_config") or getattr(self.operator, "colab_config", None)
        acct_id = cfg.get("account_id") or os.environ.get("COLAB_MLR_ACCOUNT_ID")
        sibling_cfgs = discover_sibling_colab_configs(
            self.state_root,
            current_run_key=state.run_key,
            colab_config=own_colab_cfg,
            account_id=acct_id,
            now_dt=self.wall_now_fn(),
        )
        kwargs: dict[str, Any] = {}
        recheck = (os.environ.get("COLAB_MLR_SIBLING_RECHECK") or "").strip()
        env_lock = (os.environ.get("COLAB_MLR_ACCOUNT_LOCK") or "").strip()
        lock_timeout = (os.environ.get("COLAB_MLR_ACCOUNT_LOCK_TIMEOUT") or "").strip()
        if recheck:
            kwargs["sibling_recheck"] = recheck
        if env_lock:
            kwargs["account_lock"] = env_lock
        if lock_timeout:
            kwargs["account_lock_timeout"] = lock_timeout
        if sibling_cfgs:
            kwargs["sibling_configs"] = sibling_cfgs
            if "account_lock" not in kwargs:
                scope_key = account_scope_key(colab_config=own_colab_cfg, account_id=acct_id)
                safe_scope = re.sub(r"[^a-zA-Z0-9._-]+", "_", scope_key)
                kwargs["account_lock"] = str(self.state_root / "locks" / f"{safe_scope}.acquire.lock")
        return kwargs

    def _mirror_state(self, state: StateStore, ledger: CULedger) -> None:
        obs = self._obs()
        # Skill v0.3: Strip host-local colab_config paths before Drive upload, closing the temp file
        # handle BEFORE drive_upload to avoid Windows WinError 32 / PermissionError sharing violations.
        tmp_drive_state: Path | None = None
        try:
            sanitized = sanitize_state_for_drive(state.data)
            state.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_drive_state = state.state_path.with_name(
                f"run_state.drive.{os.getpid()}.{threading.get_ident()}.json.tmp"
            )
            with tmp_drive_state.open("w", encoding="utf-8") as fh:
                fh.write(json.dumps(sanitized, indent=2, ensure_ascii=False) + "\n")
                fh.flush()
            self.bridge.drive_upload(tmp_drive_state, f"runs/{state.run_key}/run_state.json")
        except Exception as exc:
            if obs is not None:
                obs.record_swallowed_error(
                    "mirror_state.upload_state", exc, fallback="local_state_only", meta={"run_key": state.run_key}
                )
        finally:
            if tmp_drive_state is not None:
                try:
                    tmp_drive_state.unlink(missing_ok=True)
                except OSError:
                    pass
        if ledger.ledger_path.is_file():
            try:
                self.bridge.drive_upload(ledger.ledger_path, f"runs/{state.run_key}/cu_ledger.jsonl")
            except Exception as exc:
                if obs is not None:
                    obs.record_swallowed_error(
                        "mirror_state.upload_ledger", exc, fallback="local_ledger_only", meta={"run_key": state.run_key}
                    )

    def _upload_diagnostics(
        self,
        state: StateStore,
        final_state: RunState,
        observer: RunObserver | None,
    ) -> None:
        """Decision 1A: Best-effort TEARDOWN upload of lightweight diagnose_summary.json (<20 KB) to Drive runs/<run_key>/,
        plus truncated events.jsonl (<=2 MB) on FAILED/ABORTED. Never affects outputs/ SHA256 or teardown.
        """
        try:
            run_dir = self._run_dir(state.run_key)
            if not run_dir.is_dir():
                return
            summary = diagnose_run(run_dir, max_summary_bytes=DIAGNOSE_SUMMARY_MAX_BYTES)
            summary_path = run_dir / "diagnose_summary.json"
            tmp_path = summary_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp_path, summary_path)
            try:
                self.bridge.drive_upload(summary_path, f"runs/{state.run_key}/diagnose_summary.json")
            except RunnerError as exc:
                if observer is not None:
                    observer.record_swallowed_error(
                        "teardown.upload_diagnose_summary", exc, fallback="local_diagnose_only"
                    )

            if final_state in (RunState.FAILED, RunState.ABORTED):
                events_path = run_dir / "events.jsonl"
                if events_path.is_file():
                    upload_path: Path | None = None
                    should_unlink = False
                    try:
                        upload_path, should_unlink = prepare_truncated_events_file(
                            events_path, max_bytes=DRIVE_EVENTS_UPLOAD_MAX_BYTES
                        )
                        self.bridge.drive_upload(upload_path, f"runs/{state.run_key}/events.jsonl")
                    except RunnerError as exc:
                        if observer is not None:
                            observer.record_swallowed_error(
                                "teardown.upload_events_jsonl", exc, fallback="local_events_only"
                            )
                    finally:
                        if should_unlink and upload_path is not None:
                            try:
                                upload_path.unlink(missing_ok=True)
                            except OSError:
                                pass
        except Exception as exc:
            if observer is not None:
                observer.record_swallowed_error("teardown.upload_diagnostics", exc, fallback="skip_diagnostics_upload")

    def _maybe_fault(self, stage_name: str) -> None:
        if self.fault_hook is not None:
            self.fault_hook(stage_name)

    def _resolve_hf_revision_local(self, repo_id: str, kind: str, revision: str) -> str:
        """Resolve a branch/tag revision (e.g. 'main') to a pinned 40-char commit SHA locally using HF_TOKEN (P1-5).

        Never silently falls back to 'main'; raises RunnerError if unresolvable unless already a 40-char hex SHA.
        """
        rev = revision.strip()
        if re.fullmatch(r"[0-9a-fA-F]{40}", rev):
            return rev.lower()
        if self.hf_resolver is not None:
            sha = str(self.hf_resolver(repo_id, kind, rev) or "").strip()
            if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
                raise RunnerError(
                    ErrorClass.UNKNOWN,
                    f"HF resolver returned invalid commit SHA {sha!r} for {kind} '{repo_id}' revision '{rev}'.",
                    exit_code=ExitCode.UNKNOWN,
                )
            return sha.lower()

        endpoint = (os.environ.get("HF_ENDPOINT") or "https://huggingface.co").rstrip("/")
        api_kind = "datasets" if kind == "dataset" else "models"
        quoted_repo = urllib.parse.quote(repo_id, safe="/")
        quoted_rev = urllib.parse.quote(rev, safe="")
        url = f"{endpoint}/api/{api_kind}/{quoted_repo}/revision/{quoted_rev}"
        headers = {"Accept": "application/json", "User-Agent": "colab-ml-runner/0.1"}
        hf_token = os.environ.get("HF_TOKEN")
        if hf_token:
            headers["Authorization"] = f"Bearer {hf_token}"

        req = urllib.request.Request(url, headers=headers, method="GET")
        proxy = os.environ.get("COLAB_OP_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            if proxy
            else urllib.request.build_opener()
        )
        try:
            with opener.open(req, timeout=30.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise RunnerError(
                    ErrorClass.AUTH,
                    f"Failed to resolve HF {kind} '{repo_id}@{rev}' (HTTP {exc.code}); set HF_TOKEN for private/gated repos.",
                    exit_code=ExitCode.AUTH,
                    retryable=False,
                ) from exc
            if exc.code == 404:
                raise RunnerError(
                    ErrorClass.NOT_FOUND,
                    f"HF {kind} '{repo_id}' revision '{rev}' not found (HTTP 404).",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                ) from exc
            raise RunnerError(
                ErrorClass.TRANSIENT,
                f"Failed to resolve HF {kind} '{repo_id}@{rev}' (HTTP {exc.code}).",
                exit_code=ExitCode.TRANSIENT,
                retryable=True,
            ) from exc
        except Exception as exc:
            raise RunnerError(
                ErrorClass.TRANSIENT,
                f"Failed to resolve HF {kind} '{repo_id}@{rev}' locally: {exc}",
                exit_code=ExitCode.TRANSIENT,
                retryable=True,
            ) from exc

        sha = str(payload.get("sha") or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            raise RunnerError(
                ErrorClass.UNKNOWN,
                f"HF API did not return a valid 40-char commit SHA for {kind} '{repo_id}@{rev}': got {sha!r}.",
                exit_code=ExitCode.UNKNOWN,
            )
        return sha.lower()

    def _measure_vm_dir_bytes(self, session: str, remote_dir: str) -> int:
        """Compute total byte size of a directory on the VM (P1-5)."""
        code = (
            "import os\n"
            f"root = {remote_dir!r}\n"
            "total = 0\n"
            "for dp, _dn, fns in os.walk(root):\n"
            "    for fn in fns:\n"
            "        p = os.path.join(dp, fn)\n"
            "        try:\n"
            "            if not os.path.islink(p):\n"
            "                total += os.path.getsize(p)\n"
            "        except OSError:\n"
            "            pass\n"
            "print('DIR_BYTES=' + str(total))\n"
        )
        try:
            res = self.operator.exec_code(session, code, timeout=60.0)
            for line in str(res.get("stdout") or "").splitlines():
                if line.startswith("DIR_BYTES="):
                    return int(line.split("=", 1)[1].strip())
        except (RunnerError, ValueError) as exc:
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "stage0.measure_vm_dir_bytes", exc, fallback="bytes=0", meta={"remote_dir": remote_dir}
                )
        return 0

    def _build_hf_download_cmd(self, repo_id: str, kind: str, revision_sha: str, local_dir: str) -> str:
        """Download HF model/dataset with fallback: hf -> huggingface-cli -> snapshot_download (S1)."""
        repo_type = "dataset" if kind == "dataset" else "model"
        py_fallback = (
            f"from huggingface_hub import snapshot_download; "
            f"snapshot_download(repo_id={repo_id!r}, repo_type={repo_type!r}, "
            f"revision={revision_sha!r}, local_dir={local_dir!r})"
        )
        return (
            f"if command -v hf >/dev/null 2>&1; then "
            f"hf download {shlex.quote(repo_id)} --repo-type {repo_type} --revision {shlex.quote(revision_sha)} --local-dir {shlex.quote(local_dir)}; "
            f"elif command -v huggingface-cli >/dev/null 2>&1; then "
            f"huggingface-cli download {shlex.quote(repo_id)} --repo-type {repo_type} --revision {shlex.quote(revision_sha)} --local-dir {shlex.quote(local_dir)}; "
            f"else python3 -c {shlex.quote(py_fallback)}; fi"
        )

    def _run_stage0(self, plan: ExperimentPlan, state: StateStore, ledger: CULedger) -> None:
        """Stage 0: archive code locally, acquire CPU VM prep-<task> to cache HF inputs to Drive, stop CPU VM."""
        if state.state != RunState.STAGE0:
            state.transition(RunState.STAGE0, note="starting stage0")
        run_dir = self._run_dir(state.run_key)

        commit_short = state.data["commit"]["short"]
        archive_local = run_dir / f"code-{commit_short}.tar"
        code_sha = self.git.create_archive(archive_local)
        code_drive_rel = f"runs/{state.run_key}/code/code-{commit_short}.tar"
        self.bridge.drive_upload(archive_local, code_drive_rel)
        state.data["stage0"]["code_snapshot"] = {"drive_path": code_drive_rel, "sha256": code_sha}
        state.data["commit"].setdefault("initial_sha", state.data["commit"]["sha"])
        if not state.data.get("code_revisions"):
            state.data["code_revisions"] = [
                {
                    "rev": 0,
                    "sha": state.data["commit"]["sha"],
                    "short": commit_short,
                    "code_snapshot_sha256": code_sha,
                    "drive_path": code_drive_rel,
                    "applied_at": utc_now_iso(),
                    "pip_freeze_sha256": None,
                }
            ]

        plan_local = run_dir / "plan.toml"
        write_plan_copy(plan, plan_local)
        self.bridge.drive_upload(plan_local, f"runs/{state.run_key}/plan.toml")

        if not plan.inputs:
            state.data["stage0"]["status"] = "done"
            state.save()
            return

        prep_session = f"prep-{plan.task}"
        state.data["stage0"]["session"] = prep_session
        state.data["stage0"]["status"] = "running"
        state.save()

        usage0 = self.operator.usage()
        if usage0.get("balance") is not None and isinstance(state.data.get("cu"), dict):
            state.data["cu"]["last_balance"] = float(usage0["balance"])
            state.data["cu"]["last_check_ts"] = utc_now_iso()
            state.save()
        ledger.append(
            "stage0_start",
            attempt=0,
            session=prep_session,
            gpu="CPU",
            balance=usage0.get("balance"),
            rate_per_hr=usage0.get("rate_per_hr"),
            active_assignments=usage0.get("active_assignments"),
            own_sessions=1,
        )

        cpu_acquired = False
        stage0_ok = False
        try:
            missing_inputs: list[tuple[Any, str, str]] = []
            for inp in plan.inputs:
                # 2A: Self-built Drive datasets (kind="dataset" with explicit drive_path) and artifacts
                # bypass HuggingFace commit SHA lookup and fail fast with NOT_FOUND if missing on Drive.
                is_drive_backed = (inp.kind == "artifact") or (inp.kind == "dataset" and bool(inp.drive_path))
                if is_drive_backed:
                    resolved_sha = inp.revision
                else:
                    # P1-5: Resolve HF revision locally BEFORE cache pre-check (never silently fall back to 'main')
                    resolved_sha = self._resolve_hf_revision_local(inp.id, inp.kind, inp.revision)
                safe_id = inp.id.replace("/", "__")
                rev_short = resolved_sha[:12]
                drive_rel = inp.drive_path or (
                    f"cache/hf/{safe_id}@{rev_short}"
                    if inp.kind == "model"
                    else f"cache/datasets/{safe_id}@{rev_short}"
                )
                ex = self.bridge.drive_exists(drive_rel)
                if ex.get("exists"):
                    state.data["stage0"]["inputs"][inp.alias] = {
                        "id": inp.id,
                        "revision_sha": resolved_sha,
                        "drive_path": drive_rel,
                        "bytes": int(ex.get("size") or 0),
                    }
                elif is_drive_backed:
                    raise RunnerError(
                        ErrorClass.NOT_FOUND,
                        f"Drive-backed input '{inp.alias}' (kind={inp.kind}) not found at '{drive_rel}'. "
                        "Upload it to Drive or verify drive_path before running.",
                        exit_code=ExitCode.NOT_FOUND,
                        retryable=False,
                        details={"alias": inp.alias, "kind": inp.kind, "id": inp.id, "drive_path": drive_rel},
                    )
                else:
                    missing_inputs.append((inp, resolved_sha, drive_rel))

            if missing_inputs:
                # Decision D1: Stage 0 CPU via `colab-operator acquire --priority CPU`
                stage0_acq_kwargs: dict[str, Any] = {
                    "session": prep_session,
                    "priority": ["CPU"],
                    "max_wait": "30m",
                    "poll": "30s",
                }
                stage0_acq_kwargs.update(self._build_acquire_sibling_kwargs(state))
                self.operator.acquire(**stage0_acq_kwargs)
                cpu_acquired = True
                self.bridge.bootstrap(prep_session)

                # S1 & P1-4: Forward local HF_TOKEN via operator's --env-file (chmod 600 on VM) if present
                hf_env: dict[str, str] = {}
                if os.environ.get("HF_TOKEN"):
                    hf_env["HF_TOKEN"] = os.environ["HF_TOKEN"]

                for inp, resolved_sha, drive_rel in missing_inputs:
                    local_dir = f"/content/prep_inputs/{inp.alias}"
                    dl_cmd = self._build_hf_download_cmd(inp.id, inp.kind, resolved_sha, local_dir)
                    job_name = f"prep-{inp.alias}"
                    self.operator.job_launch(
                        session=prep_session,
                        job=job_name,
                        cmd=dl_cmd,
                        cwd="/content",
                        env=hf_env or None,
                    )
                    wait_res = self.operator.job_wait(session=prep_session, job=job_name, poll="30s")
                    # B4: Check exit_code == 0 before pushing or marking cached!
                    _assert_job_wait_ok(wait_res, job_name)

                    # P1-5: Measure actual downloaded bytes (never hardcode 0)
                    input_bytes = self._measure_vm_dir_bytes(prep_session, local_dir)
                    self.bridge.push(prep_session, src_vm=local_dir, dest_drive_rel=drive_rel)
                    if input_bytes <= 0:
                        try:
                            ex_after = self.bridge.drive_exists(drive_rel)
                            input_bytes = int(ex_after.get("size") or 0)
                        except RunnerError as exc:
                            obs = self._obs()
                            if obs is not None:
                                obs.record_swallowed_error(
                                    "stage0.post_push_size_check",
                                    exc,
                                    fallback="bytes=0",
                                    meta={"drive_path": drive_rel},
                                )
                    state.data["stage0"]["inputs"][inp.alias] = {
                        "id": inp.id,
                        "revision_sha": resolved_sha,
                        "drive_path": drive_rel,
                        "bytes": input_bytes,
                    }

            state.data["stage0"]["status"] = "done"
            state.save()
            stage0_ok = True
        finally:
            # P2: Protect Stage 0 finally stop/usage calls from masking the original exception
            obs = self._obs()
            stop_err: Exception | None = None
            if cpu_acquired:
                try:
                    self.operator.stop(prep_session, verify=True)
                except Exception as exc:
                    stop_err = exc
                    if obs is not None:
                        obs.record_swallowed_error(
                            "stage0.finally_stop", exc, fallback="record_stop_error", meta={"session": prep_session}
                        )
            try:
                usage_end = self.operator.usage()
                ledger.append(
                    "stage0_end",
                    attempt=0,
                    session=prep_session,
                    gpu="CPU",
                    balance=usage_end.get("balance"),
                    rate_per_hr=usage_end.get("rate_per_hr"),
                    active_assignments=usage_end.get("active_assignments"),
                    own_sessions=0,
                    note=f"stop_error={stop_err}" if stop_err else "",
                )
            except Exception as usage_exc:
                if obs is not None:
                    obs.record_swallowed_error(
                        "stage0.finally_usage", usage_exc, fallback="append_ledger_without_balance"
                    )
                try:
                    ledger.append(
                        "stage0_end",
                        attempt=0,
                        session=prep_session,
                        gpu="CPU",
                        own_sessions=0,
                        note=f"usage_error={usage_exc}" + (f"; stop_error={stop_err}" if stop_err else ""),
                    )
                except Exception as led_exc:
                    if obs is not None:
                        obs.record_swallowed_error("stage0.finally_ledger_append", led_exc, fallback="ignore")
            if stage0_ok and stop_err is not None:
                raise stop_err

    def _probe_venv(self, session: str, candidate_venv: str | None) -> str | None:
        """Probe whether `<candidate_venv>/bin/python` exists on the VM (B2)."""
        if not candidate_venv:
            return None
        py_path = f"{candidate_venv.rstrip('/')}/bin/python"
        code = f"import os; print('VENV_EXISTS=' + ('1' if os.path.isfile({py_path!r}) else '0'))\n"
        try:
            res = self.operator.exec_code(session, code, timeout=30.0)
            for line in str(res.get("stdout") or "").splitlines():
                if line.strip() == "VENV_EXISTS=1":
                    return candidate_venv
        except RunnerError as exc:
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "provision.probe_venv", exc, fallback="use_system_python3", meta={"venv": candidate_venv}
                )
        return None

    def _extract_and_verify_code_snapshot(
        self,
        *,
        session: str,
        tar_filename: str,
        expected_sha256: str,
        run_id: str,
    ) -> None:
        """Verify pulled code tar SHA256 (exit 7 on mismatch), extract to /content/mlr/code, and copy to scripts/code/ (B1)."""
        remote_tar = f"{VM_MLR_ROOT}/code_snapshot/{tar_filename}"
        scripts_code_dir = f"{VM_MLR_ROOT}/out/{run_id}/scripts/code"
        code = (
            "import hashlib, os, shutil, tarfile\n"
            f"tar_path = {remote_tar!r}\n"
            f"expected = {expected_sha256!r}\n"
            f"code_dir = {VM_CODE_DIR!r}\n"
            f"scripts_code_dir = {scripts_code_dir!r}\n"
            "h = hashlib.sha256()\n"
            "with open(tar_path, 'rb') as f:\n"
            "    for chunk in iter(lambda: f.read(1024*1024), b''):\n"
            "        h.update(chunk)\n"
            "actual = h.hexdigest()\n"
            "if actual != expected:\n"
            "    print(f'CODE_SHA_MISMATCH expected={expected} actual={actual}')\n"
            "else:\n"
            "    tmp_dir = code_dir + '.new'\n"
            "    old_dir = code_dir + '.old'\n"
            "    for d in (tmp_dir, old_dir):\n"
            "        if os.path.exists(d):\n"
            "            shutil.rmtree(d)\n"
            "    os.makedirs(tmp_dir, exist_ok=True)\n"
            "    with tarfile.open(tar_path, 'r:*') as tf:\n"
            "        tf.extractall(tmp_dir)\n"
            "    for dp, dns, fns in os.walk(tmp_dir):\n"
            "        for dn in list(dns):\n"
            "            if dn == '__pycache__':\n"
            "                shutil.rmtree(os.path.join(dp, dn), ignore_errors=True)\n"
            "                dns.remove(dn)\n"
            "        for fn in fns:\n"
            "            if fn.endswith(('.pyc', '.pyo')):\n"
            "                try:\n"
            "                    os.remove(os.path.join(dp, fn))\n"
            "                except OSError:\n"
            "                    pass\n"
            "    if os.path.exists(code_dir):\n"
            "        os.rename(code_dir, old_dir)\n"
            "    os.rename(tmp_dir, code_dir)\n"
            "    if os.path.exists(old_dir):\n"
            "        shutil.rmtree(old_dir, ignore_errors=True)\n"
            "    if os.path.exists(scripts_code_dir):\n"
            "        shutil.rmtree(scripts_code_dir)\n"
            "    shutil.copytree(code_dir, scripts_code_dir)\n"
            "    print('CODE_EXTRACT_OK')\n"
        )
        res = self.operator.exec_code(session, code, timeout=120.0)
        stdout = str(res.get("stdout") or "")
        if "CODE_SHA_MISMATCH" in stdout:
            raise RunnerError(
                ErrorClass.INTEGRITY,
                f"Code snapshot SHA256 mismatch on VM: {stdout.strip()}",
                exit_code=ExitCode.INTEGRITY,
                retryable=False,
            )
        # P2: Require explicit CODE_EXTRACT_OK marker to confirm extraction completed
        if "CODE_EXTRACT_OK" not in stdout:
            raise RunnerError(
                ErrorClass.UNKNOWN,
                f"Code snapshot extraction failed (missing CODE_EXTRACT_OK): {stdout.strip()}",
                exit_code=ExitCode.UNKNOWN,
                retryable=True,
            )

    def _plan_ckpt_restore(self, state: StateStore) -> tuple[bool, list[str], int]:
        """Inspect Drive `ckpt/{run_key}` and plan selective restore (latest 1-2 ckpts + non-step files, P0-1)."""
        obs = self._obs()
        ckpt_root = f"ckpt/{state.run_key}"
        try:
            ex = self.bridge.drive_exists(ckpt_root)
        except RunnerError as exc:
            if obs is not None:
                obs.record_swallowed_error(
                    "provision.ckpt_exists", exc, fallback="skip_ckpt_restore", meta={"ckpt_root": ckpt_root}
                )
            return False, [], 0
        if not ex.get("exists"):
            return False, [], 0

        entries: list[dict[str, Any]] = []
        if hasattr(self.bridge, "drive_ls"):
            try:
                try:
                    ls_res = self.bridge.drive_ls(ckpt_root, recursive=True)
                except TypeError:
                    ls_res = self.bridge.drive_ls(ckpt_root)
                raw_entries = ls_res.get("entries") or ls_res.get("files") or ls_res.get("items") or []
                if isinstance(raw_entries, list):
                    entries = [e for e in raw_entries if isinstance(e, dict)]
            except RunnerError as exc:
                if obs is not None:
                    obs.record_swallowed_error(
                        "provision.ckpt_drive_ls", exc, fallback="pull_full_ckpt_dir", meta={"ckpt_root": ckpt_root}
                    )
                entries = []

        if entries:
            invalidations = state.data.get("invalidated_ckpts") or []
            if invalidations:
                entries = self._filter_invalidated_ckpt_entries(entries, invalidations)
            selected, ckpt_bytes = _select_ckpt_entries(entries, keep_latest=2)
            if selected:
                return True, selected, ckpt_bytes
            if invalidations:
                return False, [], 0
        # Fallback when drive_ls returns no structured file listing: pull entire ckpt/{run_key} directory
        return True, [ckpt_root], int(ex.get("size") or 0)

    @staticmethod
    def _filter_invalidated_ckpt_entries(
        entries: list[dict[str, Any]],
        invalidations: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """O3(b): Exclude rev0 checkpoints invalidated by a hot-patch while preserving rev1 ckpts & preserved *_best*."""
        kept: list[dict[str, Any]] = []
        for item in entries:
            if item.get("IsDir") or item.get("is_dir"):
                continue
            rel = str(
                item.get("Path") or item.get("path") or item.get("Name") or item.get("name") or ""
            ).strip().lstrip("/")
            if not rel:
                continue
            name = rel.rsplit("/", 1)[-1]
            is_best = _is_best_ckpt(rel)
            raw_mod = item.get("ModTime") or item.get("mod_time") or item.get("modifiedTime") or item.get("mtime")
            mod_dt: datetime | None = None
            if isinstance(raw_mod, str) and raw_mod.strip():
                try:
                    mod_dt = parse_iso_utc(raw_mod.strip())
                except ValueError:
                    mod_dt = None
            elif isinstance(raw_mod, (int, float)):
                mod_dt = datetime.fromtimestamp(float(raw_mod), tz=timezone.utc)

            excluded = False
            for inv in invalidations:
                inv_ts = inv.get("invalidated_at")
                inv_dt: datetime | None = None
                if isinstance(inv_ts, str) and inv_ts.strip():
                    try:
                        inv_dt = parse_iso_utc(inv_ts.strip())
                    except ValueError:
                        inv_dt = None
                # Any checkpoint written strictly AFTER invalidation belongs to the patched revision -> keep!
                if mod_dt is not None and inv_dt is not None and mod_dt > inv_dt:
                    continue
                p_globs = [str(g) for g in (inv.get("preserved_globs") or []) if g]
                r_globs = [str(g) for g in (inv.get("reset_globs") or []) if g]
                if is_best and p_globs and any(fnmatch.fnmatch(name, g) or fnmatch.fnmatch(rel, g) for g in p_globs):
                    continue
                if inv.get("wipe_all"):
                    excluded = True
                    break
                if r_globs and any(fnmatch.fnmatch(name, g) or fnmatch.fnmatch(rel, g) for g in r_globs):
                    excluded = True
                    break
                if not is_best and mod_dt is not None and inv_dt is not None and mod_dt <= inv_dt:
                    excluded = True
                    break
            if not excluded:
                kept.append(item)
        return kept

    def _pull_inputs_batch(
        self,
        items: list[tuple[str, dict[str, Any]]],
        *,
        session: str,
        state: StateStore,
        max_parallel: int,
        pull_workers: int,
        ctrl_delay: float,
        pulled_aliases: set[str],
        phase_label: str = "inputs",
    ) -> None:
        """Pull a batch of Drive inputs onto the VM with bounded VM-side concurrency.

        - Single-input batches or ``max_parallel <= 1`` execute via direct foreground ``bridge.pull``.
        - Multi-input batches with ``max_parallel > 1`` launch detached VM-side background jobs
          (``bridge.pull(..., background=True, tag="prov-<alias>", transfers=pull_workers)``),
          capped at ``max_parallel`` simultaneous VM processes and polled via a single
          ``bridge.jobs_list`` RPC per tick. This achieves real multi-process download concurrency
          on Colab VMs without serializing on Jupyter's single FIFO execution queue or hitting
          ``colab exec`` inactivity timeouts.
        - If a bridge returns without ``background=True`` (e.g. synchronous test fakes), the
          input is treated as synchronously completed immediately for backward compatibility.
        """
        eligible: list[tuple[str, dict[str, Any]]] = []
        seen_batch: set[str] = set()
        for alias, meta in items:
            if alias in pulled_aliases or alias in seen_batch or not meta.get("drive_path"):
                continue
            seen_batch.add(alias)
            eligible.append((alias, meta))
        if not eligible:
            return

        obs = self._obs()
        batch_t0 = self.clock_fn()
        eff_parallel = max(1, min(int(max_parallel), len(eligible)))
        completed_durations: dict[str, float] = {}

        if eff_parallel == 1:
            for alias, meta in eligible:
                t0 = self.clock_fn()
                _retry_control(
                    lambda m=meta, a=alias: self.bridge.pull(
                        session,
                        src_drive_rel=m["drive_path"],
                        dest_vm=f"{VM_MLR_ROOT}/inputs/{a}",
                        transfers=pull_workers,
                    ),
                    label=f"provision.pull_input({alias})",
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
                pulled_aliases.add(alias)
                completed_durations[alias] = max(0.0, self.clock_fn() - t0)
            total_s = max(0.0, self.clock_fn() - batch_t0)
            if obs is not None:
                obs.log_info(
                    f"[PROVISIONING] pulled {len(eligible)} {phase_label} input(s) serially in {total_s:.1f}s "
                    f"(workers={pull_workers}): "
                    + ", ".join(f"{a}={d:.1f}s" for a, d in completed_durations.items())
                )
            return

        # LPT (Longest Processing Time first) scheduling using known Stage 0 Drive byte sizes;
        # clamp negative Drive folder sizes (-1 from rclone --stat) to 0 so unknown sizes preserve plan.toml order.
        ordered = sorted(eligible, key=lambda kv: -max(0, int(kv[1].get("bytes") or 0)))
        pending: list[_ProvPullTask] = [
            _ProvPullTask(alias=alias, meta=meta, tag=f"prov-{alias}")
            for alias, meta in ordered
        ]
        in_flight: dict[str, _ProvPullTask] = {}
        failed: list[tuple[str, RunnerError]] = []
        abort_sentinel = self._run_dir(state.run_key) / "ABORT"
        poll_s = min(max(self.poll_interval_s, 0.0), 5.0) if self.poll_interval_s > 0 else 0.0
        report_every_s = max(5.0, min(float(self.report_every_s), 60.0)) if self.poll_interval_s > 0 else 0.0
        last_report_mono = batch_t0
        per_input_timeout_s = max(0.0, float(self.pull_input_timeout_s))

        def _effective_input_timeout_s(meta: dict[str, Any]) -> float:
            if per_input_timeout_s <= 0.0:
                return 0.0
            if per_input_timeout_s < 1800.0:
                return per_input_timeout_s
            expected_bytes = max(0, int(meta.get("bytes") or 0))
            if expected_bytes <= 0:
                return per_input_timeout_s
            # #484 P2: scale timeout with known Drive bytes assuming conservative 10 MB/s * 1.5 headroom
            scaled_s = (expected_bytes / (10.0 * 1024.0 * 1024.0)) * 1.5
            return max(per_input_timeout_s, scaled_s)

        def _verify_pulled_input_bytes(alias: str, meta: dict[str, Any]) -> None:
            expected_bytes = max(0, int(meta.get("bytes") or 0))
            if expected_bytes <= 0 or not hasattr(self.operator, "exec_code"):
                return
            dest_vm = f"{VM_MLR_ROOT}/inputs/{alias}"
            probe_code = (
                "import pathlib\n"
                f"p = pathlib.Path({dest_vm!r})\n"
                "if p.is_file():\n"
                "    tot = p.stat().st_size\n"
                "elif p.is_dir():\n"
                "    tot = sum(f.stat().st_size for f in p.rglob('*') if f.is_file())\n"
                "else:\n"
                "    tot = -1\n"
                "print(f'MLR_PULL_BYTES={tot}')\n"
            )
            try:
                res = self.operator.exec_code(session, probe_code, timeout=60.0)
            except RunnerError as exc:
                if is_session_lost_error(exc):
                    raise
                if obs is not None:
                    obs.record_swallowed_error(
                        "provision.verify_pull_bytes",
                        exc,
                        fallback="skip_size_verify",
                        meta={"alias": alias},
                    )
                return
            stdout = str((res or {}).get("stdout") or "")
            actual_bytes: int | None = None
            for line in stdout.splitlines():
                if line.startswith("MLR_PULL_BYTES="):
                    try:
                        actual_bytes = int(line.split("=", 1)[1].strip())
                    except ValueError:
                        actual_bytes = None
                    break
            if actual_bytes is None:
                return
            if actual_bytes < expected_bytes:
                raise RunnerError(
                    ErrorClass.INTEGRITY,
                    f"Pulled input '{alias}' size mismatch on VM ({dest_vm}): "
                    f"got {actual_bytes} bytes < expected {expected_bytes} bytes",
                    exit_code=ExitCode.INTEGRITY,
                    retryable=False,
                    details={
                        "alias": alias,
                        "dest_vm": dest_vm,
                        "actual_bytes": actual_bytes,
                        "expected_bytes": expected_bytes,
                    },
                )

        def _stop_in_flight(reason: str) -> None:
            for active_tag in list(in_flight.keys()):
                try:
                    self.bridge.jobs_stop(session, tag=active_tag, grace=15)
                except Exception as stop_exc:
                    if obs is not None:
                        obs.record_swallowed_error(
                            "provision.pull_jobs_stop",
                            stop_exc,
                            fallback="continue_cleanup",
                            meta={"tag": active_tag, "reason": reason},
                        )

        def _schedule_retry_or_fail(task: _ProvPullTask, err: RunnerError, now_mono: float) -> None:
            if err.retryable and task.attempts < task.max_attempts:
                delay = min(60.0, ctrl_delay * (2 ** (task.attempts - 1))) if ctrl_delay > 0 else 0.0
                if obs is not None:
                    obs.record_retry(
                        label=f"provision.pull_input({task.alias})",
                        attempt=task.attempts,
                        max_attempts=task.max_attempts,
                        delay_s=delay,
                        exc=err,
                    )
                if self.status_callback:
                    self.status_callback(
                        f"[mlr] WARNING: background pull '{task.alias}' failed "
                        f"(attempt {task.attempts}/{task.max_attempts}): {err.message}; retrying in {delay:.0f}s"
                    )
                task.ready_at = now_mono + delay
                pending.append(task)
            else:
                if obs is not None:
                    det = err.details if isinstance(err.details, dict) else {}
                    tail = str(det.get("log_tail") or "")
                    if tail:
                        obs.record_step_tail(
                            step_id=f"provision.pull.{task.alias}",
                            job_name=task.tag,
                            exit_code=det.get("exit_code") if isinstance(det.get("exit_code"), int) else None,
                            tail=tail,
                            reason=err.message,
                        )
                    else:
                        obs.log_warn(f"[PROVISIONING] pull failed for '{task.alias}': {err.message}")
                failed.append((task.alias, err))

        while pending or in_flight:
            if abort_sentinel.exists():
                _stop_in_flight("abort_sentinel")
                raise RunnerError(
                    ErrorClass.GUARDRAIL,
                    "aborted via cooperative ABORT sentinel during PROVISIONING input pull",
                    exit_code=ExitCode.GUARDRAIL,
                    retryable=False,
                    details={"aborted": True, "succeeded_inputs": sorted(pulled_aliases)},
                )

            now = self.clock_fn()
            # 1. Fill concurrency slots up to eff_parallel with ready queued tasks
            while len(in_flight) < eff_parallel and pending and not failed:
                ready_idx = next((i for i, t in enumerate(pending) if t.ready_at <= now), None)
                if ready_idx is None:
                    break
                task = pending.pop(ready_idx)
                task.attempts += 1
                task.started_at = self.clock_fn()
                task.missing_polls = 0
                try:
                    launch_res = _retry_control(
                        lambda m=task.meta, a=task.alias, t=task.tag: self.bridge.pull(
                            session,
                            src_drive_rel=m["drive_path"],
                            dest_vm=f"{VM_MLR_ROOT}/inputs/{a}",
                            background=True,
                            tag=t,
                            transfers=pull_workers,
                        ),
                        label=f"provision.pull_input({task.alias})",
                        max_attempts=3,
                        base_delay_s=ctrl_delay,
                        sleep_fn=self.sleep_fn,
                        status_callback=self.status_callback,
                    )
                except RunnerError as exc:
                    failed.append((task.alias, exc))
                    break

                if isinstance(launch_res, dict) and launch_res.get("background") is True:
                    eff_tag = str(launch_res.get("tag") or task.tag)
                    task.tag = eff_tag
                    in_flight[eff_tag] = task
                    if obs is not None:
                        obs.log_info(
                            f"[PROVISIONING] started parallel pull tag={eff_tag} alias={task.alias} "
                            f"(attempt {task.attempts}/{task.max_attempts}, workers={pull_workers}, "
                            f"active={len(in_flight)}/{eff_parallel})"
                        )
                else:
                    # Synchronous bridge (e.g. legacy mock bridge) completed pull inline
                    pulled_aliases.add(task.alias)
                    completed_durations[task.alias] = max(0.0, self.clock_fn() - task.started_at)

            if failed:
                if not any(is_session_lost_error(err) for _, err in failed):
                    _stop_in_flight("pull_launch_failed")
                raise _aggregate_pull_errors(failed, pulled_aliases)

            if not in_flight:
                if not pending:
                    break
                next_ready_in = max(0.0, min(t.ready_at for t in pending) - self.clock_fn())
                wait_s = min(poll_s if poll_s > 0 else 5.0, next_ready_in) if next_ready_in > 0 else 0.0
                self.sleep_fn(wait_s)
                continue

            # 2. Poll all active background pull jobs in ONE single jobs_list RPC
            try:
                jobs_info = _retry_control(
                    lambda: self.bridge.jobs_list(session),
                    label="provision.pull_jobs_list",
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
            except RunnerError as exc:
                if not is_session_lost_error(exc):
                    _stop_in_flight("jobs_list_failed")
                raise

            jobs_by_tag = {
                str(j.get("tag")): j
                for j in (jobs_info.get("jobs") or [])
                if isinstance(j, dict) and j.get("tag")
            }
            now = self.clock_fn()
            for active_tag, task in list(in_flight.items()):
                jinfo = jobs_by_tag.get(active_tag)
                jstate = str(jinfo.get("state") or "missing").lower() if jinfo else "missing"

                if jstate == "done":
                    in_flight.pop(active_tag, None)
                    try:
                        _verify_pulled_input_bytes(task.alias, task.meta)
                    except RunnerError as verify_exc:
                        failed.append((task.alias, verify_exc))
                        continue
                    pulled_aliases.add(task.alias)
                    dur = max(0.0, now - task.started_at)
                    completed_durations[task.alias] = dur
                    if obs is not None:
                        obs.log_info(
                            f"[PROVISIONING] completed parallel pull alias={task.alias} "
                            f"tag={active_tag} in {dur:.1f}s ({len(completed_durations)}/{len(eligible)})"
                        )
                    if self.status_callback:
                        self.status_callback(
                            f"[mlr] PROVISIONING input '{task.alias}' pulled in {dur:.1f}s "
                            f"({len(completed_durations)}/{len(eligible)})"
                        )
                elif jstate in ("running", "paused"):
                    task.missing_polls = 0
                    elapsed = max(0.0, now - task.started_at)
                    task_timeout_s = _effective_input_timeout_s(task.meta)
                    if task_timeout_s > 0 and elapsed >= task_timeout_s:
                        try:
                            self.bridge.jobs_stop(session, tag=active_tag, grace=15)
                        except Exception as stop_exc:
                            if obs is not None:
                                obs.record_swallowed_error(
                                    "provision.pull_timeout_stop",
                                    stop_exc,
                                    fallback="continue_timeout_retry",
                                    meta={"tag": active_tag, "alias": task.alias},
                                )
                        in_flight.pop(active_tag, None)
                        timeout_err = RunnerError(
                            ErrorClass.TRANSIENT,
                            f"Background pull for input '{task.alias}' (tag={active_tag}) "
                            f"timed out after {elapsed:.0f}s (limit={task_timeout_s:.0f}s).",
                            exit_code=ExitCode.WAIT_TIMEOUT,
                            retryable=True,
                            details={"alias": task.alias, "tag": active_tag, "timed_out": True},
                        )
                        _schedule_retry_or_fail(task, timeout_err, now)
                elif jstate == "missing":
                    task.missing_polls += 1
                    if task.missing_polls <= 1:
                        continue
                    in_flight.pop(active_tag, None)
                    miss_err = _classify_bg_pull_failure(task.alias, active_tag, "missing", None, "")
                    _schedule_retry_or_fail(task, miss_err, now)
                else:
                    in_flight.pop(active_tag, None)
                    rc_val = jinfo.get("exit_code") if jinfo else None
                    rc = int(rc_val) if isinstance(rc_val, int) else None
                    tail = str(jinfo.get("log_tail") or "") if jinfo else ""
                    pull_err = _classify_bg_pull_failure(task.alias, active_tag, jstate, rc, tail)
                    _schedule_retry_or_fail(task, pull_err, now)

            if failed:
                if not any(is_session_lost_error(err) for _, err in failed):
                    _stop_in_flight("pull_failed")
                raise _aggregate_pull_errors(failed, pulled_aliases)

            # 3. If a slot is free and a pending task is ready now, immediately loop to refill
            now = self.clock_fn()
            can_launch_now = len(in_flight) < eff_parallel and any(t.ready_at <= now for t in pending)
            if in_flight and not can_launch_now:
                if self.status_callback and report_every_s > 0 and (now - last_report_mono) >= report_every_s:
                    active_names = ", ".join(t.alias for t in in_flight.values())
                    self.status_callback(
                        f"[mlr] PROVISIONING parallel pulls: {len(completed_durations)}/{len(eligible)} done, "
                        f"{len(in_flight)} active ({active_names}), {len(pending)} queued"
                    )
                    last_report_mono = now
                sleep_dt = poll_s if (now - batch_t0) < 60.0 else (min(max(self.poll_interval_s, 0.0), 10.0) if self.poll_interval_s > 0 else 0.0)
                if len(in_flight) < eff_parallel and pending:
                    next_ready_in = max(0.0, min(t.ready_at for t in pending) - now)
                    if next_ready_in > 0:
                        sleep_dt = min(sleep_dt, next_ready_in) if sleep_dt > 0 else next_ready_in
                self.sleep_fn(sleep_dt)

        total_s = max(0.0, self.clock_fn() - batch_t0)
        summary_msg = (
            f"[mlr] PROVISIONING pulled {len(eligible)} {phase_label} input(s) in {total_s:.1f}s "
            f"(max_parallel={eff_parallel}, workers={pull_workers}): "
            + ", ".join(f"{a}={d:.1f}s" for a, d in completed_durations.items())
        )
        if obs is not None:
            obs.log_info(summary_msg)
        if self.status_callback:
            self.status_callback(summary_msg)

    def _write_vm_input_meta(
        self,
        session: str,
        stage0_inputs: dict[str, Any],
        pulled_aliases: set[str],
    ) -> None:
        """Best-effort write of `/content/mlr/inputs/.mlr_input_meta.json` for content-verified VM reuse."""
        if not pulled_aliases or not hasattr(self.operator, "exec_code"):
            return
        subset = {
            a: stage0_inputs[a]
            for a in sorted(pulled_aliases)
            if a in stage0_inputs and isinstance(stage0_inputs[a], dict) and stage0_inputs[a].get("drive_path")
        }
        if not subset:
            return
        try:
            self.operator.exec_code(session, build_write_input_meta_script(subset), timeout=30.0)
        except RunnerError as exc:
            if is_session_lost_error(exc):
                raise
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "provision.write_input_meta",
                    exc,
                    fallback="continue_without_input_meta",
                    meta={"aliases": sorted(subset.keys())},
                )

    def _probe_reused_vm_inputs(
        self,
        session: str,
        stage0_inputs: dict[str, Any],
        *,
        prune_unused: bool = False,
    ) -> tuple[set[str], dict[str, str]]:
        """Probe `/content/mlr/inputs/.mlr_input_meta.json` on a reused VM (fail-closed -> all miss on error)."""
        if not stage0_inputs:
            return set(), {}
        script = build_verify_reused_inputs_script(stage0_inputs, prune_unused=prune_unused)
        res = self.operator.exec_code(session, script, timeout=60.0)
        stdout = str((res or {}).get("stdout") or "")
        for line in reversed(stdout.splitlines()):
            if line.startswith("MLR_INPUT_META_RESULT="):
                try:
                    parsed = json.loads(line.split("=", 1)[1])
                    hits = {str(a) for a in (parsed.get("hits") or []) if str(a) in stage0_inputs}
                    misses = {
                        str(k): str(v)
                        for k, v in (parsed.get("misses") or {}).items()
                        if str(k) in stage0_inputs
                    }
                    return hits, misses
                except (ValueError, TypeError, json.JSONDecodeError):
                    break
        return set(), {a: "probe_sentinel_missing" for a in stage0_inputs}

    def _clean_vm_for_handoff(
        self,
        *,
        session: str,
        gpu: str,
        run_id: str,
        executor: StepExecutor,
    ) -> None:
        """Stop watchers, verify GPU cleanliness (Gate 6), and wipe ckpt/jobs/old-out before VM handoff."""
        executor.stop_all_watchers_and_jobs(session)
        self._ensure_gpu_clean_on_vm(session, gpu)
        script = build_handoff_clean_script(
            ckpt_dir=VM_CKPT_DIR,
            jobs_dir=VM_JOBS_DIR,
            out_dir=f"{VM_MLR_ROOT}/out/{run_id}",
            smoke_dir=f"{VM_MLR_ROOT}/smoke/{run_id}",
            mlr_root=VM_MLR_ROOT,
        )
        res = self.operator.exec_code(session, script, timeout=60.0)
        stdout = str((res or {}).get("stdout") or "")
        if "HANDOFF_CLEAN_OK" not in stdout:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Handoff refused: VM sanitization failed ({stdout.strip() or 'missing HANDOFF_CLEAN_OK'}).",
                exit_code=ExitCode.GUARDRAIL,
                retryable=False,
                details={"gate": "handoff_clean", "stdout": stdout.strip()},
            )

    def _provision_vm(
        self,
        plan: ExperimentPlan,
        state: StateStore,
        session: str,
        gpu: str,
        run_id: str,
        *,
        active_attempt: int = 1,
        is_resume: bool = False,
        reused_vm: bool = False,
        executor: StepExecutor | None = None,
        ledger: CULedger | None = None,
        attempt_started_iso: str | None = None,
        attempt_start_mono: float | None = None,
        cu_before: float | None = None,
        vm_born_at_iso: str | None = None,
    ) -> tuple[dict[str, Any], str | None, bool]:
        """Stage 1 PROVISIONING: bootstrap, check disk (incl. ckpt), unpack env, pull code, install reqs, restore ckpt, pull inputs, upload mlr_step.py."""
        self._maybe_fault("PROVISIONING")
        prov_start_mono = self.clock_fn()
        ctrl_delay = 5.0 if self.poll_interval_s > 0 else 0.0
        _retry_control(
            lambda: self.bridge.bootstrap(session),
            label="provision.bootstrap",
            max_attempts=3,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )

        # P0-1: Check Drive ckpt/{run_key} when attempt > 1 or resume, and include ckpt bytes in disk check
        ckpt_should_restore = False
        ckpt_selected: list[str] = []
        ckpt_bytes = 0
        if active_attempt > 1 or is_resume:
            ckpt_should_restore, ckpt_selected, ckpt_bytes = self._plan_ckpt_restore(state)

        stage0_inputs: dict[str, Any] = state.data.get("stage0", {}).get("inputs") or {}
        reused_hits: set[str] = set()
        reused_misses: dict[str, str] = {}
        if not reused_vm:
            # Clear any stale reused_input_hits from an earlier attempt (e.g. Attempt 1 reused VM -> Attempt 2 fresh VM)
            ho_existing = state.data.get("handoff")
            if isinstance(ho_existing, dict) and (
                ho_existing.get("reused_input_hits") or ho_existing.get("reused_input_misses")
            ):
                ho_existing["reused_input_hits"] = []
                ho_existing["reused_input_misses"] = {}
                state.save()
        elif stage0_inputs:
            reused_hits, reused_misses = self._probe_reused_vm_inputs(session, stage0_inputs, prune_unused=False)
            obs_p = self._obs()
            msg = (
                f"[mlr] PROVISIONING (reused VM {session}): input cache hits={sorted(reused_hits)} "
                f"misses={reused_misses}"
            )
            if obs_p is not None:
                obs_p.log_info(msg)
            if self.status_callback:
                self.status_callback(msg)
            ho_state = state.data.setdefault("handoff", {})
            if isinstance(ho_state, dict):
                ho_state["reused_input_hits"] = sorted(reused_hits)
                ho_state["reused_input_misses"] = dict(reused_misses)
                state.save()

        vm_info = _retry_control(
            lambda: self.bridge.vm_info(session),
            label="provision.vm_info",
            max_attempts=3,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        disk_free = int(vm_info.get("disk_free") or 0)
        total_input_bytes = sum(
            int(v.get("bytes") or 0)
            for a, v in stage0_inputs.items()
            if a not in reused_hits
        )
        total_needed_bytes = total_input_bytes + ckpt_bytes
        if reused_vm and total_needed_bytes > 0 and disk_free < int(total_needed_bytes * 1.15):
            # Reclaim disk from unreferenced aliases left by donor run before failing disk check
            reused_hits, reused_misses = self._probe_reused_vm_inputs(session, stage0_inputs, prune_unused=True)
            ho_state = state.data.setdefault("handoff", {})
            if isinstance(ho_state, dict):
                ho_state["reused_input_hits"] = sorted(reused_hits)
                ho_state["reused_input_misses"] = dict(reused_misses)
                state.save()
            vm_info = _retry_control(
                lambda: self.bridge.vm_info(session),
                label="provision.vm_info_after_prune",
                max_attempts=3,
                base_delay_s=ctrl_delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )
            disk_free = int(vm_info.get("disk_free") or 0)
            total_input_bytes = sum(
                int(v.get("bytes") or 0)
                for a, v in stage0_inputs.items()
                if a not in reused_hits
            )
            total_needed_bytes = total_input_bytes + ckpt_bytes

        if total_needed_bytes > 0 and disk_free < int(total_needed_bytes * 1.15):
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Insufficient VM disk space: free={disk_free} < required={int(total_needed_bytes * 1.15)} "
                f"(inputs={total_input_bytes}, ckpt={ckpt_bytes})",
                exit_code=ExitCode.GUARDRAIL,
                retryable=False,
            )

        python_mismatch = False
        effective_venv: str | None = None
        unpacked_fresh = False
        if plan.env_snapshot:
            candidate_venv = plan.venv_path or "/content/.venv"
            if reused_vm and self._probe_venv(session, candidate_venv):
                effective_venv = candidate_venv
            else:
                unpack_res = _retry_control(
                    lambda: self.bridge.unpack(session, name=plan.env_snapshot, verify=True, force=True),
                    label=f"provision.unpack({plan.env_snapshot})",
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
                python_mismatch = bool(unpack_res.get("python_mismatch"))
                effective_venv = candidate_venv
                unpacked_fresh = True
        elif plan.venv_path:
            # B2: Only use venv_path if it actually exists on the VM
            effective_venv = self._probe_venv(session, plan.venv_path)

        # B1: Pull code snapshot, verify SHA256, extract to /content/mlr/code & copy to out/<run_id>/scripts/code/
        code_snap = state.data.get("stage0", {}).get("code_snapshot") or {}
        if code_snap.get("drive_path"):
            _retry_control(
                lambda: self.bridge.pull(
                    session,
                    src_drive_rel=code_snap["drive_path"],
                    dest_vm=f"{VM_MLR_ROOT}/code_snapshot",
                ),
                label="provision.pull_code",
                max_attempts=3,
                base_delay_s=ctrl_delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )
            tar_name = Path(code_snap["drive_path"]).name
            self._extract_and_verify_code_snapshot(
                session=session,
                tar_filename=tar_name,
                expected_sha256=str(code_snap.get("sha256") or ""),
                run_id=run_id,
            )

        # S2 & P1: Install requirements_file on python_mismatch OR when no env_snapshot is configured
        # On a reused VM with strictly verified identical requirements_file + sha256, skip redundant pip install
        # unless env_snapshot had to be unpacked fresh with python_mismatch.
        need_pip_install = bool(plan.requirements_file) and (
            (not reused_vm and (python_mismatch or not plan.env_snapshot))
            or (reused_vm and unpacked_fresh and python_mismatch)
        )
        if need_pip_install and plan.requirements_file:
            pip_bin = f"{effective_venv.rstrip('/')}/bin/pip" if effective_venv else "pip3"
            req_path = f"{VM_CODE_DIR}/{plan.requirements_file}"
            install_cmd = f"{shlex.quote(pip_bin)} install -r {shlex.quote(req_path)}"
            self.operator.job_launch(
                session=session,
                job="install-requirements",
                cmd=install_cmd,
                cwd=VM_CODE_DIR,
                base_dir=VM_JOBS_DIR,
            )
            wait_res = self.operator.job_wait(
                session=session,
                job="install-requirements",
                poll="30s",
                max_wait="30m",
                base_dir=VM_JOBS_DIR,
            )
            _assert_job_wait_ok(wait_res, "install-requirements")

        # Gate 3 baseline: capture pip freeze SHA256 for rev 0 / active revision (best-effort)
        pip_sha = self._capture_pip_freeze_sha256(session, effective_venv)
        if pip_sha:
            state.data.setdefault("env", {})["pip_freeze_sha256"] = pip_sha
            revs = state.data.get("code_revisions")
            if isinstance(revs, list) and revs and not revs[-1].get("pip_freeze_sha256"):
                revs[-1]["pip_freeze_sha256"] = pip_sha
            state.save()

        # P0-1: Restore checkpoints + non-step files (e.g. tokenizer/) from Drive ckpt/{run_key} with MD5 checksum
        ckpt_restored = False
        if ckpt_should_restore and ckpt_selected:
            ckpt_root = f"ckpt/{state.run_key}"
            if ckpt_selected == [ckpt_root]:
                _retry_control(
                    lambda: self.bridge.pull(
                        session,
                        src_drive_rel=ckpt_root,
                        dest_vm=VM_CKPT_DIR,
                        checksum=True,
                        transfers=plan.pull_workers,
                    ),
                    label="provision.pull_ckpt_dir",
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
                invalidations = state.data.get("invalidated_ckpts") or []
                if invalidations:
                    try:
                        self.operator.exec_code(
                            session,
                            build_prune_invalidated_ckpts_script(ckpt_dir=VM_CKPT_DIR, invalidations=invalidations),
                            timeout=60.0,
                        )
                    except RunnerError as exc:
                        obs = self._obs()
                        if obs is not None:
                            obs.record_swallowed_error(
                                "provision.prune_invalidated_ckpts", exc, fallback="continue_with_pulled_ckpts"
                            )
            else:
                for rel in ckpt_selected:
                    src_rel = rel if rel.startswith("ckpt/") else f"{ckpt_root}/{rel}"
                    sub_rel = src_rel[len(ckpt_root) :].lstrip("/")
                    # CRITICAL-1: bridge.pull always mkdir -p's dest_vm, so for single files pass parent dir!
                    dest_target = f"{VM_CKPT_DIR}/{sub_rel}" if sub_rel else VM_CKPT_DIR
                    dest_parent = posixpath.dirname(dest_target) if sub_rel else VM_CKPT_DIR
                    _retry_control(
                        lambda s=src_rel, d=dest_parent: self.bridge.pull(
                            session,
                            src_drive_rel=s,
                            dest_vm=d,
                            checksum=True,
                        ),
                        label=f"provision.pull_ckpt({sub_rel})",
                        max_attempts=3,
                        base_delay_s=ctrl_delay,
                        sleep_fn=self.sleep_fn,
                        status_callback=self.status_callback,
                    )
            ckpt_restored = True

        # Pull inputs. Step A: when [smoke].vm_cmd is configured, pull only the small smoke inputs first,
        # run the VM smoke, and pull the remaining (large) inputs only after the smoke passed.
        # Multi-input batches use bounded VM-side background pull jobs (`max_parallel_inputs`, default 3)
        # so downloads execute truly concurrently on the VM without blocking Colab's single FIFO Jupyter kernel.
        prefetched_aliases = {a for s in plan.steps for a in s.prefetch}
        smoke_spec = plan.smoke if (plan.smoke is not None and plan.smoke.vm_cmd) else None
        pulled_aliases: set[str] = set(reused_hits)

        if smoke_spec is not None:
            smoke_items = [
                (alias, stage0_inputs.get(alias) or {})
                for alias in smoke_spec.vm_inputs
            ]
            self._pull_inputs_batch(
                smoke_items,
                session=session,
                state=state,
                max_parallel=plan.max_parallel_inputs,
                pull_workers=plan.pull_workers,
                ctrl_delay=ctrl_delay,
                pulled_aliases=pulled_aliases,
                phase_label="smoke",
            )
            while True:
                try:
                    self._run_vm_smoke(
                        plan, state, session, run_id, effective_venv, pulled_aliases=set(pulled_aliases)
                    )
                    break
                except RunnerError as exc:
                    det = exc.details if isinstance(exc.details, dict) else {}
                    if not (
                        exc.error_class == ErrorClass.GUARDRAIL
                        and det.get("mode") == "vm"
                        and executor is not None
                        and ledger is not None
                    ):
                        raise
                    hold_status, hold_info = self._enter_and_wait_hold(
                        plan=plan,
                        state=state,
                        ledger=ledger,
                        executor=executor,
                        session=session,
                        gpu=gpu,
                        run_id=run_id,
                        attempt_num=active_attempt,
                        attempt_started_iso=attempt_started_iso or utc_now_iso(),
                        attempt_start_mono=attempt_start_mono if attempt_start_mono is not None else prov_start_mono,
                        cu_before=cu_before,
                        vm_born_at_iso=vm_born_at_iso,
                        provisioning_s=max(0.0, self.clock_fn() - prov_start_mono),
                        trigger="vm_smoke",
                        failed_step_id=None,
                        failed_job_name=VM_SMOKE_JOB,
                        failure_exit_code=det.get("exit_code") if isinstance(det.get("exit_code"), int) else 1,
                        failure_tail=str(det.get("tail") or ""),
                        fail_reason=exc.message,
                        effective_venv=effective_venv,
                        resume_state=RunState.PROVISIONING,
                    )
                    if hold_status == "patched":
                        continue
                    if hold_status == "preempted":
                        # O4: Do not re-acquire unpatched buggy code after session loss during HOLDING
                        raise RunnerError(
                            ErrorClass.GUARDRAIL,
                            "Session lost during VM smoke HOLDING before patch was applied; stopping to avoid repeating unpatched failure.",
                            exit_code=ExitCode.GUARDRAIL,
                            retryable=False,
                            details={**det, "hold_outcome": "preempted_unpatched"},
                        ) from exc
                    if hold_status == "rotate":
                        raise RunnerError(
                            ErrorClass.GUARDRAIL,
                            "24h session rotation triggered during VM smoke HOLDING before patch was applied.",
                            exit_code=ExitCode.GUARDRAIL,
                            retryable=False,
                            details={**det, "hold_outcome": "rotate"},
                        ) from exc
                    if hold_status in ("aborted", "budget_tripped"):
                        raise RunnerError(
                            ErrorClass.BUDGET if hold_status == "budget_tripped" else ErrorClass.GUARDRAIL,
                            f"VM smoke hold ended ({hold_status})",
                            exit_code=ExitCode.BUDGET if hold_status == "budget_tripped" else ExitCode.GUARDRAIL,
                            retryable=False,
                            details={**det, "hold_outcome": hold_status},
                        ) from exc
                    raise

        remaining_items = [
            (alias, meta)
            for alias, meta in stage0_inputs.items()
            if alias not in pulled_aliases and alias not in prefetched_aliases and meta.get("drive_path")
        ]
        self._pull_inputs_batch(
            remaining_items,
            session=session,
            state=state,
            max_parallel=plan.max_parallel_inputs,
            pull_workers=plan.pull_workers,
            ctrl_delay=ctrl_delay,
            pulled_aliases=pulled_aliases,
            phase_label="stage1",
        )
        # Persist content metadata `(drive_path, revision_sha, bytes)` on VM for newly pulled inputs
        newly_pulled = pulled_aliases - reused_hits
        if newly_pulled:
            self._write_vm_input_meta(session, stage0_inputs, newly_pulled)

        # Upload mlr_step.py + scripts/plan.toml + scripts/commands.sh (batched into 1 exec -f when supported)
        step_script_src = REMOTE_MLR_STEP_PATH.read_text(encoding="utf-8")
        commands_lines = ["#!/usr/bin/env bash", "set -euo pipefail"]
        for st in plan.steps:
            commands_lines.append(f"# step: {st.id} (kind={st.kind}, io={st.io})")
            commands_lines.append(redact_text_secrets(st.cmd, st.env))
        commands_sh = "\n".join(commands_lines) + "\n"

        batch_files = [
            (VM_STEP_SCRIPT, step_script_src, 0o755),
            (f"{VM_MLR_ROOT}/out/{run_id}/scripts/plan.toml", plan.raw_toml or "", 0o644),
            (f"{VM_MLR_ROOT}/out/{run_id}/scripts/commands.sh", commands_sh, 0o755),
        ]
        # #461 P0 #1: Re-upload historical hot_patch_<n>.diff files onto new VMs (after preemption/re-acquire)
        run_dir = self._run_dir(state.run_key)
        for rev in state.data.get("code_revisions") or []:
            diff_rel = rev.get("diff_path")
            if not diff_rel:
                continue
            diff_name = Path(str(diff_rel)).name
            diff_text: str | None = None
            local_diff = run_dir / diff_name
            if local_diff.is_file():
                try:
                    diff_text = local_diff.read_text(encoding="utf-8")
                except OSError:
                    diff_text = None
            if diff_text is None and rev.get("diff_drive_path"):
                try:
                    cat_res = self.bridge.drive_cat(str(rev["diff_drive_path"]))
                    diff_text = str(cat_res.get("content") or "")
                except RunnerError:
                    diff_text = None
            if diff_text is not None:
                batch_files.append((f"{VM_MLR_ROOT}/out/{run_id}/{diff_rel}", diff_text, 0o644))
        if hasattr(self.operator, "upload_text_files"):
            _retry_control(
                lambda: self.operator.upload_text_files(session, batch_files),
                label="provision.upload_scripts_batch",
                max_attempts=3,
                base_delay_s=ctrl_delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )
        else:
            for remote_path, content, mode in batch_files:
                lbl = f"provision.upload({Path(remote_path).name})"
                _retry_control(
                    lambda rp=remote_path, c=content, m=mode: self.operator.upload_text_file(
                        session, rp, c, mode=m
                    ),
                    label=lbl,
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
        return vm_info, effective_venv, ckpt_restored

    def _preflight_local_smoke(
        self,
        plan: ExperimentPlan,
        state: StateStore,
        ledger: CULedger,
        *,
        skip: bool = False,
    ) -> dict[str, Any] | None:
        """Step A: run `[smoke].local_cmd` on the host during PREFLIGHT (0 CU); raise GUARDRAIL on failure."""
        if plan.smoke is None or not plan.smoke.local_cmd:
            return None
        obs = self._obs()
        smoke_state = state.data.setdefault("smoke", {})
        if skip:
            smoke_state["local"] = {"skipped": True, "at": utc_now_iso()}
            state.save()
            ledger.append("smoke", attempt=0, note="local smoke skipped via --skip-local-smoke")
            if obs is not None:
                obs.log_warn("local smoke skipped via --skip-local-smoke")
            return None
        cwd = Path(getattr(self.git, "repo_dir", None) or Path.cwd())
        if self.status_callback:
            self.status_callback(
                f"[mlr] PREFLIGHT: running local smoke (cap {plan.smoke.local_timeout_min:g} min, 0 CU) in {cwd}"
            )
        try:
            res = run_local_smoke(
                plan.smoke.local_cmd,
                cwd=cwd,
                timeout_min=plan.smoke.local_timeout_min,
                runner=self.local_smoke_runner,
                clock_fn=self.clock_fn,
            )
        except RunnerError as exc:
            det = exc.details or {}
            smoke_state["local"] = {
                "ok": False,
                "at": utc_now_iso(),
                "exit_code": det.get("exit_code"),
                "timed_out": det.get("timed_out"),
                "duration_s": det.get("duration_s"),
                "signature": det.get("signature"),
                "exception": det.get("exception"),
            }
            state.save()
            ledger.append("smoke", attempt=0, note=f"local smoke FAILED: {exc.message}")
            if obs is not None:
                obs.record_step_tail(
                    step_id="smoke.local",
                    job_name="smoke.local",
                    exit_code=det.get("exit_code") if isinstance(det.get("exit_code"), int) else None,
                    tail=str(det.get("tail") or ""),
                    reason=exc.message,
                )
            raise
        smoke_state["local"] = {"ok": True, "at": utc_now_iso(), "duration_s": res.get("duration_s")}
        state.save()
        ledger.append("smoke", attempt=0, note=f"local smoke passed in {res.get('duration_s')}s")
        if obs is not None:
            obs.log_info(f"local smoke passed in {res.get('duration_s')}s")
        return res

    def _run_vm_smoke(
        self,
        plan: ExperimentPlan,
        state: StateStore,
        session: str,
        run_id: str,
        effective_venv: str | None,
        *,
        pulled_aliases: set[str] | None = None,
    ) -> dict[str, Any]:
        """Step A: run `[smoke].vm_cmd` on the VM before pulling large inputs; raise GUARDRAIL on failure."""
        spec = plan.smoke
        assert spec is not None and spec.vm_cmd
        obs = self._obs()
        # #461 P1 #5b: Only expose inputs that have actually been pulled onto the VM before smoke!
        allowed_aliases = pulled_aliases if pulled_aliases is not None else set(spec.vm_inputs)
        inputs_map = {
            inp.alias: f"{VM_MLR_ROOT}/inputs/{inp.alias}"
            for inp in plan.inputs
            if inp.alias in allowed_aliases
        }
        code_revs = state.data.get("code_revisions")
        cur_code_rev = str(max(0, len(code_revs) - 1)) if isinstance(code_revs, list) and code_revs else "0"
        out_dir = f"{VM_MLR_ROOT}/smoke/{run_id}"
        env = build_vm_smoke_env(
            run_id=run_id,
            inputs_map=inputs_map,
            mlr_root=VM_MLR_ROOT,
            ckpt_dir=VM_CKPT_DIR,
            scratch_dir=VM_SCRATCH_DIR,
            code_sha=str((state.data.get("commit") or {}).get("sha") or "") or None,
            code_rev=cur_code_rev,
        )
        cmd = build_vm_smoke_cmd(spec.vm_cmd, venv_path=effective_venv, out_dir=out_dir)
        timeout_s = int(max(60.0, float(spec.vm_timeout_min) * 60.0))
        smoke_state = state.data.setdefault("smoke", {})
        if self.status_callback:
            self.status_callback(
                f"[mlr] PROVISIONING: running VM smoke (cap {spec.vm_timeout_min:g} min) before pulling large inputs"
            )
        t0 = self.clock_fn()

        def _record(ok: bool, **extra: Any) -> None:
            smoke_state["vm"] = {
                "ok": ok,
                "at": utc_now_iso(),
                "session": session,
                "duration_s": round(self.clock_fn() - t0, 3),
                **extra,
            }
            state.save()

        def _tail() -> str:
            try:
                prog = self.operator.job_progress(
                    session=session, job=VM_SMOKE_JOB, lines=40, timeout=30.0, base_dir=VM_JOBS_DIR
                )
            except RunnerError:
                return ""
            for key in ("log_tail", "tail", "output_tail", "stdout_tail", "stderr_tail", "stderr"):
                raw = prog.get(key)
                if isinstance(raw, str) and raw.strip():
                    return raw
                if isinstance(raw, list) and raw:
                    return "\n".join(str(x) for x in raw if x is not None)
            return ""

        self.operator.job_launch(
            session=session,
            job=VM_SMOKE_JOB,
            cmd=cmd,
            cwd=VM_CODE_DIR,
            env=env,
            base_dir=VM_JOBS_DIR,
        )
        try:
            wait_res = self.operator.job_wait(
                session=session,
                job=VM_SMOKE_JOB,
                poll="10s",
                max_wait=f"{timeout_s}s",
                base_dir=VM_JOBS_DIR,
            )
        except RunnerError as exc:
            if exc.error_class == ErrorClass.WAIT_TIMEOUT or exc.exit_code == ExitCode.WAIT_TIMEOUT:
                tail = _tail()
                try:
                    self.operator.job_kill(session=session, job=VM_SMOKE_JOB, grace="10s", base_dir=VM_JOBS_DIR)
                except RunnerError as kexc:
                    if obs is not None:
                        obs.record_swallowed_error("provision.smoke_kill", kexc, fallback="teardown_handles_vm")
                _record(False, timed_out=True, exit_code=None)
                raise_vm_smoke_failure(exit_code=None, tail=tail, cmd=spec.vm_cmd, timed_out=True)
            raise
        rc = wait_res.get("exit_code")
        if rc != 0:
            tail = str(wait_res.get("log_tail") or wait_res.get("tail") or "") or _tail()
            if obs is not None:
                obs.record_step_tail(
                    step_id="smoke.vm",
                    job_name=VM_SMOKE_JOB,
                    exit_code=rc if isinstance(rc, int) else None,
                    tail=tail,
                    reason=f"VM smoke failed (exit_code={rc})",
                )
            _record(False, timed_out=False, exit_code=rc)
            raise_vm_smoke_failure(exit_code=rc, tail=tail, cmd=spec.vm_cmd)
        _record(True, exit_code=0)
        if obs is not None:
            obs.log_info(f"VM smoke passed in {smoke_state['vm']['duration_s']}s on {session}")
        return dict(smoke_state["vm"])

    def _capture_pip_freeze_sha256(self, session: str, effective_venv: str | None) -> str | None:
        """Gate 3: Best-effort SHA256 hash of sorted `pip freeze` on the VM."""
        py_bin = f"{effective_venv.rstrip('/')}/bin/python" if effective_venv else "python3"
        try:
            res = self.operator.exec_code(session, build_pip_freeze_probe_script(py_bin), timeout=60.0)
            for line in str(res.get("stdout") or "").splitlines():
                if line.startswith("PIP_FREEZE_SHA256="):
                    val = line.split("=", 1)[1].strip()
                    if len(val) == 64:
                        return val
        except RunnerError as exc:
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "env.capture_pip_freeze", exc, fallback="pip_freeze_none", meta={"session": session}
                )
        return None

    def _ensure_editable_on_vm(self, session: str, effective_venv: str | None) -> None:
        """Gate 3: Detect non-editable repo installs in site-packages; try offline editable reinstall or fail closed."""
        py_bin = f"{effective_venv.rstrip('/')}/bin/python" if effective_venv else "python3"
        script = build_editable_check_script(VM_CODE_DIR, py_bin)
        res = self.operator.exec_code(session, script, timeout=60.0)
        stdout = str(res.get("stdout") or "")
        if "EDITABLE_CHECK=OK" in stdout:
            return
        if "EDITABLE_CHECK=NON_EDITABLE:" in stdout:
            # Attempt offline editable reinstall (--no-deps --no-build-isolation makes zero network calls)
            pip_bin = f"{effective_venv.rstrip('/')}/bin/pip" if effective_venv else "pip3"
            reinstall_cmd = (
                f"{shlex.quote(pip_bin)} install --no-deps --no-build-isolation --no-index -e {shlex.quote(VM_CODE_DIR)}"
            )
            try:
                self.operator.job_launch(
                    session=session,
                    job="mlr-reinstall-editable",
                    cmd=reinstall_cmd,
                    cwd=VM_CODE_DIR,
                    base_dir=VM_JOBS_DIR,
                )
                wait_res = self.operator.job_wait(
                    session=session,
                    job="mlr-reinstall-editable",
                    poll="5s",
                    max_wait="5m",
                    base_dir=VM_JOBS_DIR,
                )
                if wait_res.get("exit_code") == 0:
                    res2 = self.operator.exec_code(session, script, timeout=60.0)
                    if "EDITABLE_CHECK=OK" in str(res2.get("stdout") or ""):
                        return
            except RunnerError:
                pass
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Hot-patch refused (Gate 3): non-editable repo package copy found in site-packages ({stdout.strip()}); "
                "offline editable reinstall did not resolve it.",
                exit_code=ExitCode.GUARDRAIL,
                retryable=False,
                details={"gate": "non_editable_install", "stdout": stdout.strip()},
            )
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Hot-patch refused (Gate 3): editable install verification failed ({stdout.strip() or 'missing sentinel'}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "non_editable_install", "stdout": stdout.strip()},
        )

    def _ensure_gpu_clean_on_vm(self, session: str, gpu: str, *, failed_job_name: str | None = None) -> None:
        """Gate 6: Terminate residual processes from the failed step and verify nvidia-smi reports a clean GPU."""
        if failed_job_name:
            try:
                self.operator.job_kill(session=session, job=failed_job_name, grace="10s", base_dir=VM_JOBS_DIR)
            except RunnerError as exc:
                obs = self._obs()
                if obs is not None:
                    obs.record_swallowed_error(
                        "hot_patch.kill_failed_job", exc, fallback="proceed_gpu_clean_probe", meta={"job": failed_job_name}
                    )
        res = self.operator.exec_code(session, build_gpu_clean_script(VM_CODE_DIR, gpu), timeout=60.0)
        stdout = str(res.get("stdout") or "")
        if "GPU_CLEAN_CHECK=OK" not in stdout:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Hot-patch refused (Gate 6): VM GPU/process cleanliness check failed ({stdout.strip() or 'missing sentinel'}).",
                exit_code=ExitCode.GUARDRAIL,
                retryable=False,
                details={"gate": "gpu_clean", "stdout": stdout.strip()},
            )

    def _apply_hot_patch_on_vm(
        self,
        *,
        plan: ExperimentPlan,
        state: StateStore,
        ledger: CULedger,
        session: str,
        gpu: str,
        run_id: str,
        attempt_num: int,
        effective_venv: str | None,
        trigger: str,
        failed_step_id: str | None,
        failed_job_name: str | None,
        req: dict[str, Any],
    ) -> dict[str, Any]:
        """Validate a claimed PATCH_REQUEST.json (defense-in-depth) and apply Commit-Only hot-patch on the live VM."""
        cur_sha = str((state.data.get("commit") or {}).get("sha") or "")
        cur_branch = str((state.data.get("commit") or {}).get("branch") or "")
        from_sha = str(req.get("from_sha") or "").strip()
        to_sha = str(req.get("to_sha") or "").strip()
        branch = str(req.get("branch") or "").strip()
        code_drive_path = str(req.get("code_drive_path") or "").strip()
        code_tar_sha256 = str(req.get("code_tar_sha256") or "").strip()
        diff_content = str(req.get("diff_content") or "")
        diff_sha256 = str(req.get("diff_sha256") or "").strip()
        changed_files = [str(f) for f in (req.get("changed_files") or []) if str(f).strip()]
        evidence = req.get("evidence")

        if from_sha != cur_sha:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Patch request from_sha ({from_sha[:12]}) does not match active commit ({cur_sha[:12]}).",
                exit_code=ExitCode.USAGE,
                details={"recoverable": True},
            )
        if not to_sha or to_sha == cur_sha:
            raise RunnerError(
                ErrorClass.USAGE,
                "Patch request to_sha must be a new commit distinct from current commit.",
                exit_code=ExitCode.USAGE,
                details={"recoverable": True},
            )
        if branch and cur_branch and branch != cur_branch:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Patch request branch ({branch}) does not match run branch ({cur_branch}).",
                exit_code=ExitCode.USAGE,
                details={"recoverable": True},
            )
        expected_prefix = f"runs/{state.run_key}/code/"
        if not code_drive_path.startswith(expected_prefix) or ".." in code_drive_path.split("/"):
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid code_drive_path {code_drive_path!r} in patch request.",
                exit_code=ExitCode.USAGE,
                details={"recoverable": True},
            )
        if not code_tar_sha256:
            raise RunnerError(
                ErrorClass.USAGE,
                "Patch request missing code_tar_sha256.",
                exit_code=ExitCode.USAGE,
                details={"recoverable": True},
            )
        if diff_sha256:
            actual_diff_sha = hashlib.sha256(diff_content.encode("utf-8", errors="replace")).hexdigest()
            if actual_diff_sha != diff_sha256:
                raise RunnerError(
                    ErrorClass.INTEGRITY,
                    f"Patch request diff_sha256 mismatch (expected={diff_sha256}, actual={actual_diff_sha}).",
                    exit_code=ExitCode.INTEGRITY,
                    retryable=False,
                )
        if not isinstance(evidence, dict):
            raise RunnerError(
                ErrorClass.USAGE,
                "Patch request missing Gate 1 verification evidence.",
                exit_code=ExitCode.USAGE,
                details={"recoverable": True},
            )
        for ev_k in ("test", "smoke"):
            ev = evidence.get(ev_k)
            if not isinstance(ev, dict) or ev.get("exit_code") != 0 or not ev.get("output_sha256"):
                raise RunnerError(
                    ErrorClass.USAGE,
                    f"Patch request missing verified Gate 1 '{ev_k}' evidence (exit_code=0 + output_sha256).",
                    exit_code=ExitCode.USAGE,
                    details={"recoverable": True},
                )

        step_ids = [s.id for s in plan.steps]
        req_from_step = req.get("from_step")
        effective_from_step: str | None = None
        if trigger == "step_failed":
            assert failed_step_id is not None
            effective_from_step = str(req_from_step).strip() if req_from_step else failed_step_id
            if effective_from_step not in step_ids:
                raise RunnerError(
                    ErrorClass.USAGE,
                    f"Unknown --from-step '{effective_from_step}' in patch request.",
                    exit_code=ExitCode.USAGE,
                    details={"recoverable": True},
                )
            if step_ids.index(effective_from_step) > step_ids.index(failed_step_id):
                raise RunnerError(
                    ErrorClass.USAGE,
                    f"--from-step '{effective_from_step}' cannot be after failed step '{failed_step_id}'.",
                    exit_code=ExitCode.USAGE,
                    details={"recoverable": True},
                )
        elif req_from_step:
            if str(req_from_step).strip() not in step_ids:
                raise RunnerError(
                    ErrorClass.USAGE,
                    f"Unknown --from-step '{req_from_step}' in patch request.",
                    exit_code=ExitCode.USAGE,
                    details={"recoverable": True},
                )

        # Defense-in-depth re-evaluation of Gates 1/3/4/5
        plan_rels: list[str] = []
        persisted_plan_rel = (state.data.get("config") or {}).get("plan_rel_path")
        if persisted_plan_rel:
            plan_rels.append(str(persisted_plan_rel))
        if plan.source_path:
            plan_rels.append(str(plan.source_path.name))
        try:
            gate_res = validate_patch_gates(
                changed_files=changed_files,
                diff_text=diff_content,
                steps=plan.steps,
                steps_state=state.data["steps"],
                restart_step_id=effective_from_step,
                requirements_file=plan.requirements_file,
                plan_rel_paths=plan_rels,
                allow_mixed_revisions=bool(req.get("allow_mixed_revisions", False)),
                allow_config_change=bool(req.get("allow_config_change", False)),
                i_know=bool(req.get("i_know", False)),
            )
        except RunnerError as exc:
            exc.details = {**(exc.details or {}), "recoverable": True}
            raise

        # Gate 6: Residual process kill + nvidia-smi GPU clean check (non-recoverable if VM GPU is wedged/dirty)
        self._ensure_gpu_clean_on_vm(session, gpu, failed_job_name=failed_job_name)

        # Pull new code tar from Drive, verify SHA256 (exit 7 on mismatch), clean-rebuild /content/mlr/code + scripts/code
        ctrl_delay = 5.0 if self.poll_interval_s > 0 else 0.0
        _retry_control(
            lambda: self.bridge.pull(
                session,
                src_drive_rel=code_drive_path,
                dest_vm=f"{VM_MLR_ROOT}/code_snapshot",
            ),
            label="hot_patch.pull_code",
            max_attempts=3,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        self._extract_and_verify_code_snapshot(
            session=session,
            tar_filename=Path(code_drive_path).name,
            expected_sha256=code_tar_sha256,
            run_id=run_id,
        )

        # Upload patch diff into outputs/<run_id>/scripts/ so it is hashed into manifest.files
        revs = state.data.setdefault("code_revisions", [])
        if not revs:
            old_snap = state.data.get("stage0", {}).get("code_snapshot") or {}
            revs.append(
                {
                    "rev": 0,
                    "sha": cur_sha,
                    "short": cur_sha[:12],
                    "code_snapshot_sha256": old_snap.get("sha256"),
                    "drive_path": old_snap.get("drive_path"),
                    "applied_at": state.data["state_history"][0]["ts"],
                    "pip_freeze_sha256": (state.data.get("env") or {}).get("pip_freeze_sha256"),
                }
            )
        next_rev = len(revs)
        diff_name = f"hot_patch_{next_rev}.diff"
        diff_rel = f"scripts/{diff_name}"
        diff_drive_path = f"runs/{state.run_key}/patches/{diff_name}"
        # #461 P0 #1: Persist diff locally and to Drive so preemption/re-acquire can re-upload it onto new VMs
        local_diff_path = self._run_dir(state.run_key) / diff_name
        try:
            local_diff_path.write_text(diff_content, encoding="utf-8")
            self.bridge.drive_upload(local_diff_path, diff_drive_path)
        except Exception as diff_exc:
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "hot_patch.persist_diff", diff_exc, fallback="vm_diff_only", meta={"diff": diff_name}
                )
        _retry_control(
            lambda: self.operator.upload_text_file(
                session, f"{VM_MLR_ROOT}/out/{run_id}/{diff_rel}", diff_content, mode=0o644
            ),
            label="hot_patch.upload_diff",
            max_attempts=3,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )

        # Gate 3 (VM-side): verify editable install + record pip freeze hash for this revision
        self._ensure_editable_on_vm(session, effective_venv)
        new_pip_sha = self._capture_pip_freeze_sha256(session, effective_venv)
        prev_pip_sha = (state.data.get("env") or {}).get("pip_freeze_sha256")
        env_drifted = bool(prev_pip_sha and new_pip_sha and prev_pip_sha != new_pip_sha)
        if new_pip_sha:
            state.data.setdefault("env", {})["pip_freeze_sha256"] = new_pip_sha

        # Gate 2 + #461 #3 + #462 O3: clean failed/reset step outputs, markers, rev0 ckpts (by step glob & VM-relative age,
        # never touching preserved *_best*), scratch, and smoke dir; record Drive ckpt invalidation for preemption safety!
        reset_step_ids: list[str] = []
        preserved_output_rels: list[str] = []
        reset_ckpt_globs: list[str] = []
        preserved_ckpt_globs: list[str] = []
        wipe_all_ckpt = False
        ckpt_max_age_s: float | None = None
        if trigger == "step_failed" and effective_from_step is not None:
            start_idx = step_ids.index(effective_from_step)
            reset_steps = plan.steps[start_idx:]
            reset_step_ids = [s.id for s in reset_steps]
            reset_ckpt_globs = [s.ckpt_glob or f"*{s.id}*" for s in reset_steps]
            preserved_steps = plan.steps[:start_idx]
            has_prior_ckpt_producer = False
            for pst in preserved_steps:
                pst_entry = state.data["steps"].get(pst.id) or {}
                if pst_entry.get("status") == "done":
                    preserved_ckpt_globs.append(pst.ckpt_glob or f"*{pst.id}*")
                    for rel in pst_entry.get("outputs") or []:
                        preserved_output_rels.append(str(rel))
                    preserved_output_rels.append(f"results/numerics.{pst.id}.json")
                    if pst.resumable or pst.kind == "train":
                        has_prior_ckpt_producer = True
            if start_idx == 0 or not has_prior_ckpt_producer:
                wipe_all_ckpt = True
            else:
                failed_st = state.data["steps"].get(effective_from_step) or {}
                first_ep = failed_st.get("first_started_epoch") or failed_st.get("last_started_epoch")
                if first_ep is not None:
                    # Relative age (immune to host/VM clock skew and retry overwrite!)
                    ckpt_max_age_s = round(max(0.0, time.time() - float(first_ep)) + 5.0, 3)

        clean_script = build_clean_failed_artifacts_script(
            out_dir=f"{VM_MLR_ROOT}/out/{run_id}",
            scratch_dir=VM_SCRATCH_DIR,
            ckpt_dir=VM_CKPT_DIR,
            smoke_dir=f"{VM_MLR_ROOT}/smoke/{run_id}",
            reset_step_ids=reset_step_ids,
            preserved_output_rels=preserved_output_rels,
            wipe_all_ckpt=wipe_all_ckpt,
            reset_ckpt_globs=reset_ckpt_globs,
            preserved_ckpt_globs=preserved_ckpt_globs,
            ckpt_max_age_s=ckpt_max_age_s,
        )
        clean_res = self.operator.exec_code(session, clean_script, timeout=60.0)
        if "CLEAN_ARTIFACTS_OK" not in str(clean_res.get("stdout") or ""):
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Hot-patch refused (Gate 2): failed to clean stale VM artifacts ({str(clean_res.get('stdout') or '').strip()}).",
                exit_code=ExitCode.GUARDRAIL,
                retryable=False,
                details={"gate": "clean_artifacts"},
            )

        # Record O3(b) Drive ckpt invalidation so subsequent preemption restores never pull rev0 partial ckpts back
        if reset_step_ids:
            inv_list = state.data.setdefault("invalidated_ckpts", [])
            inv_list.append(
                {
                    "rev": next_rev,
                    "invalidated_at": utc_now_iso(),
                    "reset_step_ids": reset_step_ids,
                    "reset_globs": reset_ckpt_globs,
                    "preserved_globs": preserved_ckpt_globs,
                    "wipe_all": wipe_all_ckpt,
                }
            )

        # Update commit, stage0 code_snapshot, code_revisions, mixed_code_revisions, and reset steps
        state.data["commit"].setdefault("initial_sha", cur_sha)
        state.data["commit"]["sha"] = to_sha
        state.data["commit"]["short"] = to_sha[:12]
        state.data["commit"]["dirty"] = False
        state.data["commit"]["patch_sha256"] = None
        state.data["stage0"]["code_snapshot"] = {"drive_path": code_drive_path, "sha256": code_tar_sha256}

        affected_done = gate_res["affected_done_steps"]
        if affected_done and bool(req.get("allow_mixed_revisions", False)):
            state.data["mixed_code_revisions"] = True

        rev_entry: dict[str, Any] = {
            "rev": next_rev,
            "sha": to_sha,
            "short": to_sha[:12],
            "from_sha": cur_sha,
            "code_snapshot_sha256": code_tar_sha256,
            "drive_path": code_drive_path,
            "diff_path": diff_rel,
            "diff_drive_path": diff_drive_path,
            "diff_sha256": diff_sha256,
            "applied_at": utc_now_iso(),
            "trigger": trigger,
            "patched_before_step": effective_from_step,
            "changed_files": gate_res["changed_files"],
            "pip_freeze_sha256": new_pip_sha,
            "env_drifted": env_drifted,
            "evidence": evidence,
            "relaxation_warnings": gate_res["relaxation_warnings"],
            "i_know": bool(req.get("i_know", False)),
            "config_files_changed": gate_res["config_files_changed"],
            "allow_config_change": bool(req.get("allow_config_change", False)),
            "affected_done_steps": affected_done,
            "allow_mixed_revisions": bool(req.get("allow_mixed_revisions", False)),
        }
        revs.append(rev_entry)

        for sid in reset_step_ids:
            st_e = state.data["steps"][sid]
            st_e["status"] = "pending"
            st_e["attempts"] = 0
            st_e["last_error"] = None
            st_e["marker"] = None
            st_e["outputs"] = []
            st_e.pop("fast_fail", None)
            st_e.pop("first_started_epoch", None)
            st_e.pop("last_started_epoch", None)
            st_e["failures"] = []

        state.save()
        ledger.append(
            "hot_patch",
            attempt=attempt_num,
            session=session,
            gpu=gpu,
            note=f"rev={next_rev} {cur_sha[:12]}->{to_sha[:12]} before={effective_from_step or trigger}",
        )
        return rev_entry

    def _enter_and_wait_hold(
        self,
        *,
        plan: ExperimentPlan,
        state: StateStore,
        ledger: CULedger,
        executor: StepExecutor,
        session: str,
        gpu: str,
        run_id: str,
        attempt_num: int,
        attempt_started_iso: str,
        attempt_start_mono: float,
        cu_before: float | None,
        provisioning_s: float,
        trigger: str,
        failed_step_id: str | None,
        failed_job_name: str | None,
        failure_exit_code: int | None,
        failure_tail: str,
        fail_reason: str,
        effective_venv: str | None,
        resume_state: RunState,
        on_step_fail_override: str | None = None,
        vm_born_at_iso: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Architecture A': evaluate hold eligibility; if eligible stay in RunState.HOLDING as sole VM owner."""
        eff_on_step_fail = on_step_fail_override if on_step_fail_override is not None else plan.on_step_fail
        # #462 O5: Zero-overhead, zero-mutation fast return on default teardown path
        if eff_on_step_fail != "hold":
            return "ineligible", {"reason": "on_step_fail is 'teardown' (default)"}

        # Consume any pending runtime `extend` before evaluating hold budget/wall headroom
        executor.apply_pending_budget_override(
            active_step_id=failed_step_id,
            attempt_num=attempt_num,
            session=session,
            gpu=gpu,
        )
        plan = executor.plan

        obs = self._obs()
        run_dir = self._run_dir(state.run_key)
        abort_sentinel = run_dir / "ABORT"
        prev_hold = state.data.get("hold") if isinstance(state.data.get("hold"), dict) else {}
        holds_used = int(prev_hold.get("holds_used") or 0)
        cu_d = state.data.get("cu") or {}
        own_rate = float(cu_d.get("effective_rate_per_hr") or 0.0)
        if own_rate <= 0.0:
            own_rate, _ = resolve_prior_gpu_rate(gpu, state_root=self.state_root)
        consumed_cu = float(cu_d.get("consumed_own_est") if cu_d.get("consumed_own_est") is not None else (cu_d.get("consumed_total") or 0.0))
        min_bal = resolve_min_account_balance(plan.min_account_balance)
        attempt_elapsed_h = max(0.0, (self.clock_fn() - attempt_start_mono) / 3600.0)

        listener_fn = self.listener_check or hold_listener_alive
        try:
            listener_ok = bool(listener_fn(self.state_root, state.run_key))
        except Exception:
            listener_ok = False

        eff_last_bal = cu_d.get("last_balance") if cu_d.get("last_balance") is not None else cu_before
        eligible, elig_reason = evaluate_hold_eligibility(
            on_step_fail=eff_on_step_fail,
            hold_timeout_min=plan.hold_timeout_min,
            hold_min_provision_s=plan.hold_min_provision_s,
            holds_used=holds_used,
            gpu=gpu,
            provisioning_s=provisioning_s,
            cu_budget=plan.cu_budget,
            consumed_cu=consumed_cu,
            own_rate_per_hr=own_rate,
            min_account_balance=min_bal,
            last_balance=eff_last_bal,
            account_delta_cap=plan.account_delta_cap,
            account_delta=cu_d.get("account_delta_total"),
            attempt_elapsed_h=attempt_elapsed_h,
            max_gpu_hours=plan.max_gpu_hours,
            session_max_hours=plan.session_max_hours,
            cu_tripped=bool(cu_d.get("tripped")),
            abort_exists=abort_sentinel.exists(),
            session_alive=bool(session),
            failure_exit_code=failure_exit_code,
            failure_tail=failure_tail,
            listener_ok=listener_ok,
        )
        if not eligible:
            if eff_on_step_fail == "hold":
                state.data["hold"] = {
                    **prev_hold,
                    "active": False,
                    "holds_used": holds_used,
                    "eligible": False,
                    "rejected_reason": elig_reason,
                    "rejected_at": utc_now_iso(),
                }
                state.save()
                msg = f"[mlr] on_step_fail='hold' skipped -> immediate teardown: {elig_reason}"
                if obs is not None:
                    obs.log_info(msg)
                if self.status_callback:
                    self.status_callback(msg)
            return "ineligible", {"reason": elig_reason}

        # Stop watchers while holding so nothing syncs partial artifacts
        executor.stop_all_watchers_and_jobs(session)

        timeout_min = min(float(plan.hold_timeout_min), MAX_HOLD_TIMEOUT_MIN)
        timeout_s = timeout_min * 60.0
        started_mono = self.clock_fn()
        started_dt = self.wall_now_fn()
        expires_dt = started_dt + timedelta(seconds=timeout_s)
        expires_iso = expires_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        started_iso = started_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        state.data["hold"] = {
            "active": True,
            "applying": False,
            "eligible": True,
            "trigger": trigger,
            "step_id": failed_step_id,
            "session": session,
            "gpu": gpu,
            "started_at": started_iso,
            "expires_at": expires_iso,
            "timeout_min": timeout_min,
            "holds_used": holds_used + 1,
            "reason": fail_reason,
            "patch_error": None,
            "patch_error_seq": 0,
            "resolution": None,
            "resolved_at": None,
        }
        state.transition(
            RunState.HOLDING,
            note=f"holding {gpu} for up to {timeout_min:g}m after {trigger} ({failed_step_id or 'vm_smoke'})",
        )
        ledger.append(
            "hold_start",
            attempt=attempt_num,
            session=session,
            gpu=gpu,
            note=f"trigger={trigger} step={failed_step_id} timeout_min={timeout_min:g} expires_at={expires_iso}",
        )
        hold_banner = (
            f"[mlr] HOLDING {gpu} ({session}) until {expires_iso} ({timeout_min:g}m cap) after {trigger} "
            f"({failed_step_id or 'vm_smoke'}). Submit Commit-Only fix via `colab-ml-runner patch {state.run_key}` "
            f"or release immediately via `colab-ml-runner release {state.run_key}`."
        )
        if obs is not None:
            obs.log_warn(hold_banner)
        if self.status_callback:
            self.status_callback(hold_banner)

        poll_s = min(HOLD_POLL_INTERVAL_S, max(0.0, self.hold_poll_interval_s))
        budget_cadence_s = max(15.0, self.poll_interval_s) if self.poll_interval_s > 0 else 0.0
        last_budget_mono: float | None = None
        patch_req_path = run_dir / PATCH_REQUEST_FILENAME
        release_req_path = run_dir / RELEASE_REQUEST_FILENAME

        def _cleanup_residual_requests() -> None:
            for req_p in (patch_req_path, release_req_path):
                try:
                    req_p.unlink(missing_ok=True)
                except OSError:
                    pass

        def _finish_hold(resolution: str, note: str, info: dict[str, Any] | None = None) -> tuple[str, dict[str, Any] | None]:
            state.data["hold"]["active"] = False
            state.data["hold"]["applying"] = False
            state.data["hold"]["resolution"] = resolution
            state.data["hold"]["resolved_at"] = utc_now_iso()
            state.save()
            _cleanup_residual_requests()
            ledger.append(
                "hold_end",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                note=f"resolution={resolution} {note}".strip(),
            )
            if obs is not None:
                obs.log_info(f"HOLDING ended: resolution={resolution} ({note})")
            if self.status_callback:
                self.status_callback(f"[mlr] HOLDING ended: {resolution} ({note})")
            return resolution, info

        while True:
            # 1. Cooperative ABORT sentinel
            if abort_sentinel.exists():
                return _finish_hold("aborted", "ABORT sentinel detected during HOLDING")

            # 2. Explicit release request (atomic os.replace claim)
            rel_claimed, rel_payload = claim_request_file(release_req_path)
            if rel_claimed:
                rel_reason = str((rel_payload or {}).get("reason") or "user_release")
                return _finish_hold("released", rel_reason, rel_payload)

            # 3. Timeout check using max(dt_mono, dt_iso) to defend against host sleep clock freeze
            now_mono = self.clock_fn()
            dt_mono = max(0.0, now_mono - started_mono)
            dt_iso = max(0.0, (self.wall_now_fn() - started_dt).total_seconds())
            if max(dt_mono, dt_iso) >= timeout_s:
                return _finish_hold("timeout", f"hold window ({timeout_min:g}m) expired")

            # 4. Budget / account safety floor / 24h wall / session liveness check
            if last_budget_mono is None or budget_cadence_s <= 0 or (now_mono - last_budget_mono) >= budget_cadence_s:
                last_budget_mono = now_mono
                b_action = executor._check_budget_and_wall(
                    attempt_num=attempt_num,
                    session=session,
                    gpu=gpu,
                    attempt_started_iso=attempt_started_iso,
                    attempt_start_mono=attempt_start_mono,
                    cu_before=cu_before,
                    vm_born_at_iso=vm_born_at_iso,
                )
                if b_action in ("session_rotate", "rotate"):
                    return _finish_hold("rotate", "24h session rotation triggered during HOLDING")
                if b_action != "ok":
                    return _finish_hold("budget_tripped", f"budget/wall guardrail ({b_action}) tripped during HOLDING")
                if not executor._is_session_alive(session):
                    return _finish_hold("preempted", f"session '{session}' lost during HOLDING")

            # 5. Hot-patch request (atomic os.replace claim; serialized in this single process -> zero race!)
            patch_claimed, patch_payload = claim_request_file(patch_req_path)
            if patch_claimed:
                if not patch_payload or patch_payload.get("_corrupt"):
                    err_msg = str((patch_payload or {}).get("error") or "corrupt PATCH_REQUEST.json")
                    state.data["hold"]["patch_error"] = err_msg
                    state.data["hold"]["patch_error_seq"] = int(state.data["hold"].get("patch_error_seq") or 0) + 1
                    state.save()
                    if obs is not None:
                        obs.log_warn(f"Ignored corrupt PATCH_REQUEST.json: {err_msg}")
                else:
                    # O1: Mark applying=True while applying hot-patch on VM
                    state.data["hold"]["applying"] = True
                    state.save()
                    try:
                        rev_entry = self._apply_hot_patch_on_vm(
                            plan=plan,
                            state=state,
                            ledger=ledger,
                            session=session,
                            gpu=gpu,
                            run_id=run_id,
                            attempt_num=attempt_num,
                            effective_venv=effective_venv,
                            trigger=trigger,
                            failed_step_id=failed_step_id,
                            failed_job_name=failed_job_name,
                            req=patch_payload,
                        )
                    except RunnerError as exc:
                        state.data["hold"]["applying"] = False
                        state.data["hold"]["patch_error"] = exc.message
                        state.data["hold"]["patch_error_seq"] = int(state.data["hold"].get("patch_error_seq") or 0) + 1
                        state.save()
                        if (exc.details or {}).get("recoverable"):
                            if obs is not None:
                                obs.log_warn(f"Rejected PATCH_REQUEST.json (still holding): {exc.message}")
                            if self.status_callback:
                                self.status_callback(f"[mlr] WARNING: rejected patch request (still HOLDING): {exc.message}")
                        else:
                            return _finish_hold("patch_failed", exc.message, {"error": exc.message})
                    else:
                        state.data["hold"]["active"] = False
                        state.data["hold"]["applying"] = False
                        state.data["hold"]["patch_error"] = None
                        state.data["hold"]["resolution"] = "patched"
                        state.data["hold"]["resolved_at"] = utc_now_iso()
                        _cleanup_residual_requests()
                        state.transition(
                            resume_state,
                            note=f"hot-patch rev={rev_entry['rev']} ({rev_entry['short']}) applied; resuming {resume_state.value}",
                        )
                        ledger.append(
                            "hold_end",
                            attempt=attempt_num,
                            session=session,
                            gpu=gpu,
                            note=f"resolution=patched rev={rev_entry['rev']} sha={rev_entry['short']}",
                        )
                        if obs is not None:
                            obs.log_info(
                                f"Hot-patch rev={rev_entry['rev']} ({rev_entry['short']}) applied; resuming {resume_state.value}"
                            )
                        if self.status_callback:
                            self.status_callback(
                                f"[mlr] Hot-patch rev={rev_entry['rev']} ({rev_entry['short']}) applied on {session}; "
                                f"resuming {resume_state.value}"
                            )
                        return "patched", rev_entry

            state.touch_heartbeat()
            self.sleep_fn(poll_s)

    def _enter_and_wait_handoff(
        self,
        *,
        plan: ExperimentPlan,
        state: StateStore,
        ledger: CULedger,
        executor: StepExecutor,
        session: str,
        gpu: str,
        run_id: str,
        attempt_num: int,
        attempt_started_iso: str,
        vm_born_at_iso: str,
        attempt_start_mono: float,
        cu_before: float | None,
        vm_info: dict[str, Any],
        effective_venv: str | None,
        cur_att_meta: dict[str, Any],
    ) -> tuple[str, dict[str, Any] | None]:
        """Route A donor side: enter `RunState.HANDOFF_WAIT` and run 3-phase `CLAIM -> ACK -> ARMED` transfer.

        Never disarms Run 1's Layer 1/2 stop hooks before `HANDOFF_ARMED.json` is verified.
        On any rejection, timeout, abort, release, or armed timeout, returns a non-handed-off status
        so the caller falls through to full 5-layer `_teardown`.
        """
        run_dir = self._run_dir(state.run_key)
        claim_path = run_dir / HANDOFF_CLAIM_FILENAME
        armed_path = run_dir / HANDOFF_ARMED_FILENAME
        release_req_path = run_dir / RELEASE_REQUEST_FILENAME
        handoff_override_path = run_dir / HANDOFF_OVERRIDE_FILENAME
        abort_sentinel = run_dir / "ABORT"

        # Consume any pending runtime `extend` (`BUDGET_OVERRIDE.json`) before evaluating handoff headroom
        executor.apply_pending_budget_override(
            attempt_num=attempt_num,
            session=session,
            gpu=gpu,
            fallback_balance=cu_before,
        )
        plan = executor.plan

        # Backlog #1: Check runtime `HANDOFF_OVERRIDE.json` at COLLECTING -> TEARDOWN decision point
        ho_override = read_handoff_override(run_dir)
        eff_on_done = plan.on_done
        eff_handoff_timeout_min = plan.handoff_timeout_min
        runtime_ho_override = False
        if ho_override is not None:
            if ho_override["action"] == "enable":
                eff_on_done = "handoff"
                eff_handoff_timeout_min = float(ho_override["window_min"])
                runtime_ho_override = True
                ledger.append(
                    "handoff_override",
                    attempt=attempt_num,
                    session=session,
                    gpu=gpu,
                    note=f"action=enable window_min={eff_handoff_timeout_min:g} reason={ho_override.get('reason')}",
                )
            elif ho_override["action"] == "cancel":
                eff_on_done = "teardown"
                runtime_ho_override = False
                ledger.append(
                    "handoff_override",
                    attempt=attempt_num,
                    session=session,
                    gpu=gpu,
                    note=f"action=cancel reason={ho_override.get('reason')}",
                )
                try:
                    handoff_override_path.unlink(missing_ok=True)
                except OSError:
                    pass

        has_prequeued_claim = claim_path.exists()
        if eff_on_done != "handoff" and not has_prequeued_claim:
            return "ineligible", {"reason": "on_done is 'teardown' (default)"}

        obs = self._obs()
        now_dt = self.wall_now_fn()
        att_start_dt = parse_iso_utc(attempt_started_iso)
        born_dt = parse_iso_utc(vm_born_at_iso)
        wall_s_mono = max(0.0, self.clock_fn() - attempt_start_mono)
        born_offset_s = max(0.0, (att_start_dt - born_dt).total_seconds())
        vm_age_h = max(born_offset_s + wall_s_mono, max(0.0, (now_dt - born_dt).total_seconds())) / 3600.0
        attempt_elapsed_h = max(wall_s_mono, max(0.0, (now_dt - att_start_dt).total_seconds())) / 3600.0

        cu_d = state.data.get("cu") or {}
        own_rate = float(cu_d.get("effective_rate_per_hr") or 0.0)
        if own_rate <= 0.0:
            own_rate, _ = resolve_prior_gpu_rate(
                gpu, nvidia_smi_name=cur_att_meta.get("nvidia_smi_name"), state_root=self.state_root
            )
        consumed_cu = float(
            cu_d.get("consumed_own_est")
            if cu_d.get("consumed_own_est") is not None
            else (cu_d.get("consumed_total") or 0.0)
        )
        min_bal = resolve_min_account_balance(plan.min_account_balance)
        eff_last_bal = cu_d.get("last_balance") if cu_d.get("last_balance") is not None else cu_before

        listener_fn = self.handoff_listener_check or handoff_listener_alive
        try:
            listener_ok = bool(listener_fn(self.state_root, state.run_key))
        except Exception:
            listener_ok = False

        def _notify_claim_rejected(run2_key: str | None, claim_id: str | None, reason: str) -> None:
            if not run2_key or not is_safe_run_key(run2_key):
                return
            r2_dir = self._run_dir(run2_key)
            if not r2_dir.is_dir():
                return
            try:
                write_handoff_json(
                    r2_dir / HANDOFF_REJECTED_FILENAME,
                    {
                        "schema_version": 1,
                        "donor_run_key": state.run_key,
                        "run2_key": run2_key,
                        "claim_id": claim_id,
                        "reason": reason,
                        "rejected_at": utc_now_iso(),
                    },
                )
            except Exception as exc:
                if obs is not None:
                    obs.record_swallowed_error(
                        "handoff.notify_rejected", exc, fallback="claimant_detects_state_change", meta={"run2_key": run2_key}
                    )

        eligible, elig_reason = evaluate_handoff_eligibility(
            on_done=eff_on_done,
            handoff_timeout_min=eff_handoff_timeout_min,
            has_prequeued_claim=has_prequeued_claim,
            listener_ok=listener_ok,
            gpu=gpu,
            vm_age_h=vm_age_h,
            session_max_hours=plan.session_max_hours,
            attempt_elapsed_h=attempt_elapsed_h,
            max_gpu_hours=plan.max_gpu_hours,
            cu_budget=plan.cu_budget,
            consumed_cu=consumed_cu,
            own_rate_per_hr=own_rate,
            min_account_balance=min_bal,
            last_balance=eff_last_bal,
            account_delta_cap=plan.account_delta_cap,
            account_delta=cu_d.get("account_delta_total"),
            cu_tripped=bool(cu_d.get("tripped")),
            abort_exists=abort_sentinel.exists(),
            session_alive=bool(session),
            runtime_override=runtime_ho_override,
        )
        if not eligible:
            if runtime_ho_override:
                try:
                    handoff_override_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if has_prequeued_claim:
                _ex, c_data, _err = read_json_file_retry(claim_path, retries=2, delay_s=0.02)
                if isinstance(c_data, dict):
                    _notify_claim_rejected(
                        str(c_data.get("run2_key") or ""),
                        str(c_data.get("claim_id") or "") or None,
                        f"donor ineligible for handoff: {elig_reason}",
                    )
                    if c_data.get("claim_id"):
                        release_claim_if_owned(claim_path, str(c_data["claim_id"]))
            state.data["handoff"] = {
                "active": False,
                "eligible": False,
                "rejected_reason": elig_reason,
                "rejected_at": utc_now_iso(),
            }
            state.save()
            msg = f"[mlr] HANDOFF_WAIT skipped -> immediate teardown: {elig_reason}"
            if obs is not None:
                obs.log_info(msg)
            if self.status_callback:
                self.status_callback(msg)
            return "ineligible", {"reason": elig_reason}

        # Race guard (Issue #5): re-check HANDOFF_OVERRIDE.json right before transitioning into HANDOFF_WAIT
        # in case `set-handoff --cancel` landed after our initial read above.
        recheck_ho_ov = read_handoff_override(run_dir)
        if recheck_ho_ov is not None and recheck_ho_ov.get("action") == "cancel" and not has_prequeued_claim:
            cancel_reason = str(recheck_ho_ov.get("reason") or "runtime_cancel_handoff")
            try:
                handoff_override_path.unlink(missing_ok=True)
            except OSError:
                pass
            ledger.append(
                "handoff_override",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                note=f"action=cancel (pre-transition race caught) reason={cancel_reason}",
            )
            state.data["handoff"] = {
                "active": False,
                "eligible": False,
                "rejected_reason": f"cancelled via set-handoff --cancel ({cancel_reason})",
                "rejected_at": utc_now_iso(),
            }
            state.save()
            return "ineligible", {"reason": f"cancelled ({cancel_reason})"}

        # Enter RunState.HANDOFF_WAIT (sole VM owner; all 5 teardown layers remain armed!)
        is_interactive = eff_on_done == "handoff"
        timeout_min = (
            min(float(eff_handoff_timeout_min), MAX_HANDOFF_TIMEOUT_MIN)
            if is_interactive
            else round(max(float(self.handoff_armed_timeout_s), 15.0) / 60.0, 4)
        )
        timeout_s = (
            timeout_min * 60.0
            if is_interactive
            else max(float(self.handoff_armed_timeout_s), 15.0)
        )
        started_mono = self.clock_fn()
        started_dt = self.wall_now_fn()
        expires_dt = started_dt + timedelta(seconds=timeout_s)
        expires_iso = expires_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        started_iso = started_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        state.data["handoff"] = {
            "role": "donor",
            "active": True,
            "transferring": False,
            "eligible": True,
            "mode": "interactive" if is_interactive else "prequeued_claim",
            "runtime_override": bool(runtime_ho_override),
            "session": session,
            "gpu": gpu,
            "vm_born_at": vm_born_at_iso,
            "started_at": started_iso,
            "expires_at": expires_iso,
            "timeout_min": timeout_min,
            "claim_id": None,
            "claimant_run_key": None,
            "handed_off_to": None,
            "resolution": None,
            "resolved_at": None,
        }
        state.transition(
            RunState.HANDOFF_WAIT,
            note=f"waiting up to {timeout_min:g}m to hand off live {gpu} ({session})",
        )
        self._maybe_fault("HANDOFF_WAIT")
        ledger.append(
            "handoff_wait_start",
            attempt=attempt_num,
            session=session,
            gpu=gpu,
            note=f"mode={'interactive' if is_interactive else 'prequeued'} timeout_min={timeout_min:g} expires_at={expires_iso} vm_born_at={vm_born_at_iso}",
        )
        banner = (
            f"[mlr] HANDOFF_WAIT {gpu} ({session}) until {expires_iso} ({timeout_min:g}m cap). "
            f"Chain next plan via `colab-ml-runner run <plan2.toml> --reuse-vm-from {state.run_key}` "
            f"or release immediately via `colab-ml-runner release {state.run_key}`."
        )
        if obs is not None:
            obs.log_info(banner)
        if self.status_callback:
            self.status_callback(banner)

        donor_colab_cfg = (state.data.get("config") or {}).get("colab_config") or getattr(
            self.operator, "colab_config", None
        )
        poll_s = min(HANDOFF_POLL_INTERVAL_S, max(0.0, self.handoff_poll_interval_s))
        budget_cadence_s = max(15.0, self.poll_interval_s) if self.poll_interval_s > 0 else 0.0
        last_budget_mono: float | None = None

        def _cleanup_handoff_files() -> None:
            for fp in (release_req_path, armed_path, handoff_override_path):
                try:
                    fp.unlink(missing_ok=True)
                except OSError:
                    pass

        def _finish_handoff_teardown(
            resolution: str, reason: str, info: dict[str, Any] | None = None
        ) -> tuple[str, dict[str, Any] | None]:
            state.data["handoff"]["active"] = False
            state.data["handoff"]["transferring"] = False
            state.data["handoff"]["resolution"] = resolution
            state.data["handoff"]["resolved_at"] = utc_now_iso()
            state.save()
            _cleanup_handoff_files()
            ledger.append(
                "handoff_wait_end",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                note=f"resolution={resolution} {reason}".strip(),
            )
            if obs is not None:
                obs.log_info(f"HANDOFF_WAIT ended without transfer: resolution={resolution} ({reason})")
            if self.status_callback:
                self.status_callback(f"[mlr] HANDOFF_WAIT ended ({resolution}): {reason} -> proceeding to TEARDOWN")
            return resolution, {"reason": reason, **(info or {})}

        while True:
            # 1. Cooperative ABORT sentinel
            if abort_sentinel.exists():
                return _finish_handoff_teardown("aborted", "ABORT sentinel detected during HANDOFF_WAIT")

            # 2. Explicit release request (atomic os.replace claim) or runtime set-handoff --cancel
            rel_claimed, rel_payload = claim_request_file(release_req_path)
            if rel_claimed:
                rel_reason = str((rel_payload or {}).get("reason") or "user_release")
                return _finish_handoff_teardown("released", rel_reason, rel_payload)
            cur_ho_ov = read_handoff_override(run_dir)
            if cur_ho_ov is not None and cur_ho_ov.get("action") == "cancel":
                return _finish_handoff_teardown(
                    "released", str(cur_ho_ov.get("reason") or "handoff_cancelled"), cur_ho_ov
                )

            # 3. Check for HANDOFF_CLAIM.json (O_EXCL-created by Run 2)
            if claim_path.exists():
                c_exists, claim_data, c_err = read_json_file_retry(claim_path, retries=3, delay_s=0.05)
                if c_exists and claim_data is None:
                    # Half-write protection: ignore unreadable claim < 2s old; clean up if >= 2s
                    try:
                        c_age = max(0.0, time.time() - claim_path.stat().st_mtime)
                    except OSError:
                        c_age = 0.0
                    if c_age >= 2.0:
                        try:
                            claim_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        if not is_interactive:
                            return _finish_handoff_teardown("claim_corrupt", f"corrupt HANDOFF_CLAIM.json ({c_err})")
                elif c_exists and claim_data is not None:
                    claim_id = str(claim_data.get("claim_id") or "").strip()
                    run2_key = str(claim_data.get("run2_key") or "").strip()
                    valid_claim, claim_reason = validate_claim_from_donor(
                        claim_data,
                        donor_run_key=state.run_key,
                        donor_session=session,
                        donor_gpu=gpu,
                        donor_colab_config=donor_colab_cfg,
                        state_root=self.state_root,
                        now_dt=self.wall_now_fn(),
                        pid_alive=self.pid_alive,
                    )
                    if not valid_claim:
                        _notify_claim_rejected(run2_key, claim_id or None, claim_reason)
                        if claim_id:
                            release_claim_if_owned(claim_path, claim_id)
                        else:
                            try:
                                claim_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                        if obs is not None:
                            obs.log_warn(f"Rejected HANDOFF_CLAIM.json from '{run2_key}': {claim_reason}")
                        if not is_interactive:
                            return _finish_handoff_teardown("claim_rejected", claim_reason)
                    else:
                        # Valid claimant -> execute Phase 2 (sanitize VM + ACK) & Phase 3 (wait ARMED <= 15s)
                        run2_pid = int(claim_data["run2_pid"])
                        state.data["handoff"]["transferring"] = True
                        state.data["handoff"]["claim_id"] = claim_id
                        state.data["handoff"]["claimant_run_key"] = run2_key
                        state.save()

                        # Re-check live session & 24h rotation headroom right before transferring
                        if not executor._is_session_alive(session):
                            _notify_claim_rejected(run2_key, claim_id, f"session '{session}' lost before handoff")
                            release_claim_if_owned(claim_path, claim_id)
                            return _finish_handoff_teardown("preempted", f"session '{session}' lost before handoff")

                        now_check_dt = self.wall_now_fn()
                        vm_age_now_h = max(
                            born_offset_s + max(0.0, self.clock_fn() - attempt_start_mono),
                            max(0.0, (now_check_dt - born_dt).total_seconds()),
                        ) / 3600.0
                        eff_rot_ceil_h = min(float(plan.session_max_hours), HARD_SESSION_ROTATION_CEILING_H)
                        if (eff_rot_ceil_h - vm_age_now_h) < MIN_HANDOFF_SESSION_HEADROOM_H:
                            reason_hr = (
                                f"remaining 24h rotation headroom ({eff_rot_ceil_h - vm_age_now_h:.2f}h) "
                                f"< {MIN_HANDOFF_SESSION_HEADROOM_H:.1f}h (effective ceiling={eff_rot_ceil_h:.2f}h)"
                            )
                            _notify_claim_rejected(run2_key, claim_id, reason_hr)
                            release_claim_if_owned(claim_path, claim_id)
                            return _finish_handoff_teardown("headroom_exhausted", reason_hr)

                        # Zero-contamination VM sanitization (stop watchers, Gate 6 nvidia-smi clean, wipe ckpt/jobs/out)
                        try:
                            self._clean_vm_for_handoff(
                                session=session, gpu=gpu, run_id=run_id, executor=executor
                            )
                        except RunnerError as clean_exc:
                            _notify_claim_rejected(run2_key, claim_id, f"VM clean failed: {clean_exc.message}")
                            release_claim_if_owned(claim_path, claim_id)
                            return _finish_handoff_teardown("clean_failed", clean_exc.message)

                        # Snapshot current usage for CU accounting (best-effort)
                        usage_handoff: dict[str, Any] = {}
                        try:
                            usage_handoff = self.operator.usage() or {}
                        except Exception as u_exc:
                            if obs is not None:
                                obs.record_swallowed_error(
                                    "handoff.usage_snapshot", u_exc, fallback="estimate_from_rate"
                                )

                        r2_dir = self._run_dir(run2_key)
                        r2_ack_path = r2_dir / HANDOFF_ACK_FILENAME
                        # Remove any stale HANDOFF_ARMED from previous attempts before writing ACK
                        try:
                            armed_path.unlink(missing_ok=True)
                        except OSError:
                            pass

                        ack_payload: dict[str, Any] = {
                            "schema_version": 1,
                            "claim_id": claim_id,
                            "donor_run_key": state.run_key,
                            "run2_key": run2_key,
                            "session": session,
                            "gpu": gpu,
                            "vm_born_at": vm_born_at_iso,
                            "nvidia_smi_name": cur_att_meta.get("nvidia_smi_name") or vm_info.get("gpu"),
                            "official_rate_per_hr": cur_att_meta.get("official_rate_per_hr"),
                            "effective_venv": effective_venv,
                            "env_snapshot": plan.env_snapshot,
                            "requirements_file": plan.requirements_file,
                            "venv_path": plan.venv_path,
                            "high_mem": bool(plan.high_mem),
                            "vm_info": vm_info,
                            "usage_at_handoff": usage_handoff,
                            "acked_at": utc_now_iso(),
                        }
                        write_handoff_json(r2_ack_path, ack_payload)
                        self._maybe_fault("HANDOFF_ACK_SENT")

                        # Phase 3: Wait up to HANDOFF_ARMED_TIMEOUT_S (15s) for Run 2 to arm Layer 1/2 hooks & reply ARMED
                        ack_mono = self.clock_fn()
                        ack_dt = self.wall_now_fn()
                        armed_timeout_s = max(0.05, float(self.handoff_armed_timeout_s))
                        armed_poll_s = min(0.25, poll_s) if poll_s > 0 else 0.0
                        armed_ok = False
                        armed_fail_reason = f"timed out after {armed_timeout_s:g}s waiting for HANDOFF_ARMED.json"

                        def _is_armed_verified() -> bool:
                            if not armed_path.exists():
                                return False
                            a_ex, armed_data, _a_err = read_json_file_retry(armed_path, retries=3, delay_s=0.02)
                            return bool(
                                a_ex
                                and isinstance(armed_data, dict)
                                and str(armed_data.get("claim_id") or "") == claim_id
                                and str(armed_data.get("run2_key") or "") == run2_key
                                and str(armed_data.get("session") or "") == session
                            )

                        while True:
                            if _is_armed_verified():
                                armed_ok = True
                                break
                            if not self.pid_alive(run2_pid):
                                armed_fail_reason = f"claimant '{run2_key}' (pid={run2_pid}) died before arming"
                                break
                            dt_arm_mono = max(0.0, self.clock_fn() - ack_mono)
                            dt_arm_iso = max(0.0, (self.wall_now_fn() - ack_dt).total_seconds())
                            if max(dt_arm_mono, dt_arm_iso) >= armed_timeout_s:
                                break
                            self.sleep_fn(armed_poll_s)

                        if not armed_ok:
                            # Atomic single-winner retraction on HANDOFF_ACK.json:
                            # - If Donor wins claim_request_file(r2_ack_path), Claimant can NEVER consume ACK or arm.
                            # - If Donor loses (Claimant already consumed ACK and is arming), grant a short grace
                            #   window for HANDOFF_ARMED.json so Donor never kills a VM Claimant just armed.
                            retracted_ack, _retracted_payload = claim_request_file(r2_ack_path)
                            if not retracted_ack and self.pid_alive(run2_pid):
                                grace_s = min(3.0, max(0.5, armed_timeout_s * 0.25))
                                grace_mono = self.clock_fn()
                                grace_dt = self.wall_now_fn()
                                while True:
                                    if _is_armed_verified():
                                        armed_ok = True
                                        break
                                    if not self.pid_alive(run2_pid):
                                        armed_fail_reason = f"claimant '{run2_key}' (pid={run2_pid}) died while arming"
                                        break
                                    if max(
                                        max(0.0, self.clock_fn() - grace_mono),
                                        max(0.0, (self.wall_now_fn() - grace_dt).total_seconds()),
                                    ) >= grace_s:
                                        break
                                    self.sleep_fn(armed_poll_s)

                        if not armed_ok:
                            # Abort transfer cleanly: notify rejection, keep Layer 1/2 ARMED -> TEARDOWN!
                            _notify_claim_rejected(run2_key, claim_id, armed_fail_reason)
                            release_claim_if_owned(claim_path, claim_id)
                            return _finish_handoff_teardown("armed_timeout", armed_fail_reason)

                        # HANDOFF_ARMED.json verified! Finalize Run 1 per_vm CU ledger without polluting telemetry.jsonl
                        handoff_ts = utc_now_iso()
                        handoff_dt = self.wall_now_fn()
                        cu_block = state.data["cu"]
                        prev_ts_raw = cu_block.get("last_check_ts") or attempt_started_iso
                        try:
                            tail_dt_h = max(0.0, (handoff_dt - parse_iso_utc(str(prev_ts_raw))).total_seconds()) / 3600.0
                        except Exception:
                            tail_dt_h = 0.0
                        eff_rate_final = float(cu_block.get("effective_rate_per_hr") or own_rate or 0.0)
                        prev_int = float(cu_block.get("current_attempt_integrated_cu") or 0.0)
                        final_int = round(prev_int + eff_rate_final * tail_dt_h, 6)
                        prior_consumed = float(cu_block.get("consumed_prior_attempts") or 0.0)
                        bal_now = usage_handoff.get("balance")
                        bal_delta = (
                            max(0.0, float(cu_before) - float(bal_now))
                            if (cu_before is not None and bal_now is not None)
                            else 0.0
                        )
                        is_att_contam = bool(cu_block.get("current_attempt_contaminated"))
                        att_own_est = final_int if is_att_contam else max(bal_delta, final_int)
                        frozen_own = round(prior_consumed + att_own_est, 4)

                        cu_block["consumed_own_est"] = frozen_own
                        cu_block["consumed_prior_attempts"] = frozen_own
                        cu_block["consumed_total"] = (
                            round(float(cu_block.get("account_delta_prior_attempts") or 0.0) + max(bal_delta, final_int), 4)
                            if str(cu_block.get("mode") or "per_vm") == "strict_account"
                            else frozen_own
                        )
                        cu_block["account_delta_total"] = round(
                            float(cu_block.get("account_delta_prior_attempts") or 0.0) + bal_delta, 4
                        )
                        cu_block["account_delta_prior_attempts"] = cu_block["account_delta_total"]
                        cu_block["current_attempt_integrated_cu"] = 0.0
                        cu_block["current_attempt_contaminated"] = False
                        cu_block["last_check_ts"] = handoff_ts
                        cu_block["settlement_mode"] = "handoff_estimated"

                        for att in state.data.get("attempts", []):
                            if att["attempt"] == attempt_num:
                                att["released_at"] = handoff_ts
                                att["cu_after"] = None
                                att["end_reason"] = "handed_off"
                                att["settlement_mode"] = "handoff_estimated"
                                att["handed_off_to"] = run2_key
                                att["cu_own_est"] = round(att_own_est, 4)

                        ledger.append(
                            "handoff_out",
                            attempt=attempt_num,
                            session=session,
                            gpu=gpu,
                            balance=bal_now,
                            rate_per_hr=usage_handoff.get("rate_per_hr"),
                            active_assignments=usage_handoff.get("active_assignments"),
                            own_sessions=1,
                            settlement_mode="handoff_estimated",
                            cu_own_est=round(att_own_est, 4),
                            note=f"handed_off_to={run2_key} claim_id={claim_id} settlement_mode=handoff_estimated",
                        )
                        ledger.append(
                            "handoff_wait_end",
                            attempt=attempt_num,
                            session=session,
                            gpu=gpu,
                            note=f"resolution=handed_off to={run2_key}",
                        )

                        state.data["handoff"]["active"] = False
                        state.data["handoff"]["transferring"] = False
                        state.data["handoff"]["resolution"] = "handed_off"
                        state.data["handoff"]["handed_off_to"] = run2_key
                        state.data["handoff"]["resolved_at"] = handoff_ts
                        state.data["handed_off_to"] = run2_key
                        state.data["teardown"]["done"] = True
                        state.data["teardown"]["verified_at"] = handoff_ts
                        state.data["teardown"]["handed_off_to"] = run2_key
                        state.data["teardown"]["handed_off_session"] = session
                        state.data["teardown"]["settlement_mode"] = "handoff_estimated"
                        # Relinquish session ownership in state so sweep/teardown/abort never touch Run 2's VM
                        if isinstance(state.data.get("current"), dict):
                            state.data["current"]["session"] = None
                            state.data["current"]["active_job"] = None
                            state.data["current"]["active_step"] = None
                        state.save()

                        release_claim_if_owned(claim_path, claim_id)
                        _cleanup_handoff_files()

                        if obs is not None:
                            obs.log_info(
                                f"Session '{session}' ({gpu}) handed off to '{run2_key}' "
                                f"(claim_id={claim_id}, cu_own_est={frozen_own:.4f}, settlement_mode=handoff_estimated)"
                            )
                        if self.status_callback:
                            self.status_callback(
                                f"[mlr] HANDOFF_WAIT succeeded: session '{session}' ({gpu}) transferred to '{run2_key}'"
                            )
                        return "handed_off", {
                            "run2_key": run2_key,
                            "claim_id": claim_id,
                            "session": session,
                            "gpu": gpu,
                            "cu_own_est": frozen_own,
                        }

            # 4. Timeout check using max(dt_mono, dt_iso)
            now_mono = self.clock_fn()
            dt_mono = max(0.0, now_mono - started_mono)
            dt_iso = max(0.0, (self.wall_now_fn() - started_dt).total_seconds())
            if max(dt_mono, dt_iso) >= timeout_s:
                return _finish_handoff_teardown("timeout", f"handoff window ({timeout_min:g}m) expired")

            # 5. Periodic budget / balance / 24h rotation headroom / session liveness checks
            if last_budget_mono is None or budget_cadence_s <= 0 or (now_mono - last_budget_mono) >= budget_cadence_s:
                last_budget_mono = now_mono
                b_action = executor._check_budget_and_wall(
                    attempt_num=attempt_num,
                    session=session,
                    gpu=gpu,
                    attempt_started_iso=attempt_started_iso,
                    attempt_start_mono=attempt_start_mono,
                    cu_before=cu_before,
                    vm_born_at_iso=vm_born_at_iso,
                )
                if b_action in ("session_rotate", "rotate"):
                    return _finish_handoff_teardown("rotate", "24h session rotation triggered during HANDOFF_WAIT")
                if b_action != "ok":
                    return _finish_handoff_teardown(
                        "budget_tripped", f"budget/wall guardrail ({b_action}) tripped during HANDOFF_WAIT"
                    )
                vm_age_loop_h = max(
                    born_offset_s + max(0.0, now_mono - attempt_start_mono),
                    max(0.0, (self.wall_now_fn() - born_dt).total_seconds()),
                ) / 3600.0
                eff_rot_ceil_h = min(float(plan.session_max_hours), HARD_SESSION_ROTATION_CEILING_H)
                if (eff_rot_ceil_h - vm_age_loop_h) < MIN_HANDOFF_SESSION_HEADROOM_H:
                    return _finish_handoff_teardown(
                        "headroom_exhausted",
                        f"remaining 24h rotation headroom fell below {MIN_HANDOFF_SESSION_HEADROOM_H:.1f}h "
                        f"(effective ceiling={eff_rot_ceil_h:.2f}h)",
                    )
                if not executor._is_session_alive(session):
                    return _finish_handoff_teardown("preempted", f"session '{session}' lost during HANDOFF_WAIT")

            state.touch_heartbeat()
            self.sleep_fn(poll_s)

    def _claim_and_wait_handoff(
        self,
        *,
        plan: ExperimentPlan,
        state: StateStore,
        source_run_key: str,
        run_id: str,
        gpu_override: list[str] | None,
    ) -> dict[str, Any]:
        """Route A claimant side (Phases 1-2): create O_EXCL claim & wait for HANDOFF_ACK without arming stop hooks.

        Returns verified ACK metadata + claim_id so caller arms Layer 1/2 hooks FIRST and then writes HANDOFF_ARMED.
        """
        obs = self._obs()
        repo_dir = Path(getattr(self.git, "repo_dir", None) or Path.cwd())
        claimant_cfg = (state.data.get("config") or {}).get("colab_config") or getattr(
            self.operator, "colab_config", None
        )
        src_info = validate_source_for_claimant(
            source_run_key=source_run_key,
            state_root=self.state_root,
            plan=plan,
            claimant_colab_config=claimant_cfg,
            claimant_repo_dir=repo_dir,
            gpu_override=gpu_override,
            now_dt=self.wall_now_fn(),
            pid_alive=self.pid_alive,
        )

        # R5: Output isolation check BEFORE claiming the donor VM
        ex_out = self.bridge.drive_exists(f"outputs/{run_id}/manifest.json")
        if ex_out.get("exists"):
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Output directory 'outputs/{run_id}' already exists on Drive. Use `resume` instead.",
                exit_code=ExitCode.GUARDRAIL,
            )

        src_session = str(src_info["session"])
        src_gpu = str(src_info["gpu"])
        src_vm_born_at = str(src_info["vm_born_at"])
        claim_id = uuid.uuid4().hex
        src_dir = self._run_dir(source_run_key)
        src_state_path = src_dir / "run_state.json"
        claim_path = src_dir / HANDOFF_CLAIM_FILENAME
        my_dir = self._run_dir(state.run_key)
        ack_path = my_dir / HANDOFF_ACK_FILENAME
        rejected_path = my_dir / HANDOFF_REJECTED_FILENAME
        abort_sentinel = my_dir / "ABORT"

        # Clean any stale ack/rejected files in our own run dir
        for p in (ack_path, rejected_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

        # Persist current.session=S + live heartbeat (protects S across handoff boundary in sweep_orphans)
        # WITHOUT setting teardown.required=True or arming Layer 1/2 stop hooks!
        state.data["current"] = {
            "attempt": 1,
            "session": src_session,
            "gpu": src_gpu,
            "run_id": run_id,
            "vm_born_at": src_vm_born_at,
            "active_job": None,
            "active_step": None,
        }
        state.data["handoff"] = {
            "role": "claimant",
            "from_run_key": source_run_key,
            "claim_id": claim_id,
            "phase": "claiming",
            "session": src_session,
            "gpu": src_gpu,
            "claimed_at": utc_now_iso(),
        }
        state.touch_heartbeat(save=True)

        claim_payload = {
            "schema_version": 1,
            "claim_id": claim_id,
            "donor_run_key": source_run_key,
            "run2_key": state.run_key,
            "run2_pid": os.getpid(),
            "run2_host": socket.gethostname(),
            "session": src_session,
            "gpu": src_gpu,
            "colab_config": claimant_cfg,
            "claimed_at": utc_now_iso(),
        }
        try:
            create_claim_exclusive(
                claim_path,
                claim_payload,
                state_root=self.state_root,
                pid_alive=self.pid_alive,
            )
        except Exception:
            state.data["current"] = None
            state.data["handoff"]["phase"] = "claim_failed"
            state.save()
            raise

        self._maybe_fault("HANDOFF_CLAIMED")
        msg = (
            f"[mlr] Claimed live VM '{src_session}' ({src_gpu}) from '{source_run_key}' "
            f"(source_state={src_info['source_state']}, claim_id={claim_id[:8]}); waiting for HANDOFF_ACK..."
        )
        if obs is not None:
            obs.log_info(msg)
        if self.status_callback:
            self.status_callback(msg)

        poll_s = min(HANDOFF_POLL_INTERVAL_S, max(0.0, self.handoff_poll_interval_s))
        wait_start_mono = self.clock_fn()
        wait_timeout_s = float(self.handoff_wait_timeout_s)
        local_host = socket.gethostname()

        try:
            while True:
                if abort_sentinel.exists():
                    raise RunnerError(
                        ErrorClass.GUARDRAIL,
                        "aborted via cooperative ABORT sentinel while waiting for VM handoff",
                        exit_code=ExitCode.GUARDRAIL,
                        retryable=False,
                        details={"aborted": True},
                    )

                if rejected_path.exists():
                    _ex, rej_data, _err = read_json_file_retry(rejected_path, retries=3, delay_s=0.02)
                    rej_reason = str((rej_data or {}).get("reason") or "donor rejected handoff claim")
                    try:
                        rejected_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise RunnerError(
                        ErrorClass.GUARDRAIL,
                        f"VM handoff from '{source_run_key}' rejected: {rej_reason}",
                        exit_code=ExitCode.GUARDRAIL,
                        retryable=False,
                        details={"donor_run_key": source_run_key, "reason": rej_reason},
                    )

                if ack_path.exists():
                    a_ex, ack_data, _a_err = read_json_file_retry(ack_path, retries=3, delay_s=0.02)
                    if a_ex and isinstance(ack_data, dict):
                        if (
                            str(ack_data.get("claim_id") or "") == claim_id
                            and str(ack_data.get("donor_run_key") or "") == source_run_key
                            and str(ack_data.get("session") or "") == src_session
                            and str(ack_data.get("gpu") or "").strip().upper() == src_gpu
                        ):
                            # Final pre-arm check: ensure donor hasn't simultaneously rejected or left HANDOFF_WAIT
                            if rejected_path.exists():
                                continue
                            donor_check = StateStore.load(src_state_path)
                            donor_ho = donor_check.data.get("handoff") or {}
                            if (
                                donor_check.state != RunState.HANDOFF_WAIT
                                or str(donor_ho.get("claim_id") or "") != claim_id
                            ):
                                raise RunnerError(
                                    ErrorClass.GUARDRAIL,
                                    f"Donor '{source_run_key}' left HANDOFF_WAIT (state={donor_check.state.value}) before arming.",
                                    exit_code=ExitCode.GUARDRAIL,
                                    retryable=False,
                                )
                            ack_vm_born = str(ack_data.get("vm_born_at") or src_vm_born_at)
                            vm_age_h = max(
                                0.0, (self.wall_now_fn() - parse_iso_utc(ack_vm_born)).total_seconds()
                            ) / 3600.0
                            eff_rot_ceil_h = min(float(plan.session_max_hours), HARD_SESSION_ROTATION_CEILING_H)
                            if (eff_rot_ceil_h - vm_age_h) < MIN_HANDOFF_SESSION_HEADROOM_H:
                                raise RunnerError(
                                    ErrorClass.GUARDRAIL,
                                    f"Refusing ACK from '{source_run_key}': remaining 24h headroom "
                                    f"({eff_rot_ceil_h - vm_age_h:.2f}h) < {MIN_HANDOFF_SESSION_HEADROOM_H:.1f}h "
                                    f"(effective ceiling={eff_rot_ceil_h:.2f}h).",
                                    exit_code=ExitCode.GUARDRAIL,
                                    retryable=False,
                                )
                            # Atomic single-winner consumption of HANDOFF_ACK.json (prevents timeout boundary race):
                            # if Donor already retracted ACK via claim_request_file, abort cleanly without arming!
                            ack_claimed, claimed_payload = claim_request_file(ack_path)
                            if not ack_claimed:
                                if rejected_path.exists():
                                    continue
                                raise RunnerError(
                                    ErrorClass.GUARDRAIL,
                                    f"HANDOFF_ACK.json from '{source_run_key}' was retracted by donor before arming.",
                                    exit_code=ExitCode.GUARDRAIL,
                                    retryable=False,
                                )
                            if (
                                not isinstance(claimed_payload, dict)
                                or claimed_payload.get("_corrupt")
                                or str(claimed_payload.get("claim_id") or "") != claim_id
                            ):
                                raise RunnerError(
                                    ErrorClass.GUARDRAIL,
                                    f"Consumed HANDOFF_ACK.json from '{source_run_key}' was invalid or claim_id mismatched.",
                                    exit_code=ExitCode.GUARDRAIL,
                                    retryable=False,
                                )
                            return {
                                **claimed_payload,
                                "claim_id": claim_id,
                                "claim_path": str(claim_path),
                                "ack_path": str(ack_path),
                                "armed_path": str(src_dir / HANDOFF_ARMED_FILENAME),
                                "vm_born_at": ack_vm_born,
                            }

                # Monitor donor run liveness so claimant fails fast if donor fails/terminates/dies/rotates
                try:
                    donor_st = StateStore.load(src_state_path)
                except Exception as exc:
                    raise RunnerError(
                        ErrorClass.NOT_FOUND,
                        f"Source run '{source_run_key}' state became unreadable while waiting for handoff: {exc}",
                        exit_code=ExitCode.NOT_FOUND,
                    ) from exc

                if donor_st.state in TERMINAL_STATES or donor_st.state == RunState.TEARDOWN:
                    # One last check in case ACK arrived right before state transition
                    if ack_path.exists() or rejected_path.exists():
                        continue
                    raise RunnerError(
                        ErrorClass.GUARDRAIL,
                        f"Source run '{source_run_key}' entered '{donor_st.state.value}' without granting handoff.",
                        exit_code=ExitCode.GUARDRAIL,
                        retryable=False,
                    )

                donor_lock = donor_st.data.get("lock") or {}
                d_pid = donor_lock.get("pid")
                d_host = donor_lock.get("host")
                if donor_st.is_lock_expired(max_age_s=600.0, now=self.wall_now_fn()) or (
                    d_pid is None or ((not d_host or str(d_host) == local_host) and not self.pid_alive(int(d_pid)))
                ):
                    raise RunnerError(
                        ErrorClass.NOT_FOUND,
                        f"Source run '{source_run_key}' owner process (pid={d_pid}) died before handoff.",
                        exit_code=ExitCode.NOT_FOUND,
                        retryable=False,
                    )

                donor_cur = donor_st.data.get("current") or {}
                donor_cur_sess = str(donor_cur.get("session") or "")
                if donor_cur_sess and donor_cur_sess != src_session:
                    raise RunnerError(
                        ErrorClass.GUARDRAIL,
                        f"Source run '{source_run_key}' switched sessions ({src_session} -> {donor_cur_sess}) before handoff.",
                        exit_code=ExitCode.GUARDRAIL,
                        retryable=False,
                    )

                if wait_timeout_s > 0 and (self.clock_fn() - wait_start_mono) >= wait_timeout_s:
                    raise RunnerError(
                        ErrorClass.WAIT_TIMEOUT,
                        f"Timed out after {wait_timeout_s:.0f}s waiting for VM handoff from '{source_run_key}'.",
                        exit_code=ExitCode.WAIT_TIMEOUT,
                        retryable=True,
                    )

                state.touch_heartbeat()
                self.sleep_fn(poll_s)
        except BaseException:
            # Never armed Layer 1/2 hooks -> release our claim and clear current.session without touching donor VM!
            release_claim_if_owned(claim_path, claim_id)
            state.data["current"] = None
            if isinstance(state.data.get("handoff"), dict):
                state.data["handoff"]["phase"] = "aborted_pre_ack"
            state.save()
            raise

    def _collect_outputs(
        self,
        *,
        plan: ExperimentPlan,
        state: StateStore,
        ledger: CULedger,
        executor: StepExecutor,
        session: str,
        gpu: str,
        run_id: str,
        vm_info: dict[str, Any],
        effective_venv: str | None,
        target_status: str,
    ) -> bool:
        """COLLECTING stage: stop watchers, build manifest on VM, push out/ & ckpt/, verify manifest on Drive."""
        self._maybe_fault("COLLECTING")
        executor.stop_all_watchers_and_jobs(session)

        commit_meta: dict[str, Any] = {
            "sha": state.data["commit"]["sha"],
            "branch": state.data["commit"]["branch"],
            "dirty": state.data["commit"]["dirty"],
            "patch_sha256": state.data["commit"]["patch_sha256"],
            "code_snapshot_sha256": (state.data.get("stage0", {}).get("code_snapshot") or {}).get("sha256"),
        }
        if state.data["commit"].get("initial_sha") is not None:
            commit_meta["initial_sha"] = state.data["commit"]["initial_sha"]
        if state.data.get("code_revisions"):
            commit_meta["code_revisions"] = list(state.data["code_revisions"])
        if state.data.get("mixed_code_revisions") or len(state.data.get("code_revisions") or []) > 1:
            commit_meta["mixed_code_revisions"] = bool(state.data.get("mixed_code_revisions", False))

        manifest_meta = {
            "schema_version": 1,
            "run_id": run_id,
            "run_key": state.run_key,
            "task": plan.task,
            "status": target_status,
            "created_at": state.data["state_history"][0]["ts"],
            "finished_at": utc_now_iso(),
            "commit": commit_meta,
            "gpu": {
                "requested_priority": list(plan.gpu_priority),
                "acquired": gpu,
                "nvidia_smi_name": vm_info.get("gpu"),
                "driver": vm_info.get("driver"),
                "cuda": vm_info.get("cuda"),
                "gpu_history": list(state.data.get("gpu_history") or [gpu]),
            },
            "env": {
                "python": vm_info.get("python"),
                "torch": None,
                "transformers": None,
                "pip_freeze_sha256": (state.data.get("env") or {}).get("pip_freeze_sha256"),
                "snapshot": plan.env_snapshot,
                "offline": {
                    "HF_HUB_OFFLINE": "1",
                    "HF_DATASETS_OFFLINE": "1",
                    "TRANSFORMERS_OFFLINE": "1",
                },
            },
            "inputs": [
                {
                    "alias": alias,
                    "id": meta["id"],
                    "revision_sha": meta["revision_sha"],
                    "drive_path": meta["drive_path"],
                    "tree_sha256": None,
                }
                for alias, meta in (state.data.get("stage0", {}).get("inputs") or {}).items()
            ],
            # S4: Read io_quiet_verified from persisted step marker metadata, never inferred
            "steps": [
                {
                    "id": st.id,
                    "status": state.data["steps"][st.id]["status"],
                    "attempts": state.data["steps"][st.id]["attempts"],
                    "io_policy": st.io,
                    "io_quiet_verified": bool(state.data["steps"][st.id].get("io_quiet_verified", False)),
                    **(
                        {"code_sha": state.data["steps"][st.id]["code_sha"]}
                        if state.data["steps"][st.id].get("code_sha")
                        else {}
                    ),
                }
                for st in plan.steps
            ],
            "cu": ledger.summarize_total(),
            "files": [],
            "reproduce": {
                "plan": "scripts/plan.toml",
                "commands": "scripts/commands.sh",
            },
            "numerics_lock": state.data.get("numerics_lock"),
            "gpu_decision": plan.gpu_decision,
            "attempts": list(state.data.get("attempts") or []),
            **(
                {"reused_vm_from": state.data["reused_vm_from"]}
                if state.data.get("reused_vm_from")
                else {}
            ),
        }

        ctrl_delay = 5.0 if self.poll_interval_s > 0 else 0.0
        meta_vm_path = f"{VM_MLR_ROOT}/manifest_meta.json"
        _retry_control(
            lambda: self.operator.upload_text_file(
                session,
                meta_vm_path,
                json.dumps(manifest_meta, indent=2, ensure_ascii=False),
                mode=0o644,
            ),
            label="collect.upload_manifest_meta",
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        py_bin = f"{effective_venv.rstrip('/')}/bin/python" if effective_venv else "python3"
        build_cmd = (
            f"{shlex.quote(py_bin)} {shlex.quote(VM_STEP_SCRIPT)} "
            f"--build-manifest --out-dir {shlex.quote(f'{VM_MLR_ROOT}/out/{run_id}')} "
            f"--meta-json {shlex.quote(meta_vm_path)}"
        )
        _retry_control(
            lambda: self.operator.job_launch(
                session=session,
                job="build-manifest",
                cmd=build_cmd,
                cwd=VM_CODE_DIR,
                base_dir=VM_JOBS_DIR,
            ),
            label="collect.job_launch(build-manifest)",
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        wait_res = _retry_control(
            lambda: self.operator.job_wait(
                session=session,
                job="build-manifest",
                poll="5s",
                max_wait="10m",
                base_dir=VM_JOBS_DIR,
            ),
            label="collect.job_wait(build-manifest)",
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        # B4: Verify build-manifest succeeded!
        _assert_job_wait_ok(wait_res, "build-manifest")

        _retry_control(
            lambda: self.bridge.push(session, src_vm=f"{VM_MLR_ROOT}/out/{run_id}", dest_drive_rel=f"outputs/{run_id}"),
            label="collect.push_outputs",
            max_attempts=4,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )

        try:
            _retry_control(
                lambda: self.bridge.push(session, src_vm=VM_CKPT_DIR, dest_drive_rel=f"ckpt/{state.run_key}"),
                label="collect.push_ckpt",
                max_attempts=3,
                base_delay_s=ctrl_delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )
        except RunnerError as exc:
            obs = self._obs()
            if obs is not None:
                obs.record_swallowed_error(
                    "collect.push_ckpt", exc, fallback="continue_verify_manifest", meta={"run_key": state.run_key}
                )

        ex = _retry_control(
            lambda: self.bridge.drive_exists(f"outputs/{run_id}/manifest.json"),
            label="collect.verify_manifest",
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        return bool(ex.get("exists"))

    def _teardown(
        self,
        *,
        state: StateStore,
        ledger: CULedger,
        session: str | None,
        attempt_num: int,
        gpu: str | None,
        final_state: RunState,
        note: str = "",
        exc: BaseException | None = None,
        hb_handle: HeartbeatHandle | None = None,
    ) -> None:
        """Stage 2 TEARDOWN: guaranteed `operator.stop --verify`, usage settle, terminal transition."""
        if state.state != RunState.TEARDOWN and state.state not in TERMINAL_STATES:
            state.transition(RunState.TEARDOWN, note=note or "entering teardown")

        # Best-effort reject any pre-queued handoff claimant if donor entered TEARDOWN without handing off
        try:
            td_claim_path = self._run_dir(state.run_key) / HANDOFF_CLAIM_FILENAME
            if td_claim_path.exists():
                _ex_td, c_td, _err_td = read_json_file_retry(td_claim_path, retries=2, delay_s=0.02)
                if isinstance(c_td, dict):
                    rk2_td = str(c_td.get("run2_key") or "").strip()
                    cid_td = str(c_td.get("claim_id") or "").strip() or None
                    if is_safe_run_key(rk2_td):
                        r2_dir_td = self._run_dir(rk2_td)
                        if r2_dir_td.is_dir():
                            write_handoff_json(
                                r2_dir_td / HANDOFF_REJECTED_FILENAME,
                                {
                                    "schema_version": 1,
                                    "donor_run_key": state.run_key,
                                    "run2_key": rk2_td,
                                    "claim_id": cid_td,
                                    "reason": f"donor entered TEARDOWN ({final_state.value}): {note or 'no handoff'}",
                                    "rejected_at": utc_now_iso(),
                                },
                            )
                    if cid_td:
                        release_claim_if_owned(td_claim_path, cid_td)
        except Exception:
            pass

        ledger.append("teardown_start", attempt=attempt_num, session=session, gpu=gpu, note=note)

        if session:
            # Best-effort credential scrub on VM before stopping runtime (never blocks/fails teardown)
            if hasattr(self.operator, "exec_code"):
                try:
                    self.operator.exec_code(
                        session,
                        (
                            "import os\n"
                            "for _p in ('/tmp/cdb/drive_oauth.json', '/tmp/cdb_drive_oauth.json', "
                            "'/tmp/cdb/drive_token.json', '/tmp/cdb/drive_token.lock'):\n"
                            "    try:\n"
                            "        os.remove(_p)\n"
                            "    except OSError:\n"
                            "        pass\n"
                        ),
                        timeout=15.0,
                    )
                except Exception as clean_exc:
                    obs_clean = self._obs()
                    if obs_clean is not None:
                        obs_clean.record_swallowed_error(
                            "teardown.clean_drive_oauth",
                            clean_exc,
                            fallback="proceed_to_operator_stop",
                            meta={"session": session},
                        )

            stop_res = self.operator.stop(session, verify=True)
            if not stop_res.get("verified", True):
                state.data["teardown"]["done"] = False
                state.save()
                obs_td = self._obs()
                if obs_td is not None:
                    obs_td.log_error(f"TEARDOWN FAILED: session '{session}' could not be verified stopped!")
                raise RunnerError(
                    ErrorClass.TRANSIENT,
                    f"TEARDOWN FAILED: session '{session}' could not be verified stopped!",
                    exit_code=ExitCode.TRANSIENT,
                    retryable=True,
                )
            usage_after = stop_res.get("usage_after") or {}
            ledger.append(
                "stopped",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                balance=usage_after.get("balance"),
                rate_per_hr=usage_after.get("rate_per_hr"),
                active_assignments=usage_after.get("active_assignments"),
                own_sessions=0,
            )

            obs_td = self._obs()
            ext_active = int(usage_after.get("active_assignments") or 0)
            ext_rate = float(usage_after.get("rate_per_hr") or 0.0)
            if ext_active > 0 and ext_rate > 0.0:
                # Other parallel/external VMs are still running on this account (rate_per_hr will not drop to 0);
                # do not stall TEARDOWN for 10 min waiting for an impossible zero-rate settle.
                settled = {**usage_after, "settled": False, "waited_s": 0.0, "reason": "external_active_assignments"}
            else:
                try:
                    settled = settle_usage(
                        self.operator.usage,
                        poll_interval_s=self.settle_poll_s,
                        min_stable_s=self.settle_min_stable_s,
                        max_wait_s=self.settle_max_wait_s,
                        sleep_fn=self.sleep_fn,
                        clock_fn=self.clock_fn,
                    )
                except RunnerError as settle_exc:
                    if obs_td is not None:
                        obs_td.record_swallowed_error(
                            "teardown.settle_usage",
                            settle_exc,
                            fallback="use_stop_usage_after",
                            meta={"session": session},
                        )
                    settled = {**usage_after, "settled": False, "waited_s": 0.0, "reason": "settle_usage_error"}
            ledger.append(
                "settled",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                balance=settled.get("balance"),
                rate_per_hr=settled.get("rate_per_hr"),
                active_assignments=settled.get("active_assignments"),
                own_sessions=0,
                note=(
                    f"settled={settled.get('settled')} waited_s={settled.get('waited_s')}"
                    + (f" reason={settled.get('reason')}" if settled.get("reason") else "")
                ),
            )
            att_record: dict[str, Any] | None = None
            for att in state.data.get("attempts", []):
                if att["attempt"] == attempt_num:
                    att["released_at"] = utc_now_iso()
                    att["cu_after"] = settled.get("balance")
                    att["end_reason"] = final_state.value.lower()
                    att_record = att
            # B5: Solidify prior_attempts upon attempt completion (freezing attributed CU & raw account delta)
            cu_d = state.data["cu"]
            cu_mode = str(cu_d.get("mode") or "per_vm")
            frozen_own = (
                float(cu_d["consumed_total"])
                if cu_mode == "strict_account"
                else float(
                    cu_d.get("consumed_own_est")
                    if cu_d.get("consumed_own_est") is not None
                    else (cu_d.get("consumed_total") or 0.0)
                )
            )
            cu_d["consumed_prior_attempts"] = frozen_own
            cu_d["account_delta_prior_attempts"] = float(cu_d.get("account_delta_total") or 0.0)
            cu_d["current_attempt_integrated_cu"] = 0.0
            cu_d["current_attempt_contaminated"] = False

            # Telemetry Hook 4: best-effort settled billing record (never interrupts teardown)
            # Skip billing upsert for reused VMs because cu_before was captured mid-VM without a zero-rate settle.
            if gpu and not (att_record and att_record.get("reused_vm_from")):
                lg_att = next((a for a in ledger.summarize_attempts() if int(a["attempt"]) == int(attempt_num)), {})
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
                official_rate = lg_att.get("official_rate_per_hr") or (att_record.get("official_rate_per_hr") if att_record else None)
                safe_upsert_telemetry(
                    self.state_root,
                    {
                        "ts": (att_record.get("acquired_at") if att_record else None) or utc_now_iso(),
                        "run_key": state.run_key,
                        "attempt": attempt_num,
                        "gpu": gpu,
                        "nvidia_smi": att_record.get("nvidia_smi_name") if att_record else None,
                        "gpu_hours": gpu_hours,
                        "cu_burned": cu_burned,
                        "cu_per_hr": cu_per_hr,
                        "official_rate_per_hr": official_rate,
                        "settled": bool(settled.get("settled", False)),
                        "contaminated": bool(ledger.contaminated or state.data["cu"].get("contaminated")),
                        "outcome": final_state.value.lower(),
                    },
                )

        # Stop heartbeat thread BEFORE terminal transition, lock release, and Drive mirror
        # so the background thread cannot race with rclone/diagnose reading run_state.json on Windows (WinError 5).
        if hb_handle is not None:
            hb_handle.stop()
        state.data["teardown"]["done"] = True
        state.data["teardown"]["verified_at"] = utc_now_iso()
        # Persist local terminal state (TEARDOWN -> DONE/FAILED/ABORTED) + release lock BEFORE
        # any best-effort Drive uploads (_mirror_state / _upload_diagnostics), so transient upload
        # stalls can never leave local run_state.json stuck in TEARDOWN.
        state.transition(final_state, note=note or f"completed ({final_state.value})")
        state.release_lock()
        obs = self._obs()
        if obs is not None:
            obs.record_run_end(
                final_state=final_state.value,
                note=note or f"completed ({final_state.value})",
                exc=exc,
                cu_summary=ledger.summarize_total(),
            )
            if exc is not None and obs.is_bound:
                try:
                    setattr(exc, "_mlr_logged_to_run", True)
                except Exception:
                    pass
        self._mirror_state(state, ledger)
        self._upload_diagnostics(state, final_state, obs)

    def _reconcile_steps_from_drive(self, plan: ExperimentPlan, state: StateStore) -> None:
        """Drive `steps/<id>.json` is the single source of truth for completed steps (R3).

        O2: Any step reset by a hot-patch revision (`patched_before_step <= step_idx`) requires a Drive
        marker whose `code_sha` matches a revision >= that hot-patch; stale rev0 markers are ignored.
        """
        cur = state.data.get("current") or {}
        run_id = cur.get("run_id")
        step_ids = [s.id for s in plan.steps]
        code_revs = state.data.get("code_revisions") or []

        def _required_shas_for_step(idx: int) -> set[str] | None:
            latest_reset_rev: int | None = None
            for rev in code_revs:
                rev_num = int(rev.get("rev") or 0)
                if rev_num <= 0:
                    continue
                pbs = rev.get("patched_before_step")
                if pbs and pbs in step_ids and step_ids.index(pbs) <= idx:
                    if latest_reset_rev is None or rev_num > latest_reset_rev:
                        latest_reset_rev = rev_num
            if latest_reset_rev is None:
                return None
            return {
                str(r.get("sha"))
                for r in code_revs
                if int(r.get("rev") or 0) >= latest_reset_rev and r.get("sha")
            }

        for idx, st in enumerate(plan.steps):
            st_entry = state.data["steps"][st.id]
            check_run_id = st_entry.get("run_id") or run_id
            if not check_run_id:
                if st_entry["status"] == "running":
                    st_entry["status"] = "pending"
                continue
            rel = f"outputs/{check_run_id}/steps/{st.id}.json"
            req_shas = _required_shas_for_step(idx)
            try:
                ex = self.bridge.drive_exists(rel)
                if ex.get("exists"):
                    cat = self.bridge.drive_cat(rel)
                    marker = json.loads(cat.get("content") or "{}")
                    if marker.get("status") == "done":
                        marker_sha = str(marker.get("code_sha") or "")
                        if req_shas is not None and marker_sha not in req_shas:
                            # O2: Stale pre-patch marker on Drive -> keep step pending so rev1 re-runs cleanly!
                            if st_entry["status"] in ("running", "done"):
                                st_entry["status"] = "pending"
                            continue
                        st_entry["status"] = "done"
                        st_entry["kind"] = st.kind
                        st_entry["marker"] = rel
                        st_entry["gpu"] = marker.get("gpu") or st_entry.get("gpu")
                        st_entry["io_quiet_verified"] = bool(marker.get("io_quiet_verified", False))
                        if marker.get("duration_s") is not None:
                            st_entry["duration_s"] = marker.get("duration_s")
                        if marker.get("code_sha"):
                            st_entry["code_sha"] = str(marker["code_sha"])
                        if isinstance(marker.get("outputs"), list):
                            st_entry["outputs"] = [
                                str(o["path"]) for o in marker["outputs"] if isinstance(o, dict) and o.get("path")
                            ]
                        if isinstance(marker.get("gpu_metrics"), dict):
                            st_entry["gpu_metrics"] = marker["gpu_metrics"]
                        continue
            except (RunnerError, json.JSONDecodeError) as exc:
                obs = self._obs()
                if obs is not None:
                    obs.record_swallowed_error(
                        "resume.reconcile_step",
                        exc,
                        fallback="treat_step_pending",
                        meta={"step": st.id, "path": rel},
                    )
            if st_entry["status"] == "running":
                st_entry["status"] = "pending"
        state.save()

    def _next_pending_segment(self, plan: ExperimentPlan, state: StateStore) -> StepSegment | None:
        for seg in plan.build_segments():
            if any(state.data["steps"][st.id]["status"] != "done" for st in seg.steps):
                return seg
        return None

    def _effective_numerics_for_segment(
        self, plan: ExperimentPlan, state: StateStore, segment: StepSegment | None
    ) -> tuple[dict[str, Any] | None, str]:
        allow_change = plan.numerics.allow_change if plan.numerics else "never"
        lock = state.data.get("numerics_lock")
        if not isinstance(lock, dict) or not lock:
            lock = plan.numerics.initial_lock() if plan.numerics else None
        if (
            allow_change == "eval_only"
            and segment is not None
            and all(st.kind in ("eval", "bench_latency", "bench_throughput") for st in segment.steps)
        ):
            return None, allow_change
        return lock, allow_change

    def _resolve_acquire_candidates(
        self,
        plan: ExperimentPlan,
        state: StateStore,
        segment: StepSegment | None,
        gpu_override: list[str] | None,
    ) -> tuple[GpuProfileSpec, list[str], dict[str, float]]:
        profile = plan.profile_for_name(segment.profile_name if segment else None)
        raw_candidates = list(gpu_override) if gpu_override else profile.all_gpus()
        num_lock, allow_change = self._effective_numerics_for_segment(plan, state, segment)
        excluded = set(state.data.get("excluded_gpus") or [])
        filtered = filter_compatible_gpus(
            raw_candidates,
            requires=plan.requires,
            numerics_lock=num_lock,
            excluded_gpus=excluded,
            allow_numerics_change=allow_change,
        )
        if not filtered:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"No compatible GPUs available for profile '{profile.name}' after applying "
                f"[requires], numerics_lock={num_lock}, and excluded_gpus={sorted(excluded)}.",
                exit_code=ExitCode.GUARDRAIL,
                details={
                    "profile": profile.name,
                    "candidates": raw_candidates,
                    "numerics_lock": num_lock,
                    "excluded_gpus": sorted(excluded),
                },
            )
        unlock_map = {} if gpu_override else profile.unlock_map(filtered)
        return profile, filtered, unlock_map

    def _should_handover_segment(
        self,
        *,
        current_gpu: str,
        next_segment: StepSegment,
        plan: ExperimentPlan,
        state: StateStore,
    ) -> bool:
        """Decide at a segment boundary whether to reuse current GPU or perform a planned handover (Stage 3)."""
        next_profile = plan.profile_for_name(next_segment.profile_name)
        num_lock, allow_change = self._effective_numerics_for_segment(plan, state, next_segment)
        excluded = set(state.data.get("excluded_gpus") or [])
        next_pool = filter_compatible_gpus(
            next_profile.all_gpus(),
            requires=plan.requires,
            numerics_lock=num_lock,
            excluded_gpus=excluded,
            allow_numerics_change=allow_change,
        )
        cur_upper = current_gpu.strip().upper()
        if cur_upper not in next_pool:
            return True
        if next_segment.switch_policy != "cheapest-est":
            return False

        # cheapest-est heuristic: compare stay cost vs target cost + 10-min cold start overhead
        est_hours = sum(max(0.25, float(st.timeout_min) / 60.0 * 0.5) for st in next_segment.steps)
        if est_hours < 1.0:
            return False
        cur_spec = resolve_gpu_spec(cur_upper)
        stay_cost = est_hours * cur_spec.rate_cu_per_hr
        best_gpu = min(
            next_pool,
            key=lambda g: resolve_gpu_spec(g).rate_cu_per_hr / max(0.05, resolve_gpu_spec(g).rel_throughput),
        )
        if best_gpu == cur_upper:
            return False
        best_spec = resolve_gpu_spec(best_gpu)
        est_target_h = est_hours * (cur_spec.rel_throughput / max(0.05, best_spec.rel_throughput))
        cold_start_cost = (10.0 / 60.0) * best_spec.rate_cu_per_hr
        switch_cost = est_target_h * best_spec.rate_cu_per_hr + cold_start_cost
        return switch_cost < stay_cost * 0.90

    def _release_session_for_reacquire(
        self,
        *,
        state: StateStore,
        executor: StepExecutor,
        session: str | None,
        attempt_num: int,
        end_reason: str,
        sync_run_id: str | None = None,
    ) -> None:
        """Stop watchers, sync optional outputs/ckpt, stop VM with control retry, solidify CU, and reset executor."""
        ctrl_delay = 5.0 if self.poll_interval_s > 0 else 0.0
        if session and sync_run_id:
            # CRITICAL-2: Stop background watchers/jobs BEFORE final push to avoid racing with rclone sync
            executor.stop_all_watchers_and_jobs(session)
            try:
                _retry_control(
                    lambda: self.bridge.push(
                        session,
                        src_vm=f"{VM_MLR_ROOT}/out/{sync_run_id}",
                        dest_drive_rel=f"outputs/{sync_run_id}",
                    ),
                    label=f"{end_reason}.push_outputs",
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
            except RunnerError as exc:
                obs = self._obs()
                if obs is not None:
                    obs.record_swallowed_error(
                        "reacquire.push_outputs",
                        exc,
                        fallback="continue_reacquire",
                        meta={"end_reason": end_reason, "run_id": sync_run_id},
                    )
            try:
                _retry_control(
                    lambda: self.bridge.push(session, src_vm=VM_CKPT_DIR, dest_drive_rel=f"ckpt/{state.run_key}"),
                    label=f"{end_reason}.push_ckpt",
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
            except RunnerError as exc:
                obs = self._obs()
                if obs is not None:
                    obs.record_swallowed_error(
                        "reacquire.push_ckpt",
                        exc,
                        fallback="continue_reacquire",
                        meta={"end_reason": end_reason, "run_key": state.run_key},
                    )
        if session:
            stop_res = _retry_control(
                lambda: self.operator.stop(session, verify=True),
                label=f"{end_reason}.stop({session})",
                max_attempts=3,
                base_delay_s=ctrl_delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )
            executor.reset_session_state()
            att_record: dict[str, Any] | None = None
            for att in state.data["attempts"]:
                if att["attempt"] == attempt_num:
                    att["released_at"] = utc_now_iso()
                    att["end_reason"] = end_reason
                    att_record = att
            cu_d = state.data["cu"]
            cu_mode = str(cu_d.get("mode") or "per_vm")
            frozen_own = (
                float(cu_d["consumed_total"])
                if cu_mode == "strict_account"
                else float(
                    cu_d.get("consumed_own_est")
                    if cu_d.get("consumed_own_est") is not None
                    else (cu_d.get("consumed_total") or 0.0)
                )
            )
            cu_d["consumed_prior_attempts"] = frozen_own
            cu_d["account_delta_prior_attempts"] = float(cu_d.get("account_delta_total") or 0.0)
            cu_d["current_attempt_integrated_cu"] = 0.0
            cu_d["current_attempt_contaminated"] = False
            state.save()

            # Telemetry Hook 3: best-effort update on preempted / session_rotate / planned_handover / incompatible_gpu
            if att_record and att_record.get("gpu") and not att_record.get("reused_vm_from"):
                gpu_hours: float | None = None
                if att_record.get("acquired_at") and att_record.get("released_at"):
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
                usage_after = (stop_res or {}).get("usage_after") or {}
                cu_after = usage_after.get("balance")
                cu_burned: float | None = None
                cu_per_hr: float | None = None
                settled_flag = False
                if (
                    cu_after is not None
                    and float(usage_after.get("rate_per_hr") or 0.0) == 0.0
                    and att_record.get("cu_before") is not None
                ):
                    cu_burned = round(max(0.0, float(att_record["cu_before"]) - float(cu_after)), 4)
                    if gpu_hours and gpu_hours > 0:
                        cu_per_hr = round(cu_burned / gpu_hours, 4)
                    settled_flag = True
                safe_upsert_telemetry(
                    self.state_root,
                    {
                        "ts": att_record.get("acquired_at") or utc_now_iso(),
                        "run_key": state.run_key,
                        "attempt": attempt_num,
                        "gpu": att_record["gpu"],
                        "nvidia_smi": att_record.get("nvidia_smi_name"),
                        "gpu_hours": gpu_hours,
                        "cu_burned": cu_burned,
                        "cu_per_hr": cu_per_hr,
                        "official_rate_per_hr": att_record.get("official_rate_per_hr"),
                        "settled": settled_flag,
                        "contaminated": bool(state.data["cu"].get("contaminated")),
                        "outcome": end_reason,
                    },
                )

    def run(
        self,
        plan: ExperimentPlan,
        *,
        allow_dirty: bool = False,
        create_branch: bool = False,
        push_branch: bool = False,
        dry_run: bool = False,
        resume_state: StateStore | None = None,
        force_resume: bool = False,
        gpu_override: list[str] | None = None,
        skip_local_smoke: bool = False,
        reuse_vm_from: str | None = None,
        launch_overrides: dict[str, Any] | None = None,
        resume_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a full (or resumed) experiment run with 5-layer GPU teardown guarantee."""
        obs = self.observer or RunObserver(state_root=self.state_root, clock_fn=self.clock_fn)
        with observer_scope(obs):
            return self._run_with_observer(
                plan,
                obs=obs,
                allow_dirty=allow_dirty,
                create_branch=create_branch,
                push_branch=push_branch,
                dry_run=dry_run,
                resume_state=resume_state,
                force_resume=force_resume,
                gpu_override=gpu_override,
                skip_local_smoke=skip_local_smoke,
                reuse_vm_from=reuse_vm_from,
                launch_overrides=launch_overrides,
                resume_overrides=resume_overrides,
            )

    def _run_with_observer(
        self,
        plan: ExperimentPlan,
        *,
        obs: RunObserver,
        allow_dirty: bool = False,
        create_branch: bool = False,
        push_branch: bool = False,
        dry_run: bool = False,
        resume_state: StateStore | None = None,
        force_resume: bool = False,
        gpu_override: list[str] | None = None,
        skip_local_smoke: bool = False,
        reuse_vm_from: str | None = None,
        launch_overrides: dict[str, Any] | None = None,
        resume_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        is_resume = resume_state is not None
        hb_handle: HeartbeatHandle | None = None
        pending_gpu_override: list[str] | None = (
            validate_gpu_priority(list(gpu_override)) if gpu_override else None
        )
        if is_resume and resume_state is not None:
            plan = restore_plan_from_state(plan, resume_state.data, explicit_overrides=resume_overrides)
        obs.log_info(
            f"Run start task={plan.task} resume={is_resume} dry_run={dry_run} "
            f"gpu_priority={list(plan.gpu_priority)} cu_budget={plan.cu_budget} "
            f"max_gpu_hours={plan.max_gpu_hours} report_every_s={self.report_every_s}"
        )

        def _hb_err_cb(exc: Exception) -> None:
            obs.record_swallowed_error("state.heartbeat", exc, fallback="continue_heartbeat")

        def _attach_state_obs(st: StateStore) -> None:
            st.set_transition_callback(lambda src, dst, note: obs.record_state(dst, from_state=src, note=note))

        if is_resume:
            state = resume_state
            # B10: Refuse resume if another live PID holds a fresh lock (unless --force)
            state.check_active_lock_conflict(force=force_resume)
            run_key = state.run_key
            run_dir = self._run_dir(run_key)
            obs.bind_run_dir(run_dir, run_key=run_key, is_resume=True)
            obs.set_context(state=state.state.value)
            _attach_state_obs(state)
            op_cfg = getattr(self.operator, "colab_config", None)
            if op_cfg:
                state.set_colab_config(op_cfg, save=False)
            if resume_overrides:
                cfg = state.data.setdefault("config", {})
                cfg["gpu_priority"] = list(plan.gpu_priority)
                cfg["cu_budget"] = float(plan.cu_budget)
                cfg["max_gpu_hours"] = float(plan.max_gpu_hours)
                cfg["on_step_fail"] = plan.on_step_fail
                cfg["hold_timeout_min"] = float(plan.hold_timeout_min)
                cfg["on_done"] = plan.on_done
                cfg["handoff_timeout_min"] = float(plan.handoff_timeout_min)
                resume_ts_iso = utc_now_iso()
                resume_ns = time.time_ns()
                cfg.setdefault("resume_overrides", []).append({"ts": resume_ts_iso, **dict(resume_overrides)})
                # Issue #3: Persist per-field suppression watermarks so even if initial claim of a stale
                # pre-resume BUDGET_OVERRIDE.json fails transiently (e.g. Windows lock), later ticks still
                # suppress stale pre-resume values while allowing brand-new post-resume `extend` calls!
                wms = cfg.setdefault("resume_override_watermarks", {})
                for ov_k in resume_overrides:
                    wms[str(ov_k)] = {"ts": resume_ts_iso, "ns": resume_ns}
                if isinstance(state.data.get("cu"), dict):
                    state.data["cu"]["budget"] = float(plan.cu_budget)
            state.touch_heartbeat()
            hb_handle = state.start_heartbeat_thread(
                interval_s=self.heartbeat_interval_s,
                error_callback=_hb_err_cb,
            )
            ledger = CULedger(run_dir / "cu_ledger.jsonl", run_key)
            # Apply any queued runtime `BUDGET_OVERRIDE.json` immediately on resume, while letting
            # explicit `resume` CLI overrides strictly win over stale pending fields!
            suppressed_resume_fields = set(resume_overrides.keys()) if resume_overrides else set()
            plan, _ = apply_budget_override_if_present(
                plan=plan,
                state=state,
                ledger=ledger,
                run_dir=run_dir,
                suppress_fields=suppressed_resume_fields,
                status_callback=self.status_callback,
                observer=obs,
            )
            self._reconcile_steps_from_drive(plan, state)
            if pending_gpu_override:
                state.record_gpu_override(pending_gpu_override)
                state.save()
        elif dry_run:
            # Bug 3 + Issue #8 fix: Completely isolate --dry-run in an ephemeral temp dir so it NEVER pollutes
            # `<state_root>/runs/<run_key>` or `<state_root>/tmp_patches`, NEVER mutates git branches
            # (`git switch -c`), NEVER pushes branches, and NEVER calls real orphan VM cleanup!
            repo_root = Path(getattr(self.git, "repo_dir", None) or Path.cwd()).resolve()
            with tempfile.TemporaryDirectory(prefix=f"mlr-dry-{plan.task[:24]}-") as dry_tmp:
                dry_dir = Path(dry_tmp)
                git_info = self.git.preflight_check(
                    task=plan.task,
                    allow_dirty=allow_dirty,
                    create_branch=create_branch,
                    patch_dir=dry_dir / "tmp_patches",
                    dry_run=True,
                )
                run_key = make_run_key(plan.task, git_info.short)
                state = StateStore.create_initial(
                    state_path=dry_dir / "run_state.json",
                    run_key=run_key,
                    task=plan.task,
                    commit_sha=git_info.sha,
                    commit_short=git_info.short,
                    branch=git_info.branch,
                    dirty=git_info.dirty,
                    patch_sha256=git_info.patch_sha256,
                    plan_sha256=plan.plan_sha256,
                    gpu_priority=list(plan.gpu_priority),
                    cu_budget=plan.cu_budget,
                    max_gpu_hours=plan.max_gpu_hours,
                    step_ids=[s.id for s in plan.steps],
                    colab_config=getattr(self.operator, "colab_config", None),
                    transfer_backend=plan.transfer_backend or getattr(self.bridge, "backend", "drive-api"),
                    cu_budget_mode=plan.cu_budget_mode,
                    min_account_balance=resolve_min_account_balance(plan.min_account_balance),
                    account_delta_cap=plan.account_delta_cap,
                )
                ledger = CULedger(dry_dir / "cu_ledger.jsonl", run_key)
                state.transition(RunState.PREFLIGHT, note="dry_run preflight checks")
                doc = self.operator.doctor()
                if not doc.get("healthy", True):
                    raise RunnerError(
                        ErrorClass.AUTH,
                        "operator doctor reported unhealthy environment",
                        exit_code=ExitCode.AUTH,
                        details=doc,
                    )
                usage0 = self.operator.usage()
                ledger.append(
                    "preflight",
                    attempt=0,
                    balance=usage0.get("balance"),
                    rate_per_hr=usage0.get("rate_per_hr"),
                    active_assignments=usage0.get("active_assignments"),
                    own_sessions=0,
                    note="dry_run (orphan cleanup skipped)",
                )
                handoff_preview: dict[str, Any] | None = None
                if reuse_vm_from:
                    handoff_preview = validate_source_for_claimant(
                        source_run_key=reuse_vm_from,
                        state_root=self.state_root,
                        plan=plan,
                        claimant_colab_config=getattr(self.operator, "colab_config", None),
                        claimant_repo_dir=repo_root,
                        gpu_override=pending_gpu_override,
                        now_dt=self.wall_now_fn(),
                        pid_alive=self.pid_alive,
                    )
                self._preflight_local_smoke(plan, state, ledger, skip=skip_local_smoke)
                state.release_lock()
                dry_out: dict[str, Any] = {
                    "run_key": run_key,
                    "dry_run": True,
                    "commit": state.data["commit"],
                    "plan": plan.to_dict(),
                    "state": state.state.value,
                    "orphan_cleanup_skipped": True,
                }
                if handoff_preview is not None:
                    dry_out["reuse_vm_from"] = reuse_vm_from
                    dry_out["handoff_check"] = handoff_preview
                return dry_out
        else:
            git_info = self.git.preflight_check(
                task=plan.task,
                allow_dirty=allow_dirty,
                create_branch=create_branch,
                patch_dir=self.state_root / "tmp_patches",
            )
            run_key = make_run_key(plan.task, git_info.short)
            run_dir = self._run_dir(run_key)
            existing_state_path = run_dir / "run_state.json"
            if existing_state_path.is_file():
                existing = StateStore.load(existing_state_path)
                if existing.state not in TERMINAL_STATES:
                    # P1-2: Refuse new `run` if an existing run with this run_key is non-terminal
                    raise RunnerError(
                        ErrorClass.GUARDRAIL,
                        f"Run '{run_key}' already exists in non-terminal state '{existing.state.value}'. "
                        f"Use `colab-ml-runner resume {run_key}` instead.",
                        exit_code=ExitCode.GUARDRAIL,
                        details={"run_key": run_key, "existing_state": existing.state.value},
                    )
                # P1-2: Archive terminal run directory so cu_ledger.jsonl and session names never collide
                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                archive_dir = run_dir.parent / f"{run_key}.archived-{ts}"
                suffix = 1
                while archive_dir.exists():
                    archive_dir = run_dir.parent / f"{run_key}.archived-{ts}-{suffix}"
                    suffix += 1
                run_dir.rename(archive_dir)
            run_dir.mkdir(parents=True, exist_ok=True)
            if plan.raw_toml_bytes():
                write_plan_copy(plan, run_dir / "plan.toml")
            obs.bind_run_dir(run_dir, run_key=run_key, is_resume=False)
            state = StateStore.create_initial(
                state_path=run_dir / "run_state.json",
                run_key=run_key,
                task=plan.task,
                commit_sha=git_info.sha,
                commit_short=git_info.short,
                branch=git_info.branch,
                dirty=git_info.dirty,
                patch_sha256=git_info.patch_sha256,
                plan_sha256=plan.plan_sha256,
                gpu_priority=list(plan.gpu_priority),
                cu_budget=plan.cu_budget,
                max_gpu_hours=plan.max_gpu_hours,
                step_ids=[s.id for s in plan.steps],
                colab_config=getattr(self.operator, "colab_config", None),
                transfer_backend=plan.transfer_backend or getattr(self.bridge, "backend", "drive-api"),
                cu_budget_mode=plan.cu_budget_mode,
                min_account_balance=resolve_min_account_balance(plan.min_account_balance),
                account_delta_cap=plan.account_delta_cap,
            )
            _attach_state_obs(state)
            repo_root = Path(getattr(self.git, "repo_dir", None) or Path.cwd()).resolve()
            req_sha = (
                compute_file_sha256(repo_root / plan.requirements_file)
                if plan.requirements_file
                else None
            )
            state.data["config"]["env_snapshot"] = plan.env_snapshot
            state.data["config"]["requirements_file"] = plan.requirements_file
            state.data["config"]["requirements_sha256"] = req_sha
            state.data["config"]["venv_path"] = plan.venv_path
            state.data["config"]["high_mem"] = bool(plan.high_mem)
            state.data["config"]["session_max_hours"] = float(plan.session_max_hours)
            state.data["config"]["on_step_fail"] = plan.on_step_fail
            state.data["config"]["hold_timeout_min"] = float(plan.hold_timeout_min)
            state.data["config"]["on_done"] = plan.on_done
            state.data["config"]["handoff_timeout_min"] = float(plan.handoff_timeout_min)
            if launch_overrides:
                state.data["config"]["launch_overrides"] = dict(launch_overrides)
            if plan.source_path is not None:
                try:
                    rel_plan = plan.source_path.resolve().relative_to(repo_root).as_posix()
                    state.data["config"]["plan_rel_path"] = rel_plan
                except Exception:
                    pass
            state.save()
            obs.record_state(RunState.INIT.value, from_state=None, note="initialized")
            if plan.numerics and plan.numerics.initial_lock():
                state.data["numerics_lock"] = plan.numerics.initial_lock()
                state.save()
            hb_handle = state.start_heartbeat_thread(
                interval_s=self.heartbeat_interval_s,
                error_callback=_hb_err_cb,
            )
            ledger = CULedger(run_dir / "cu_ledger.jsonl", run_key)

            # PREFLIGHT
            state.transition(RunState.PREFLIGHT, note="preflight checks")
            try:
                doc = self.operator.doctor()
                if not doc.get("healthy", True):
                    raise RunnerError(
                        ErrorClass.AUTH,
                        "operator doctor reported unhealthy environment",
                        exit_code=ExitCode.AUTH,
                        details=doc,
                    )
                usage0 = self.operator.usage()
                if usage0.get("balance") is not None:
                    state.data["cu"]["last_balance"] = float(usage0["balance"])
                    state.data["cu"]["last_check_ts"] = utc_now_iso()
                sweep_res = sweep_orphans(operator=self.operator, state_root=self.state_root, ledger=ledger)
                if sweep_res.get("contaminated"):
                    state.data["cu"]["contaminated"] = True

                ledger.append(
                    "preflight",
                    attempt=0,
                    balance=usage0.get("balance"),
                    rate_per_hr=usage0.get("rate_per_hr"),
                    active_assignments=usage0.get("active_assignments"),
                    own_sessions=0,
                    unstoppable_orphans=sweep_res.get("unstoppable_orphans"),
                )
                if ledger.contaminated:
                    state.data["cu"]["contaminated"] = True

                # Route A: 0-CU compatibility & liveness preflight when --reuse-vm-from is requested
                if reuse_vm_from:
                    validate_source_for_claimant(
                        source_run_key=reuse_vm_from,
                        state_root=self.state_root,
                        plan=plan,
                        claimant_colab_config=getattr(self.operator, "colab_config", None),
                        claimant_repo_dir=repo_root,
                        gpu_override=pending_gpu_override,
                        now_dt=self.wall_now_fn(),
                        pid_alive=self.pid_alive,
                    )

                # Step A: 0-CU local smoke (real ckpt / schema checks) before any GPU is acquired
                self._preflight_local_smoke(plan, state, ledger, skip=skip_local_smoke)

                if push_branch:
                    self.git.push_exp_branch(git_info.branch)
            except Exception as exc:
                hb_handle.stop()
                state.transition(RunState.FAILED, note="preflight failed")
                obs.record_run_end(final_state=RunState.FAILED.value, note="preflight failed", exc=exc)
                try:
                    setattr(exc, "_mlr_logged_to_run", True)
                except Exception:
                    pass
                state.release_lock()
                raise

            # STAGE 0
            try:
                self._run_stage0(plan, state, ledger)
            except Exception as exc:
                hb_handle.stop()
                state.transition(RunState.FAILED, note="stage0 failed")
                obs.record_run_end(final_state=RunState.FAILED.value, note="stage0 failed", exc=exc)
                try:
                    setattr(exc, "_mlr_logged_to_run", True)
                except Exception:
                    pass
                state.release_lock()
                raise

        # B8: On resume, handle early/terminal-adjacent states properly before entering Stage 1 loop
        if is_resume:
            if state.state in TERMINAL_STATES:
                hb_handle.stop()
                state.release_lock()
                obs.record_run_end(final_state=state.state.value, note="resume on already-terminal run")
                return {
                    "run_key": state.run_key,
                    "run_id": (state.data.get("current") or {}).get("run_id"),
                    "state": state.state.value,
                    "gpu_history": state.data.get("gpu_history", []),
                    "teardown": state.data["teardown"],
                    "cu": ledger.summarize_total(),
                }
            if state.state == RunState.HOLDING:
                cur = state.data.get("current") or {}
                if isinstance(state.data.get("hold"), dict):
                    state.data["hold"]["active"] = False
                    state.data["hold"]["resolution"] = "crashed_hold_teardown"
                    state.data["hold"]["resolved_at"] = utc_now_iso()
                try:
                    self._teardown(
                        state=state,
                        ledger=ledger,
                        session=cur.get("session"),
                        attempt_num=int(cur.get("attempt") or 0),
                        gpu=cur.get("gpu"),
                        final_state=RunState.FAILED,
                        note="previous process exited during HOLDING; releasing GPU for safety",
                        hb_handle=hb_handle,
                    )
                finally:
                    hb_handle.stop()
                return {
                    "run_key": state.run_key,
                    "run_id": cur.get("run_id"),
                    "state": state.state.value,
                    "gpu_history": state.data.get("gpu_history", []),
                    "teardown": state.data["teardown"],
                    "cu": ledger.summarize_total(),
                }
            if state.state == RunState.HANDOFF_WAIT:
                cur = state.data.get("current") or {}
                sess = cur.get("session")
                handed_to = state.data.get("handed_off_to") or (state.data.get("teardown") or {}).get("handed_off_to")
                live_other = (
                    is_session_owned_by_other_live_run(
                        self.state_root,
                        session=sess,
                        exclude_run_key=state.run_key,
                        pid_alive=self.pid_alive,
                    )
                    if sess
                    else None
                )
                if handed_to or live_other:
                    # VM was already taken over by a live successor -> NEVER stop the VM!
                    owner_key = str(handed_to or live_other)
                    if isinstance(state.data.get("handoff"), dict):
                        state.data["handoff"]["active"] = False
                        state.data["handoff"]["transferring"] = False
                        state.data["handoff"]["resolution"] = "handed_off"
                        state.data["handoff"]["handed_off_to"] = owner_key
                        state.data["handoff"]["resolved_at"] = utc_now_iso()
                    state.data["handed_off_to"] = owner_key
                    state.data["teardown"]["done"] = True
                    state.data["teardown"]["verified_at"] = utc_now_iso()
                    state.data["teardown"]["handed_off_to"] = owner_key
                    if isinstance(state.data.get("current"), dict):
                        state.data["current"]["session"] = None
                    hb_handle.stop()
                    state.transition(RunState.DONE, note=f"recovered post-handoff state (owned by {owner_key})")
                    state.release_lock()
                    obs.record_run_end(
                        final_state=RunState.DONE.value,
                        note=f"recovered post-handoff state (owned by {owner_key})",
                        cu_summary=ledger.summarize_total(),
                    )
                    self._mirror_state(state, ledger)
                    return {
                        "run_key": state.run_key,
                        "run_id": cur.get("run_id"),
                        "state": state.state.value,
                        "gpu_history": state.data.get("gpu_history", []),
                        "teardown": state.data["teardown"],
                        "cu": ledger.summarize_total(),
                        "handed_off_to": owner_key,
                    }
                if isinstance(state.data.get("handoff"), dict):
                    state.data["handoff"]["active"] = False
                    state.data["handoff"]["transferring"] = False
                    state.data["handoff"]["resolution"] = "crashed_handoff_teardown"
                    state.data["handoff"]["resolved_at"] = utc_now_iso()
                teardown_collected = bool((state.data.get("teardown") or {}).get("collected", False))
                final_ho_state = RunState.DONE if teardown_collected else RunState.FAILED
                try:
                    self._teardown(
                        state=state,
                        ledger=ledger,
                        session=sess,
                        attempt_num=int(cur.get("attempt") or 0),
                        gpu=cur.get("gpu"),
                        final_state=final_ho_state,
                        note="previous process exited during HANDOFF_WAIT; releasing GPU for safety",
                        hb_handle=hb_handle,
                    )
                finally:
                    hb_handle.stop()
                return {
                    "run_key": state.run_key,
                    "run_id": cur.get("run_id"),
                    "state": state.state.value,
                    "gpu_history": state.data.get("gpu_history", []),
                    "teardown": state.data["teardown"],
                    "cu": ledger.summarize_total(),
                }
            if state.state == RunState.TEARDOWN:
                cur = state.data.get("current") or {}
                # P2: Preserve DONE if outputs were already collected before interruption
                teardown_collected = bool((state.data.get("teardown") or {}).get("collected", False))
                final_td_state = RunState.DONE if teardown_collected else RunState.FAILED
                try:
                    self._teardown(
                        state=state,
                        ledger=ledger,
                        session=cur.get("session"),
                        attempt_num=int(cur.get("attempt") or 0),
                        gpu=cur.get("gpu"),
                        final_state=final_td_state,
                        note="completed pending teardown on resume",
                        hb_handle=hb_handle,
                    )
                finally:
                    hb_handle.stop()
                return {
                    "run_key": state.run_key,
                    "run_id": cur.get("run_id"),
                    "state": state.state.value,
                    "gpu_history": state.data.get("gpu_history", []),
                    "teardown": state.data["teardown"],
                    "cu": ledger.summarize_total(),
                }
            if state.state == RunState.AWAITING_DECISION:
                state.data["awaiting_decision"] = None
                state.transition(RunState.ACQUIRING, note="resumed from AWAITING_DECISION")
            if state.state == RunState.INIT:
                state.transition(RunState.PREFLIGHT, note="resume from INIT")
            if state.state in (RunState.PREFLIGHT, RunState.STAGE0):
                if (state.data.get("stage0") or {}).get("status") != "done":
                    try:
                        self._run_stage0(plan, state, ledger)
                    except Exception as exc:
                        hb_handle.stop()
                        state.transition(RunState.FAILED, note="stage0 failed on resume")
                        obs.record_run_end(final_state=RunState.FAILED.value, note="stage0 failed on resume", exc=exc)
                        try:
                            setattr(exc, "_mlr_logged_to_run", True)
                        except Exception:
                            pass
                        state.release_lock()
                        raise

        # Stage 1 + Stage 2 (5-layer GPU teardown guarantee)
        active_session: str | None = None
        active_attempt: int = 0
        active_gpu: str | None = None
        effective_venv: str | None = None
        teardown_completed = False
        final_target_state = RunState.FAILED
        final_note = ""
        run_exc: BaseException | None = None

        def _emergency_stop() -> None:
            if active_session and not teardown_completed:
                try:
                    self.operator.stop(active_session, verify=True)
                except Exception as exc:
                    obs.record_swallowed_error(
                        "emergency_stop", exc, fallback="manual_teardown_required", meta={"session": active_session}
                    )

        atexit.register(_emergency_stop)
        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigbreak = signal.getsignal(signal.SIGBREAK) if hasattr(signal, "SIGBREAK") else None

        def _sig_handler(signum: int, _frame: Any) -> None:
            _emergency_stop()
            raise KeyboardInterrupt(f"Signal {signum} received")

        try:
            signal.signal(signal.SIGINT, _sig_handler)
            if hasattr(signal, "SIGBREAK"):
                signal.signal(signal.SIGBREAK, _sig_handler)
        except ValueError:
            pass

        executor = StepExecutor(
            plan=plan,
            state=state,
            ledger=ledger,
            operator=self.operator,
            bridge=self.bridge,
            effective_venv=effective_venv,
            poll_interval_s=self.poll_interval_s,
            grace_s=self.grace_s,
            max_transient_s=self.max_transient_s,
            sleep_fn=self.sleep_fn,
            clock_fn=self.clock_fn,
            status_callback=self.status_callback,
            report_every_s=self.report_every_s,
            observer=obs,
            state_root=self.state_root,
        )

        try:
            reattach_mode = False
            reattach_job: str | None = None
            reattach_step: str | None = None
            vm_info: dict[str, Any] = {}
            attempt_start_mono = self.clock_fn()
            ckpt_restored_on_vm = False
            vm_is_fresh = False

            # B8 & R3: Reconcile live/dead session for resume from PROVISIONING/RUNNING/PREEMPTED/COLLECTING
            if is_resume and state.state in (
                RunState.PROVISIONING,
                RunState.RUNNING,
                RunState.PREEMPTED,
                RunState.COLLECTING,
            ):
                cur = state.data.get("current") or {}
                sess_name = str(cur.get("session") or "")
                live_sessions = {s["name"] for s in (self.operator.sessions().get("sessions") or [])}
                session_alive = bool(sess_name and sess_name in live_sessions)

                if state.state == RunState.COLLECTING:
                    if not session_alive:
                        # Session already gone during COLLECTING -> go directly to TEARDOWN -> FAILED
                        state.data["teardown"]["collected"] = False
                        final_target_state = RunState.FAILED
                        final_note = "session lost during COLLECTING before resume"
                        state.transition(RunState.TEARDOWN, note=final_note)
                    else:
                        active_session = sess_name
                        active_attempt = int(cur.get("attempt") or 1)
                        active_gpu = str(cur.get("gpu") or "")
                        run_id = str(cur.get("run_id") or "")
                        vm_info = self.bridge.vm_info(active_session)
                        effective_venv = self._probe_venv(active_session, plan.venv_path)

                        # Issue #7: Infer true intended terminal outcome before collecting/handoff — NEVER force
                        # a failed, aborted, budget-tripped, or incomplete-step run into DONE / HANDOFF_WAIT!
                        inferred_target = RunState.DONE
                        inferred_note = "collected on resume"
                        td_block = state.data.get("teardown") if isinstance(state.data.get("teardown"), dict) else {}
                        recorded_target = str(td_block.get("target_state") or "").strip().upper()
                        steps_map = state.data.get("steps") if isinstance(state.data.get("steps"), dict) else {}
                        cu_map = state.data.get("cu") if isinstance(state.data.get("cu"), dict) else {}
                        hold_map = state.data.get("hold") if isinstance(state.data.get("hold"), dict) else {}
                        abort_present = (run_dir / "ABORT").exists()

                        if recorded_target == RunState.ABORTED.value or abort_present or bool(cu_map.get("tripped")):
                            inferred_target = RunState.ABORTED
                            inferred_note = str(
                                td_block.get("target_note")
                                or ("CU budget circuit-breaker tripped" if cu_map.get("tripped") else "aborted before COLLECTING")
                            )
                        elif recorded_target == RunState.FAILED.value:
                            inferred_target = RunState.FAILED
                            inferred_note = str(td_block.get("target_note") or "step failed before COLLECTING")
                        else:
                            failed_ids = [
                                st.id for st in plan.steps if str((steps_map.get(st.id) or {}).get("status") or "") == "failed"
                            ]
                            stopped_ids = [
                                st.id for st in plan.steps if str((steps_map.get(st.id) or {}).get("status") or "") == "stopped"
                            ]
                            incomplete_ids = [
                                st.id for st in plan.steps if str((steps_map.get(st.id) or {}).get("status") or "") != "done"
                            ]
                            if failed_ids:
                                inferred_target = RunState.FAILED
                                first_err = (steps_map.get(failed_ids[0]) or {}).get("last_error")
                                inferred_note = f"step '{failed_ids[0]}' failed before COLLECTING" + (
                                    f": {first_err}" if first_err else ""
                                )
                            elif stopped_ids:
                                inferred_target = RunState.ABORTED
                                first_err = (steps_map.get(stopped_ids[0]) or {}).get("last_error")
                                inferred_note = f"step '{stopped_ids[0]}' stopped before COLLECTING" + (
                                    f": {first_err}" if first_err else ""
                                )
                            elif incomplete_ids:
                                inferred_target = RunState.FAILED
                                inferred_note = f"incomplete required steps before COLLECTING: {', '.join(incomplete_ids)}"
                            elif str(hold_map.get("resolution") or "") in ("timeout", "released", "patch_failed"):
                                inferred_target = RunState.FAILED
                                inferred_note = f"unresolved hold ({hold_map.get('resolution')}) before COLLECTING"

                        collected = self._collect_outputs(
                            plan=plan,
                            state=state,
                            ledger=ledger,
                            executor=executor,
                            session=active_session,
                            gpu=active_gpu,
                            run_id=run_id,
                            vm_info=vm_info,
                            effective_venv=effective_venv,
                            target_status=inferred_target.value.lower(),
                        )
                        state.data["teardown"]["collected"] = collected
                        state.save()
                        if inferred_target == RunState.DONE:
                            final_target_state = RunState.DONE if collected else RunState.FAILED
                            final_note = inferred_note if collected else "manifest missing after collect"
                        else:
                            final_target_state = inferred_target
                            final_note = inferred_note
                        # Honor post-COLLECTING handoff ONLY when all required steps succeeded and manifest verified!
                        if collected and final_target_state == RunState.DONE and active_session and active_gpu:
                            res_att_meta = next(
                                (a for a in state.data.get("attempts", []) if a.get("attempt") == active_attempt),
                                {"acquired_at": utc_now_iso(), "cu_before": None},
                            )
                            res_vm_born_at = str(
                                res_att_meta.get("vm_born_at")
                                or cur.get("vm_born_at")
                                or res_att_meta.get("acquired_at")
                                or utc_now_iso()
                            )
                            ho_status, ho_info = self._enter_and_wait_handoff(
                                plan=plan,
                                state=state,
                                ledger=ledger,
                                executor=executor,
                                session=active_session,
                                gpu=active_gpu,
                                run_id=run_id,
                                attempt_num=active_attempt,
                                attempt_started_iso=str(res_att_meta.get("acquired_at") or utc_now_iso()),
                                vm_born_at_iso=res_vm_born_at,
                                attempt_start_mono=attempt_start_mono,
                                cu_before=res_att_meta.get("cu_before"),
                                vm_info=vm_info,
                                effective_venv=effective_venv,
                                cur_att_meta=res_att_meta,
                            )
                            if ho_status == "handed_off":
                                active_session = None
                                teardown_completed = True
                                atexit.unregister(_emergency_stop)
                                if hb_handle is not None:
                                    hb_handle.stop()
                                ho_target = str((ho_info or {}).get("run2_key") or "")
                                final_note = f"collected on resume; handed off session to {ho_target}"
                                state.transition(RunState.DONE, note=final_note)
                                state.release_lock()
                                obs.record_run_end(
                                    final_state=RunState.DONE.value,
                                    note=final_note,
                                    cu_summary=ledger.summarize_total(),
                                )
                                self._mirror_state(state, ledger)
                                self._upload_diagnostics(state, RunState.DONE, obs)
                            else:
                                if ho_status != "ineligible":
                                    final_note = (
                                        f"collected on resume (handoff {ho_status}: {(ho_info or {}).get('reason', '')})"
                                    )
                                state.transition(RunState.TEARDOWN, note=final_note)
                        else:
                            state.transition(RunState.TEARDOWN, note=final_note)
                elif session_alive:
                    reattach_mode = True
                    active_session = sess_name
                    active_attempt = int(cur.get("attempt") or 1)
                    active_gpu = str(cur.get("gpu") or "")
                    run_id = str(cur.get("run_id") or "")
                    reattach_job = cur.get("active_job")
                    reattach_step = cur.get("active_step")
                    ckpt_restored_on_vm = True  # Same live VM still has local ckpt
                    if state.state == RunState.PROVISIONING:
                        # P1-1 + #461 #5b: Re-run idempotent _provision_vm with full hold/smoke wiring
                        res_att_meta = next(
                            (a for a in state.data.get("attempts", []) if a.get("attempt") == active_attempt),
                            {"acquired_at": utc_now_iso(), "cu_before": None},
                        )
                        try:
                            vm_info, effective_venv, ckpt_restored_on_vm = self._provision_vm(
                                plan,
                                state,
                                active_session,
                                active_gpu,
                                run_id,
                                active_attempt=active_attempt,
                                is_resume=is_resume,
                                reused_vm=bool(res_att_meta.get("reused_vm_from")),
                                executor=executor,
                                ledger=ledger,
                                attempt_started_iso=str(res_att_meta.get("acquired_at") or utc_now_iso()),
                                attempt_start_mono=attempt_start_mono,
                                cu_before=res_att_meta.get("cu_before"),
                                vm_born_at_iso=str(res_att_meta.get("vm_born_at") or res_att_meta.get("acquired_at") or utc_now_iso()),
                            )
                        except RunnerError as exc:
                            # #485 P2: preserve ABORTED terminal state if ABORT sentinel fired during resume-PROVISIONING
                            det = exc.details if isinstance(exc.details, dict) else {}
                            hold_out = det.get("hold_outcome")
                            if hold_out in ("aborted", "budget_tripped") or det.get("aborted") is True:
                                final_target_state = RunState.ABORTED
                                final_note = exc.message
                            raise
                        executor.effective_venv = effective_venv
                        state.transition(RunState.RUNNING, note="provisioned on resume")
                    else:
                        vm_info = self.bridge.vm_info(active_session)
                        effective_venv = self._probe_venv(
                            active_session, plan.venv_path or ("/content/.venv" if plan.env_snapshot else None)
                        )
                        executor.effective_venv = effective_venv
                        if state.state == RunState.PREEMPTED:
                            state.transition(RunState.ACQUIRING, note="reattach")
                            state.transition(RunState.PROVISIONING, note="reattach")
                            state.transition(RunState.RUNNING, note="reattach")
                else:
                    # Session dead -> legally transition back to ACQUIRING! (B8)
                    if state.state == RunState.RUNNING:
                        state.transition(RunState.PREEMPTED, note="session dead on resume")
                        state.transition(RunState.ACQUIRING, note="re-acquiring on resume")
                    elif state.state == RunState.PROVISIONING:
                        state.transition(RunState.ACQUIRING, note="re-acquiring on resume")
                    elif state.state == RunState.PREEMPTED:
                        state.transition(RunState.ACQUIRING, note="re-acquiring on resume")

            preemptions = 0
            pending_reuse_vm_from = reuse_vm_from if (reuse_vm_from and not is_resume) else None
            while state.state not in (RunState.TEARDOWN, RunState.AWAITING_DECISION, *TERMINAL_STATES):
                if not reattach_mode:
                    if state.state != RunState.ACQUIRING:
                        state.transition(RunState.ACQUIRING, note="acquiring GPU")

                    next_seg = self._next_pending_segment(plan, state)
                    profile, candidate_gpus, unlock_map = self._resolve_acquire_candidates(
                        plan, state, next_seg, pending_gpu_override
                    )
                    # Consume one-shot gpu_override after resolving for this acquire
                    active_gpu_override_for_claim = pending_gpu_override
                    pending_gpu_override = None

                    active_attempt = len(state.data["attempts"]) + 1
                    init_commit_sha = str(state.data["commit"].get("initial_sha") or state.data["commit"]["sha"])
                    run_id = make_run_id(plan.task, init_commit_sha[:12])
                    attempt_reused_vm = False

                    if pending_reuse_vm_from is not None:
                        src_rk = pending_reuse_vm_from
                        pending_reuse_vm_from = None
                        try:
                            ack = self._claim_and_wait_handoff(
                                plan=plan,
                                state=state,
                                source_run_key=src_rk,
                                run_id=run_id,
                                gpu_override=active_gpu_override_for_claim,
                            )
                        except RunnerError as exc:
                            det = exc.details if isinstance(exc.details, dict) else {}
                            if det.get("aborted") is True:
                                final_target_state = RunState.ABORTED
                            else:
                                final_target_state = RunState.FAILED
                            final_note = f"handoff claim failed: {exc.message}"
                            raise

                        # Phase 3 ARMING: take ownership & arm Layer 1/2 stop hooks FIRST,
                        # then write HANDOFF_ARMED.json so donor disarms ONLY after Run 2 is armed!
                        acq_ts = utc_now_iso()
                        attempt_start_mono = self.clock_fn()
                        vm_born_at_iso = str(ack["vm_born_at"])
                        claimed_session = str(ack["session"])
                        claimed_gpu = str(ack["gpu"]).strip().upper()
                        usage_ho = ack.get("usage_at_handoff") if isinstance(ack.get("usage_at_handoff"), dict) else {}
                        if not usage_ho:
                            try:
                                usage_ho = self.operator.usage() or {}
                            except Exception as u_exc:
                                obs.record_swallowed_error(
                                    "handoff_in.usage", u_exc, fallback="empty_usage_at_handoff"
                                )
                                usage_ho = {}
                        cu_before_val = usage_ho.get("balance")
                        rate_after_acq = usage_ho.get("rate_per_hr")
                        active_assign_acq = usage_ho.get("active_assignments")
                        acq_is_concurrent = active_assign_acq is not None and int(active_assign_acq) > 1
                        clean_acq_rate = ack.get("official_rate_per_hr")
                        clean_acq_src = "handoff_donor_rate" if clean_acq_rate is not None else None
                        if clean_acq_rate is None and rate_after_acq is not None and float(rate_after_acq) > 0 and not acq_is_concurrent:
                            clean_acq_rate = round(float(rate_after_acq), 4)
                            clean_acq_src = "handoff_solo_live"

                        state.data["attempts"].append(
                            {
                                "attempt": active_attempt,
                                "session": claimed_session,
                                "gpu": claimed_gpu,
                                "profile": profile.name,
                                "nvidia_smi_name": ack.get("nvidia_smi_name"),
                                "acquired_at": acq_ts,
                                "vm_born_at": vm_born_at_iso,
                                "reused_vm_from": src_rk,
                                "released_at": None,
                                "end_reason": None,
                                "cu_before": cu_before_val,
                                "cu_after": None,
                                "official_rate_per_hr": clean_acq_rate,
                            }
                        )
                        state.data["reused_vm_from"] = src_rk
                        state.data["current"] = {
                            "attempt": active_attempt,
                            "session": claimed_session,
                            "gpu": claimed_gpu,
                            "run_id": run_id,
                            "vm_born_at": vm_born_at_iso,
                            "active_job": None,
                            "active_step": None,
                        }
                        state.data["teardown"]["required"] = True
                        if isinstance(state.data.get("handoff"), dict):
                            state.data["handoff"]["phase"] = "armed"
                            state.data["handoff"]["armed_at"] = acq_ts
                            state.data["handoff"]["vm_born_at"] = vm_born_at_iso
                        cu_block = state.data["cu"]
                        cu_block["current_attempt_num"] = active_attempt
                        cu_block["current_attempt_integrated_cu"] = 0.0
                        cu_block["current_attempt_contaminated"] = bool(acq_is_concurrent)
                        cu_block["last_check_ts"] = acq_ts
                        cu_block["mode"] = plan.cu_budget_mode
                        if cu_before_val is not None:
                            cu_block["last_balance"] = float(cu_before_val)
                        if clean_acq_rate is not None:
                            cu_block["effective_rate_per_hr"] = clean_acq_rate
                            cu_block["rate_source"] = clean_acq_src
                        state.record_gpu(claimed_gpu)
                        state.save()

                        # Arm Layer 1 (finally _teardown) and Layer 2 (SIGINT/SIGBREAK/atexit _emergency_stop)!
                        active_session = claimed_session
                        active_gpu = claimed_gpu

                        ledger.append(
                            "handoff_in",
                            attempt=active_attempt,
                            session=active_session,
                            gpu=active_gpu,
                            balance=cu_before_val,
                            rate_per_hr=rate_after_acq,
                            active_assignments=active_assign_acq,
                            own_sessions=1,
                            note=f"reused_vm_from={src_rk} claim_id={ack['claim_id']} vm_born_at={vm_born_at_iso}",
                        )
                        self._maybe_fault("HANDOFF_ARMED_BEFORE_WRITE")
                        write_handoff_json(
                            Path(ack["armed_path"]),
                            {
                                "schema_version": 1,
                                "claim_id": ack["claim_id"],
                                "donor_run_key": src_rk,
                                "run2_key": state.run_key,
                                "run2_pid": os.getpid(),
                                "session": active_session,
                                "gpu": active_gpu,
                                "armed_at": acq_ts,
                            },
                        )
                        try:
                            Path(ack["ack_path"]).unlink(missing_ok=True)
                        except OSError:
                            pass
                        attempt_reused_vm = True
                    else:
                        candidate_session = f"mlr-{plan.task}-a{active_attempt}"
                        usage_before = self.operator.usage()
                        if usage_before.get("balance") is not None and isinstance(state.data.get("cu"), dict):
                            state.data["cu"]["last_balance"] = float(usage_before["balance"])
                            state.data["cu"]["last_check_ts"] = utc_now_iso()
                            state.save()
                        ledger.append(
                            "acquire_start",
                            attempt=active_attempt,
                            session=candidate_session,
                            balance=usage_before.get("balance"),
                            rate_per_hr=usage_before.get("rate_per_hr"),
                            active_assignments=usage_before.get("active_assignments"),
                            own_sessions=0,
                            note=f"profile={profile.name} candidates={','.join(candidate_gpus)}",
                        )

                        max_wait_str = (
                            f"{max(1, int(round(profile.max_wait_min * 60.0)))}s"
                            if profile.max_wait_min < 1.0
                            else f"{int(round(profile.max_wait_min))}m"
                        )
                        acq_kwargs: dict[str, Any] = {
                            "session": candidate_session,
                            "priority": candidate_gpus,
                            "high_mem": plan.high_mem,
                            "max_rate": plan.max_rate,
                            "max_wait": max_wait_str,
                            "status_file": self._run_dir(state.run_key) / "acquire_status.json",
                        }
                        if unlock_map:
                            acq_kwargs["unlock"] = unlock_map
                        acq_kwargs.update(self._build_acquire_sibling_kwargs(state))

                        acquire_start_mono = self.clock_fn()
                        try:
                            acq = self.operator.acquire(**acq_kwargs)
                        except RunnerError as exc:
                            if exc.exit_code == ExitCode.WAIT_TIMEOUT or exc.error_class == ErrorClass.WAIT_TIMEOUT:
                                # Telemetry Hook 2: censored timeout records for each unlocked candidate waited >=60s
                                elapsed_s = (
                                    float(exc.details["waited_s"])
                                    if isinstance(exc.details, dict) and exc.details.get("waited_s") is not None
                                    else max(0.0, self.clock_fn() - acquire_start_mono)
                                )
                                now_to = utc_now_iso()
                                for cand_gpu in candidate_gpus:
                                    u_s = float(unlock_map.get(cand_gpu, 0.0)) * 60.0
                                    unlocked_wait_s = max(0.0, elapsed_s - u_s)
                                    if unlocked_wait_s >= 60.0:
                                        safe_upsert_telemetry(
                                            self.state_root,
                                            {
                                                "ts": now_to,
                                                "run_key": state.run_key,
                                                "attempt": active_attempt,
                                                "gpu": cand_gpu,
                                                "requested_gpus": list(candidate_gpus),
                                                "unlock_s": u_s,
                                                "queue_wait_s": round(unlocked_wait_s, 1),
                                                "censored": True,
                                                "settled": False,
                                                "contaminated": False,
                                                "outcome": "timeout",
                                            },
                                        )
                                if profile.on_exhausted == "ask":
                                    decision_info = {
                                        "profile": profile.name,
                                        "tried_gpus": candidate_gpus,
                                        "max_wait_min": profile.max_wait_min,
                                        "ts": utc_now_iso(),
                                    }
                                    state.data["awaiting_decision"] = decision_info
                                    if hb_handle is not None:
                                        hb_handle.stop()
                                    state.transition(
                                        RunState.AWAITING_DECISION,
                                        note=f"patience ({profile.max_wait_min}m) exhausted for profile '{profile.name}'",
                                    )
                                    state.release_lock()
                                    self._mirror_state(state, ledger)
                                    teardown_completed = True
                                    wait_err = RunnerError(
                                        ErrorClass.WAIT_TIMEOUT,
                                        f"GPU wait patience ({profile.max_wait_min}m) exhausted for profile '{profile.name}'. "
                                        f"No GPU held (0 CU). Run `colab-ml-runner resume {state.run_key} --gpu-override <GPU>` to continue.",
                                        exit_code=ExitCode.WAIT_TIMEOUT,
                                        retryable=True,
                                        details=decision_info,
                                    )
                                    obs.record_run_end(
                                        final_state=RunState.AWAITING_DECISION.value,
                                        note=f"patience ({profile.max_wait_min}m) exhausted for profile '{profile.name}'",
                                        exc=wait_err,
                                        cu_summary=ledger.summarize_total(),
                                    )
                                    try:
                                        setattr(wait_err, "_mlr_logged_to_run", True)
                                    except Exception:
                                        pass
                                    raise wait_err from exc
                                if profile.on_exhausted == "wait":
                                    if self.status_callback:
                                        self.status_callback(
                                            f"[mlr] wait patience exhausted for profile '{profile.name}' (on_exhausted=wait); continuing to wait"
                                        )
                                    continue
                            if exc.exit_code == ExitCode.BUDGET:
                                final_target_state = RunState.ABORTED
                            else:
                                final_target_state = RunState.FAILED
                            final_note = f"acquire failed: {exc.message}"
                            raise

                        active_session = str(acq["session"])
                        active_gpu = str(acq["gpu"])
                        attempt_start_mono = self.clock_fn()

                        # R5: Output isolation — refuse overwrite unless resuming
                        if not is_resume and active_attempt == 1:
                            ex_out = self.bridge.drive_exists(f"outputs/{run_id}/manifest.json")
                            if ex_out.get("exists"):
                                final_target_state = RunState.FAILED
                                final_note = f"output directory outputs/{run_id} already exists"
                                raise RunnerError(
                                    ErrorClass.GUARDRAIL,
                                    f"Output directory 'outputs/{run_id}' already exists on Drive. Use `resume` instead.",
                                    exit_code=ExitCode.GUARDRAIL,
                                )

                        acq_ts = utc_now_iso()
                        vm_born_at_iso = acq_ts
                        usage_before_acq = acq.get("usage_before") or usage_before or {}
                        usage_after_acq = acq.get("usage_after") or {}
                        # Record cu_before at the `acquired` moment (NOT `acquire_start`) so sibling CU
                        # burned during queue wait is never attributed to this attempt!
                        cu_before_val = (
                            usage_after_acq.get("balance")
                            if usage_after_acq.get("balance") is not None
                            else usage_before_acq.get("balance")
                        )
                        rate_after_acq = usage_after_acq.get("rate_per_hr")
                        prior_gpu_rate, _ = resolve_prior_gpu_rate(
                            active_gpu,
                            nvidia_smi_name=acq.get("nvidia_smi_name"),
                            state_root=self.state_root,
                        )
                        clean_acq_rate, clean_acq_src = resolve_clean_acquire_rate(
                            active_gpu,
                            nvidia_smi_name=acq.get("nvidia_smi_name"),
                            usage_before=usage_before_acq,
                            usage_after=usage_after_acq,
                            prior_rate=prior_gpu_rate,
                        )

                        state.data["attempts"].append(
                            {
                                "attempt": active_attempt,
                                "session": active_session,
                                "gpu": active_gpu,
                                "profile": profile.name,
                                "nvidia_smi_name": acq.get("nvidia_smi_name"),
                                "acquired_at": acq_ts,
                                "vm_born_at": vm_born_at_iso,
                                "released_at": None,
                                "end_reason": None,
                                "cu_before": cu_before_val,
                                "cu_after": None,
                                "official_rate_per_hr": clean_acq_rate,
                            }
                        )
                        state.data["current"] = {
                            "attempt": active_attempt,
                            "session": active_session,
                            "gpu": active_gpu,
                            "run_id": run_id,
                            "vm_born_at": vm_born_at_iso,
                            "active_job": None,
                            "active_step": None,
                        }
                        active_assign_acq = usage_after_acq.get("active_assignments")
                        acq_is_concurrent = active_assign_acq is not None and int(active_assign_acq) > 1
                        cu_block = state.data["cu"]
                        cu_block["current_attempt_num"] = active_attempt
                        cu_block["current_attempt_integrated_cu"] = 0.0
                        cu_block["current_attempt_contaminated"] = bool(acq_is_concurrent)
                        cu_block["last_check_ts"] = acq_ts
                        cu_block["mode"] = plan.cu_budget_mode
                        if cu_before_val is not None:
                            cu_block["last_balance"] = float(cu_before_val)
                        if clean_acq_rate is not None:
                            cu_block["effective_rate_per_hr"] = clean_acq_rate
                            cu_block["rate_source"] = clean_acq_src
                        state.record_gpu(active_gpu)
                        state.save()

                        ledger.append(
                            "acquired",
                            attempt=active_attempt,
                            session=active_session,
                            gpu=active_gpu,
                            balance=cu_before_val,
                            rate_per_hr=rate_after_acq,
                            active_assignments=active_assign_acq,
                            own_sessions=1,
                        )

                        # Telemetry Hook 1: best-effort queue wait & clean official rate record (never summed multi-VM rate!)
                        total_wait_s = (
                            float(acq["waited_s"])
                            if acq.get("waited_s") is not None
                            else max(0.0, attempt_start_mono - acquire_start_mono)
                        )
                        gpu_unlock_s = float(unlock_map.get(active_gpu, 0.0)) * 60.0
                        eff_queue_wait_s = max(0.0, total_wait_s - gpu_unlock_s)
                        acq_contaminated = bool(ledger.contaminated or acq_is_concurrent)
                        safe_upsert_telemetry(
                            self.state_root,
                            {
                                "ts": acq_ts,
                                "run_key": state.run_key,
                                "attempt": active_attempt,
                                "gpu": active_gpu,
                                "nvidia_smi": acq.get("nvidia_smi_name"),
                                "requested_gpus": list(candidate_gpus),
                                "unlock_s": gpu_unlock_s,
                                "queue_wait_s": round(eff_queue_wait_s, 1),
                                "censored": False,
                                "official_rate_per_hr": clean_acq_rate,
                                "settled": False,
                                "contaminated": acq_contaminated,
                                "outcome": "acquired",
                            },
                        )

                    # PROVISIONING
                    state.transition(
                        RunState.PROVISIONING,
                        note=f"provisioning {'reused ' if attempt_reused_vm else ''}{active_session} ({active_gpu})",
                    )
                    prov_t0 = self.clock_fn()
                    try:
                        vm_info, effective_venv, ckpt_restored_on_vm = self._provision_vm(
                            plan,
                            state,
                            active_session,
                            active_gpu,
                            run_id,
                            active_attempt=active_attempt,
                            is_resume=is_resume,
                            reused_vm=attempt_reused_vm,
                            executor=executor,
                            ledger=ledger,
                            attempt_started_iso=acq_ts,
                            attempt_start_mono=attempt_start_mono,
                            cu_before=cu_before_val,
                            vm_born_at_iso=vm_born_at_iso,
                        )
                        executor.effective_venv = effective_venv
                        prov_dur = round(max(0.0, self.clock_fn() - prov_t0), 3)
                        for att in state.data["attempts"]:
                            if att["attempt"] == active_attempt:
                                att["provisioning_s"] = prov_dur
                        state.save()
                    except RunnerError as exc:
                        det = exc.details if isinstance(exc.details, dict) else {}
                        hold_out = det.get("hold_outcome")
                        if hold_out in ("aborted", "budget_tripped") or det.get("aborted") is True:
                            final_target_state = RunState.ABORTED
                            final_note = exc.message
                            raise
                        if hold_out == "preempted_unpatched":
                            final_target_state = RunState.FAILED
                            final_note = exc.message
                            raise
                        if hold_out == "rotate":
                            self._release_session_for_reacquire(
                                state=state,
                                executor=executor,
                                session=active_session,
                                attempt_num=active_attempt,
                                end_reason="session_rotate",
                            )
                            active_session = None
                            state.transition(RunState.ACQUIRING, note="24h session rotation during VM smoke HOLDING")
                            continue
                        if is_session_lost_error(
                            exc,
                            check_alive=lambda s=active_session: executor._is_session_alive(s),  # type: ignore[arg-type]
                        ):
                            preemptions += 1
                            state.transition(
                                RunState.PREEMPTED,
                                note=f"session {active_session} lost during PROVISIONING (404/401): {exc.message}",
                            )
                            self._maybe_fault("PREEMPTED")
                            self._release_session_for_reacquire(
                                state=state,
                                executor=executor,
                                session=active_session,
                                attempt_num=active_attempt,
                                end_reason="preempted",
                            )
                            active_session = None
                            if preemptions > self.max_preemptions:
                                final_target_state = RunState.FAILED
                                final_note = f"exceeded max preemptions ({self.max_preemptions}) during PROVISIONING"
                                break
                            state.transition(RunState.ACQUIRING, note="re-acquiring after PROVISIONING preemption")
                            continue
                        if exc.retryable and active_attempt <= self.max_provisioning_retries:
                            self.operator.stop(active_session, verify=True)
                            executor.reset_session_state()
                            active_session = None
                            state.transition(RunState.ACQUIRING, note=f"retryable provisioning error: {exc.message}")
                            continue
                        raise

                    vm_is_fresh = True
                    state.transition(RunState.RUNNING, note=f"running steps on {active_gpu}")
                else:
                    run_id = str(state.data["current"]["run_id"])
                    reattach_mode = False
                    vm_is_fresh = False

                # RUNNING
                self._maybe_fault("RUNNING")
                cur_att_meta = next(
                    (a for a in state.data["attempts"] if a["attempt"] == active_attempt),
                    {"acquired_at": utc_now_iso(), "cu_before": None},
                )
                cur_vm_born_at_iso = str(
                    cur_att_meta.get("vm_born_at")
                    or (state.data.get("current") or {}).get("vm_born_at")
                    or cur_att_meta["acquired_at"]
                )

                preempted = False
                preempt_reason = "preempted"
                rotated = False
                incompatible_gpu = False
                planned_handover = False
                budget_tripped = False
                user_aborted = False
                step_failed = False
                hold_preempted_unpatched = False
                step_fail_note = "step failed after exhausting retries"
                abort_sentinel = self._run_dir(state.run_key) / "ABORT"
                segments = plan.build_segments()

                while True:
                    patched_restart = False
                    ran_any_segment_on_vm = False

                    for seg in segments:
                        # Check if this segment has any steps that still need to run on this VM
                        seg_needs_work = False
                        for st in seg.steps:
                            st_entry = state.data["steps"][st.id]
                            if st_entry["status"] != "done":
                                seg_needs_work = True
                                break
                            if st.rerun_on_new_vm and vm_is_fresh and st_entry.get("session") != active_session:
                                seg_needs_work = True
                                break
                            if st.is_benchmark and st_entry.get("gpu") and st_entry["gpu"] != active_gpu:
                                seg_needs_work = True
                                break
                        if not seg_needs_work:
                            continue

                        # Stage 3: At segment boundary, evaluate reuse-if-compatible vs cheapest-est handover
                        if ran_any_segment_on_vm and active_gpu and self._should_handover_segment(
                            current_gpu=active_gpu,
                            next_segment=seg,
                            plan=plan,
                            state=state,
                        ):
                            planned_handover = True
                            break

                        for step in seg.steps:
                            if abort_sentinel.exists():
                                user_aborted = True
                                break
                            st_entry = state.data["steps"][step.id]
                            if st_entry["status"] == "done":
                                # P0-1: Seed-like steps with rerun_on_new_vm re-execute on a fresh VM
                                if step.rerun_on_new_vm and vm_is_fresh and st_entry.get("session") != active_session:
                                    st_entry["status"] = "pending"
                                elif step.is_benchmark and st_entry.get("gpu") and st_entry["gpu"] != active_gpu:
                                    st_entry["status"] = "pending"
                                else:
                                    continue

                            # P0-1: Fail-fast if resumable step is re-entering on attempt > 1 with NO ckpt restored
                            if (
                                step.resumable
                                and active_attempt > 1
                                and int(st_entry.get("attempts") or 0) > 0
                                and not ckpt_restored_on_vm
                            ):
                                final_target_state = RunState.FAILED
                                final_note = (
                                    f"fail-fast: resumable step '{step.id}' on attempt {active_attempt} "
                                    f"has no restored checkpoint from Drive ckpt/{state.run_key}"
                                )
                                raise RunnerError(
                                    ErrorClass.INTEGRITY,
                                    final_note,
                                    exit_code=ExitCode.INTEGRITY,
                                    retryable=False,
                                    details={"step": step.id, "attempt": active_attempt, "run_key": state.run_key},
                                )

                            use_reattach = reattach_job if (reattach_step == step.id) else None
                            reattach_job = None
                            reattach_step = None

                            while True:
                                step = next((s for s in plan.steps if s.id == step.id), step)
                                outcome = executor.run_step(
                                    step=step,
                                    session=active_session,  # type: ignore[arg-type]
                                    gpu=active_gpu,  # type: ignore[arg-type]
                                    run_id=run_id,
                                    attempt_num=active_attempt,
                                    attempt_started_iso=cur_att_meta["acquired_at"],
                                    attempt_start_mono=attempt_start_mono,
                                    cu_before=cur_att_meta.get("cu_before"),
                                    reattach_job=use_reattach,
                                    vm_born_at_iso=cur_vm_born_at_iso,
                                )
                                plan = executor.plan
                                use_reattach = None

                                if outcome.status == "done":
                                    st_entry["session"] = active_session
                                    state.save()
                                    break
                                if outcome.status == "preempted":
                                    preempted = True
                                    break
                                if outcome.status == "rotate":
                                    rotated = True
                                    break
                                if outcome.status == "incompatible_gpu":
                                    incompatible_gpu = True
                                    break
                                if outcome.status == "budget_tripped":
                                    budget_tripped = True
                                    break
                                if outcome.status == "aborted":
                                    user_aborted = True
                                    break
                                # #461 5a / #462 hardware fault class: bad GPU/VM hardware -> release this VM and
                                # re-acquire a fresh VM (no retry on broken VM, no hold, no GPU-type exclusion).
                                last_fail_rec = (
                                    (st_entry.get("failures") or [])[-1]
                                    if isinstance(st_entry.get("failures"), list) and st_entry.get("failures")
                                    else {}
                                )
                                if last_fail_rec.get("hardware_fault"):
                                    st_entry["attempts"] = max(0, int(st_entry.get("attempts") or 1) - 1)
                                    st_entry["status"] = "pending"
                                    st_entry["last_error"] = f"hardware_fault: {last_fail_rec.get('reason')}"
                                    state.save()
                                    obs.log_warn(
                                        f"step {step.id}: GPU/VM hardware fault ({last_fail_rec.get('reason')}); "
                                        "swapping VM instead of retrying in place or holding"
                                    )
                                    if self.status_callback:
                                        self.status_callback(
                                            f"[mlr] WARNING: step {step.id} hit hardware fault "
                                            f"({last_fail_rec.get('reason')}); releasing VM to re-acquire fresh instance"
                                        )
                                    preempted = True
                                    preempt_reason = "hardware_fault"
                                    break

                                if outcome.status != "stall_hold" and st_entry["attempts"] <= step.max_retries:
                                    retry_ok, retry_reason = should_retry_failed_step(
                                        st_entry,
                                        policy=plan.retry.policy,
                                        fast_fail_window_s=plan.retry.fast_fail_window_s,
                                    )
                                    if retry_ok:
                                        continue
                                    st_entry["fast_fail"] = {"at": utc_now_iso(), "reason": retry_reason}
                                    state.save()
                                    ledger.append(
                                        "step_fast_fail",
                                        attempt=active_attempt,
                                        session=active_session,
                                        gpu=active_gpu,
                                        note=f"step={step.id} skipped remaining retries: {retry_reason}",
                                    )
                                    obs.log_warn(f"step {step.id}: skipping remaining retries — {retry_reason}")
                                    if self.status_callback:
                                        self.status_callback(
                                            f"[mlr] step {step.id}: skipping remaining retries — {retry_reason}"
                                        )

                                # Step B (Architecture A'): opt-in HOLDING for Commit-Only hot-patch (or stall_action='hold')
                                fail_tail = "\n".join(
                                    part
                                    for part in (
                                        outcome.log_tail,
                                        str(last_fail_rec.get("exception") or ""),
                                        str(outcome.error or ""),
                                    )
                                    if part
                                )
                                prov_s = float(cur_att_meta.get("provisioning_s") or 0.0)
                                hold_status, hold_info = self._enter_and_wait_hold(
                                    plan=plan,
                                    state=state,
                                    ledger=ledger,
                                    executor=executor,
                                    session=active_session,  # type: ignore[arg-type]
                                    gpu=active_gpu,  # type: ignore[arg-type]
                                    run_id=run_id,
                                    attempt_num=active_attempt,
                                    attempt_started_iso=cur_att_meta["acquired_at"],
                                    attempt_start_mono=attempt_start_mono,
                                    cu_before=cur_att_meta.get("cu_before"),
                                    provisioning_s=prov_s,
                                    trigger="cpu_stall" if outcome.status == "stall_hold" else "step_failed",
                                    failed_step_id=step.id,
                                    failed_job_name=f"{step.id}-a{st_entry['attempts']}",
                                    failure_exit_code=outcome.exit_code,
                                    failure_tail=fail_tail,
                                    fail_reason=str(st_entry.get("last_error") or outcome.error or "step failed"),
                                    effective_venv=effective_venv,
                                    resume_state=RunState.RUNNING,
                                    on_step_fail_override="hold" if outcome.status == "stall_hold" else None,
                                    vm_born_at_iso=cur_vm_born_at_iso,
                                )
                                if hold_status == "patched":
                                    patched_restart = True
                                    break
                                if hold_status == "aborted":
                                    user_aborted = True
                                    break
                                if hold_status == "budget_tripped":
                                    budget_tripped = True
                                    break
                                if hold_status == "rotate":
                                    rotated = True
                                    break
                                if hold_status == "preempted":
                                    # #462 O4: Session died BEFORE any patch was applied — do not re-acquire buggy code!
                                    step_failed = True
                                    hold_preempted_unpatched = True
                                    step_fail_note = (
                                        f"session lost during HOLDING on step '{step.id}' before patch applied; "
                                        "stopping instead of re-acquiring unpatched code"
                                    )
                                    break
                                step_failed = True
                                if hold_status == "timeout":
                                    step_fail_note = f"step '{step.id}' failed; hold window expired"
                                elif hold_status == "released":
                                    step_fail_note = f"step '{step.id}' failed; hold released by user"
                                elif hold_status == "patch_failed":
                                    step_fail_note = f"step '{step.id}' failed; hot-patch failed: {(hold_info or {}).get('error', '')}"
                                elif outcome.status == "stall_hold":
                                    step_fail_note = (
                                        f"step '{step.id}' hit cpu_stall "
                                        f"({(hold_info or {}).get('reason') or 'hold ineligible'})"
                                    )
                                break

                            if patched_restart or preempted or rotated or incompatible_gpu or budget_tripped or user_aborted or step_failed:
                                break

                        ran_any_segment_on_vm = True
                        if patched_restart or preempted or rotated or incompatible_gpu or planned_handover or budget_tripped or user_aborted or step_failed:
                            break

                    if not patched_restart:
                        break

                if preempted:
                    preemptions += 1
                    state.transition(RunState.PREEMPTED, note=f"session {active_session} {preempt_reason}")
                    self._maybe_fault("PREEMPTED")
                    self._release_session_for_reacquire(
                        state=state,
                        executor=executor,
                        session=active_session,
                        attempt_num=active_attempt,
                        end_reason=preempt_reason,
                    )
                    active_session = None
                    if preemptions > self.max_preemptions:
                        final_target_state = RunState.FAILED
                        final_note = f"exceeded max preemptions ({self.max_preemptions})"
                        break
                    state.transition(RunState.ACQUIRING, note=f"re-acquiring after {preempt_reason}")
                    continue

                if rotated:
                    self._release_session_for_reacquire(
                        state=state,
                        executor=executor,
                        session=active_session,
                        attempt_num=active_attempt,
                        end_reason="session_rotate",
                        sync_run_id=run_id,
                    )
                    active_session = None
                    state.transition(RunState.ACQUIRING, note="proactive 24h session rotation")
                    continue

                if incompatible_gpu:
                    self._release_session_for_reacquire(
                        state=state,
                        executor=executor,
                        session=active_session,
                        attempt_num=active_attempt,
                        end_reason="incompatible_gpu",
                    )
                    active_session = None
                    state.transition(RunState.ACQUIRING, note=f"re-acquiring after excluding GPU {active_gpu} (exit 78)")
                    continue

                if planned_handover:
                    self._release_session_for_reacquire(
                        state=state,
                        executor=executor,
                        session=active_session,
                        attempt_num=active_attempt,
                        end_reason="planned_handover",
                        sync_run_id=run_id,
                    )
                    active_session = None
                    state.transition(RunState.ACQUIRING, note="planned segment GPU handover")
                    continue

                if user_aborted:
                    final_target_state = RunState.ABORTED
                    final_note = "aborted via cooperative ABORT sentinel"
                elif budget_tripped:
                    final_target_state = RunState.ABORTED
                    final_note = "CU budget circuit-breaker tripped"
                elif step_failed:
                    final_target_state = RunState.FAILED
                    final_note = step_fail_note
                    if hold_preempted_unpatched:
                        # Session already lost during unpatched HOLDING -> skip COLLECTING, go straight to TEARDOWN -> FAILED
                        break
                else:
                    final_target_state = RunState.DONE
                    final_note = "all steps completed"

                # COLLECTING
                state.data["teardown"]["target_state"] = final_target_state.value
                state.data["teardown"]["target_note"] = final_note
                state.transition(RunState.COLLECTING, note="collecting outputs and building manifest")
                collected = False
                try:
                    collected = self._collect_outputs(
                        plan=plan,
                        state=state,
                        ledger=ledger,
                        executor=executor,
                        session=active_session,  # type: ignore[arg-type]
                        gpu=active_gpu,  # type: ignore[arg-type]
                        run_id=run_id,
                        vm_info=vm_info,
                        effective_venv=effective_venv,
                        target_status=final_target_state.value.lower(),
                    )
                    state.data["teardown"]["collected"] = collected
                    state.save()
                    # S6: Missing manifest on Drive must NOT be marked DONE!
                    if not collected and final_target_state == RunState.DONE:
                        final_target_state = RunState.FAILED
                        final_note = "manifest.json missing on Drive after COLLECTING"
                except Exception as exc:
                    obs.record_swallowed_error(
                        "collect.failed",
                        exc,
                        fallback="proceed_to_teardown_failed",
                        meta={"run_id": run_id},
                    )
                    obs.log_error(f"COLLECTING failed: {exc}", exc=exc)
                    state.data["teardown"]["collected"] = False
                    state.save()
                    if final_target_state == RunState.DONE:
                        final_target_state = RunState.FAILED
                        final_note = f"collecting failed: {exc}"

                # Route A: Optional live-VM session handoff ONLY after verified DONE COLLECTING
                if collected and final_target_state == RunState.DONE and active_session and active_gpu:
                    ho_status, ho_info = self._enter_and_wait_handoff(
                        plan=plan,
                        state=state,
                        ledger=ledger,
                        executor=executor,
                        session=active_session,
                        gpu=active_gpu,
                        run_id=run_id,
                        attempt_num=active_attempt,
                        attempt_started_iso=cur_att_meta["acquired_at"],
                        vm_born_at_iso=cur_vm_born_at_iso,
                        attempt_start_mono=attempt_start_mono,
                        cu_before=cur_att_meta.get("cu_before"),
                        vm_info=vm_info,
                        effective_venv=effective_venv,
                        cur_att_meta=cur_att_meta,
                    )
                    if ho_status == "handed_off":
                        # Ownership verified transferred via HANDOFF_ARMED.json -> NOW disarm Layer 1/2 hooks!
                        active_session = None
                        teardown_completed = True
                        atexit.unregister(_emergency_stop)
                        if hb_handle is not None:
                            hb_handle.stop()
                        ho_target = str((ho_info or {}).get("run2_key") or "")
                        final_note = f"all steps completed; handed off session to {ho_target}"
                        state.transition(RunState.DONE, note=final_note)
                        state.release_lock()
                        obs.record_run_end(
                            final_state=RunState.DONE.value,
                            note=final_note,
                            cu_summary=ledger.summarize_total(),
                        )
                        self._mirror_state(state, ledger)
                        self._upload_diagnostics(state, RunState.DONE, obs)
                    elif ho_status != "ineligible":
                        final_note = (
                            f"all steps completed (handoff {ho_status}: {(ho_info or {}).get('reason', '')})"
                        )
                break

        except Exception as exc:
            run_exc = exc
            if final_target_state == RunState.DONE:
                final_target_state = RunState.FAILED
            if not final_note:
                final_note = f"error: {exc}"
            raise
        finally:
            try:
                if state.state not in TERMINAL_STATES and state.state != RunState.AWAITING_DECISION:
                    if active_session is not None or state.data["teardown"]["required"]:
                        self._teardown(
                            state=state,
                            ledger=ledger,
                            session=active_session,
                            attempt_num=active_attempt,
                            gpu=active_gpu,
                            final_state=final_target_state,
                            note=final_note,
                            exc=run_exc,
                            hb_handle=hb_handle,
                        )
                        teardown_completed = True
                    else:
                        if hb_handle is not None:
                            hb_handle.stop()
                        state.transition(final_target_state, note=final_note)
                        obs.record_run_end(
                            final_state=final_target_state.value,
                            note=final_note,
                            exc=run_exc,
                            cu_summary=ledger.summarize_total(),
                        )
                        if run_exc is not None and obs.is_bound:
                            try:
                                setattr(run_exc, "_mlr_logged_to_run", True)
                            except Exception:
                                pass
                        state.release_lock()
                        teardown_completed = True
            finally:
                if hb_handle is not None:
                    hb_handle.stop()
                # P2: Only unregister atexit emergency stop handler if teardown succeeded
                if teardown_completed:
                    atexit.unregister(_emergency_stop)
                try:
                    signal.signal(signal.SIGINT, prev_sigint)
                    if prev_sigbreak is not None and hasattr(signal, "SIGBREAK"):
                        signal.signal(signal.SIGBREAK, prev_sigbreak)
                except ValueError:
                    pass

        result_out: dict[str, Any] = {
            "run_key": state.run_key,
            "run_id": (state.data.get("current") or {}).get("run_id"),
            "state": state.state.value,
            "gpu_history": state.data.get("gpu_history", []),
            "teardown": state.data["teardown"],
            "cu": ledger.summarize_total(),
        }
        if state.data.get("handed_off_to"):
            result_out["handed_off_to"] = state.data["handed_off_to"]
        if state.data.get("reused_vm_from"):
            result_out["reused_vm_from"] = state.data["reused_vm_from"]
        return result_out
