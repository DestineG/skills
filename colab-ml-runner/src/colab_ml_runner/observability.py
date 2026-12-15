"""Zero-lock observability, structured events, early-crash fallback, and offline `diagnose` analytics.

Pure Python stdlib (plus internal `colab_ml_runner` modules). Designed for Windows compatibility:
- NEVER uses `RotatingFileHandler` or persistent open file handles (prevents WinError 32 on `run_dir.rename()`).
- Uses an `RLock` around single-shot open-append-flush-close writes.
- Buffers pre-`run_dir.mkdir()` events in memory until `bind_run_dir()` is called.
- Applies soft size caps (10 MB events.jsonl, 5 MB orchestrator.log, 2 MB cli_errors.log) to fold routine polls.
- All persistence is strictly best-effort and never raises into the orchestrator or teardown paths.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import re
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import (
    is_secret_key,
    redact_and_truncate_tail,
    redact_argv,
    redact_text_secrets,
)
from colab_ml_runner.hardware import GPU_CATALOG
from colab_ml_runner.ledger import CULedger
from colab_ml_runner.state import parse_iso_utc

EVENTS_SOFT_CAP_BYTES = 10 * 1024 * 1024  # 10 MB
LOG_SOFT_CAP_BYTES = 5 * 1024 * 1024  # 5 MB
CLI_ERRORS_SOFT_CAP_BYTES = 2 * 1024 * 1024  # 2 MB
STDERR_TAIL_MAX_BYTES = 1024  # 1 KB
STEP_TAIL_MAX_BYTES = 4096  # 4 KB
STEP_TAIL_MAX_LINES = 40
DIAGNOSE_SUMMARY_MAX_BYTES = 19 * 1024  # < 20 KB hard budget
DRIVE_EVENTS_UPLOAD_MAX_BYTES = 2 * 1024 * 1024  # <= 2 MB on FAILED/ABORTED
SLOW_CALL_THRESHOLD_MS = 5000.0
GPU_UTIL_MIN_DURATION_S = 180.0
GPU_UTIL_MIN_SAMPLES = 3
LOW_GPU_UTIL_THRESHOLD_PCT = 50.0
_MAX_PRE_BIND_BUFFER = 2000

_UNSET: Any = object()
_CLI_ERR_LOCK = threading.RLock()
_CURRENT_OBSERVER: contextvars.ContextVar["RunObserver | None"] = contextvars.ContextVar(
    "mlr_current_observer", default=None
)
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*$", re.IGNORECASE)


def utc_now_iso_ms() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_duration_s(val: str | float | int) -> float:
    """Parse a duration like '15m', '30s', '1h', or numeric seconds into non-negative float seconds."""
    if isinstance(val, (int, float)):
        secs = float(val)
        if secs < 0:
            raise RunnerError(ErrorClass.USAGE, f"Duration cannot be negative: {val}", exit_code=ExitCode.USAGE)
        return secs
    m = _DURATION_RE.match(str(val))
    if not m:
        raise RunnerError(
            ErrorClass.USAGE,
            f"Invalid duration '{val}'. Expected e.g. '30s', '15m', '1h', or seconds.",
            exit_code=ExitCode.USAGE,
        )
    num = float(m.group(1))
    unit = m.group(2).lower()
    if unit == "h":
        return num * 3600.0
    if unit == "m":
        return num * 60.0
    return num


def evaluate_step_gpu_alert(
    *,
    step_id: str,
    kind: str | None,
    gpu: str | None,
    duration_s: float | None,
    gpu_metrics: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Evaluate a step's sampled GPU utilization and emit an actionable alert when underutilized.

    Suppresses false positives for CPU steps, short steps (<180s), or <3 samples.
    Distinguishes `gpu_unused_on_gpu_vm` (CPU-only step running on billed GPU) from `low_gpu_util`
    (compute step with P50 < 50%), including L4 cost-efficiency advice when VRAM peak < 18 GB on big GPUs.
    """
    if not isinstance(gpu_metrics, Mapping) or not gpu:
        return None
    gpu_norm = str(gpu).strip().upper()
    if not gpu_norm or gpu_norm == "CPU":
        return None
    try:
        samples = int(gpu_metrics.get("samples") or 0)
        dur = float(duration_s or 0.0)
    except (TypeError, ValueError):
        return None
    if samples < GPU_UTIL_MIN_SAMPLES or dur < GPU_UTIL_MIN_DURATION_S:
        return None
    raw_p50 = gpu_metrics.get("gpu_util_p50")
    if raw_p50 is None:
        return None
    try:
        p50 = float(raw_p50)
    except (TypeError, ValueError):
        return None

    def _opt_float(v: Any) -> float | None:
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    p90 = _opt_float(gpu_metrics.get("gpu_util_p90"))
    vram_peak = _opt_float(gpu_metrics.get("vram_peak_mb"))
    vram_total = _opt_float(gpu_metrics.get("vram_total_mb"))
    vram_pct = _opt_float(gpu_metrics.get("vram_peak_pct"))

    base_fields: dict[str, Any] = {
        "step": step_id,
        "kind": kind,
        "gpu": gpu_norm,
        "duration_s": round(dur, 1),
        "samples": samples,
        "gpu_util_p50": round(p50, 2),
        "gpu_util_p90": round(p90, 2) if p90 is not None else None,
        "vram_peak_mb": round(vram_peak, 1) if vram_peak is not None else None,
        "vram_total_mb": round(vram_total, 1) if vram_total is not None else None,
        "vram_peak_pct": round(vram_pct, 2) if vram_pct is not None else None,
    }

    if p50 <= 0.5 and (vram_peak is None or vram_peak < 100.0):
        return {
            "code": "gpu_unused_on_gpu_vm",
            "severity": "medium",
            **base_fields,
            "likely_cause": "cpu_only_step_on_gpu_vm",
            "suggestion": (
                f"[WARN] gpu_unused_on_gpu_vm on '{step_id}': ran {dur:.0f}s on {gpu_norm} with "
                f"GPU util P50={p50:.1f}% and VRAM <100 MB. Move CPU-only workloads to Stage 0 / local CPU "
                "or reduce wall time to avoid GPU billing."
            ),
        }

    if kind not in ("train", "bench_throughput", "bench_latency", None):
        return None
    if p50 >= LOW_GPU_UTIL_THRESHOLD_PCT:
        return None

    severity = "high" if p50 < 40.0 else "medium"
    spec = GPU_CATALOG.get(gpu_norm)
    l4_spec = GPU_CATALOG.get("L4")
    is_overprovisioned = (
        gpu_norm in ("G4", "A100", "H100")
        and vram_peak is not None
        and vram_peak < 18000.0
        and (vram_pct is None or vram_pct < 25.0)
    )
    if is_overprovisioned and spec is not None and l4_spec is not None:
        ratio = round(spec.rate_cu_per_hr / l4_spec.rate_cu_per_hr, 1)
        total_disp = vram_total if vram_total is not None else float(spec.vram_gb * 1024)
        pct_disp = vram_pct if vram_pct is not None else (vram_peak / max(1.0, total_disp)) * 100.0
        return {
            "code": "low_gpu_util",
            "severity": severity,
            **base_fields,
            "likely_cause": "cpu_dataloader_or_io_bottleneck_and_gpu_overprovisioned",
            "suggestion": (
                f"[WARN] low_gpu_util on '{step_id}': GPU util P50={p50:.1f}% (<50%) & "
                f"VRAM peak={vram_peak:.0f}/{total_disp:.0f} MB ({pct_disp:.1f}%) on {gpu_norm} "
                f"({spec.rate_cu_per_hr:.2f} CU/h). Audit DataLoader/HDF5 IO & move preprocessing to GPU; "
                f"VRAM <18 GB fits L4 (24GB, {l4_spec.rate_cu_per_hr:.2f} CU/h, ~{ratio}x lower rate)."
            ),
        }

    return {
        "code": "low_gpu_util",
        "severity": severity,
        **base_fields,
        "likely_cause": "cpu_dataloader_or_io_bottleneck",
        "suggestion": (
            f"[WARN] low_gpu_util on '{step_id}': GPU util P50={p50:.1f}% (<50%) on {gpu_norm} over {dur:.0f}s. "
            "Check DataLoader persistent_workers/prefetch_factor/num_workers, HDF5/disk IO, GPU-side preprocessing, "
            "and remove per-step .item() GPU syncs."
        ),
    }


def _collect_env_secrets(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Collect secret env vars from explicit `env` plus long (>=8 char) secrets from `os.environ`."""
    secrets: dict[str, str] = {}
    for k, v in os.environ.items():
        if v and len(v) >= 8 and is_secret_key(k):
            secrets[k] = v
    if env:
        for k, v in env.items():
            if v and is_secret_key(str(k)):
                secrets[str(k)] = str(v)
    return secrets


def infer_tool_and_op(argv: Sequence[str]) -> tuple[str, str]:
    """Infer a stable `(tool, op)` pair from subprocess argv."""
    tokens = [str(a) for a in argv]
    if not tokens:
        return ("unknown", "unknown")

    if "colab-operator" in tokens:
        idx = tokens.index("colab-operator") + 1
        pos: list[str] = []
        i = idx
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--json":
                i += 1
                continue
            if tok.startswith("-"):
                if tok in ("--proxy", "--auth", "--colab-config", "-s", "--session", "--job", "--base-dir"):
                    i += 2
                else:
                    i += 1
                continue
            pos.append(tok)
            if len(pos) >= 2:
                break
            i += 1
        if not pos:
            return ("colab-operator", "run")
        if pos[0] == "job" and len(pos) >= 2:
            return ("colab-operator", f"job.{pos[1]}")
        if pos[0] == "stop" and "--orphans" in tokens[idx:]:
            return ("colab-operator", "stop.orphans")
        return ("colab-operator", pos[0])

    if "colab-drive-bridge" in tokens:
        idx = tokens.index("colab-drive-bridge") + 1
        pos = []
        i = idx
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--json":
                i += 1
                continue
            if tok.startswith("-"):
                if tok in (
                    "--colab-config",
                    "--backend",
                    "--exec-timeout",
                    "--transfers",
                    "-s",
                    "--session",
                    "--tag",
                    "--name",
                    "--dest",
                ):
                    i += 2
                else:
                    i += 1
                continue
            pos.append(tok)
            if len(pos) >= 2:
                break
            i += 1
        if not pos:
            return ("colab-drive-bridge", "run")
        if pos[0] in ("watch", "jobs", "drive") and len(pos) >= 2:
            return ("colab-drive-bridge", f"{pos[0]}.{pos[1]}")
        return ("colab-drive-bridge", pos[0])

    exe = Path(tokens[0]).stem.lower()
    if exe == "git":
        op = tokens[1] if len(tokens) > 1 and not tokens[1].startswith("-") else "run"
        return ("git", op)
    if exe == "gh":
        if len(tokens) > 2 and tokens[1] == "repo" and not tokens[2].startswith("-"):
            return ("gh", f"repo.{tokens[2]}")
        op = tokens[1] if len(tokens) > 1 and not tokens[1].startswith("-") else "run"
        return ("gh", op)

    op = tokens[1] if len(tokens) > 1 and not tokens[1].startswith("-") else "run"
    return (exe or "unknown", op)


def _append_line_no_lock(path: Path, text: str) -> int:
    """Single-shot open-append-flush-close write leaving zero open handles on Windows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text if text.endswith("\n") else text + "\n"
    encoded_len = len(data.encode("utf-8", errors="replace"))
    with path.open("a", encoding="utf-8", errors="replace") as fh:
        fh.write(data)
        fh.flush()
    return encoded_len


def _trim_file_to_tail(path: Path, keep_bytes: int) -> None:
    """Trim a log file to its trailing `keep_bytes` (newline-aligned) via atomic os.replace."""
    if not path.is_file():
        return
    size = path.stat().st_size
    if size <= keep_bytes:
        return
    with path.open("rb") as fh:
        fh.seek(max(0, size - keep_bytes))
        chunk = fh.read()
    nl = chunk.find(b"\n")
    if nl != -1 and nl + 1 < len(chunk):
        chunk = chunk[nl + 1 :]
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_bytes(chunk)
    os.replace(tmp_path, path)


def log_cli_error(
    state_root: Path,
    *,
    cmd: str,
    exc: BaseException,
    argv: Sequence[str] | None = None,
    soft_cap_bytes: int = CLI_ERRORS_SOFT_CAP_BYTES,
) -> None:
    """Best-effort early-crash fallback log written to `<state_root>/cli_errors.log` (soft cap 2 MB)."""
    try:
        err_path = Path(state_root) / "cli_errors.log"
        secret_env = _collect_env_secrets()
        ts = utc_now_iso_ms()
        err_cls = exc.error_class.value if isinstance(exc, RunnerError) else type(exc).__name__
        msg = redact_text_secrets(str(exc), secret_env)
        argv_str = " ".join(redact_argv(argv, secret_env)) if argv else ""
        tb_raw = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        tb_redacted = redact_text_secrets(tb_raw, secret_env).rstrip()
        entry = (
            f"[{ts}] [CLI_ERROR] cmd={cmd} err_class={err_cls} msg={msg}\n"
            + (f"  argv: {argv_str}\n" if argv_str else "")
            + f"{tb_redacted}\n"
            + "---\n"
        )
        with _CLI_ERR_LOCK:
            if err_path.is_file() and err_path.stat().st_size >= soft_cap_bytes:
                _trim_file_to_tail(err_path, max(1024, soft_cap_bytes // 2))
            _append_line_no_lock(err_path, entry)
    except Exception:
        pass


def get_current_observer() -> "RunObserver | None":
    return _CURRENT_OBSERVER.get()


@contextlib.contextmanager
def observer_scope(observer: "RunObserver | None") -> Iterator["RunObserver | None"]:
    """Bind `observer` into a ContextVar for the duration of a block, always resetting in `finally:`."""
    token = _CURRENT_OBSERVER.set(observer)
    try:
        yield observer
    finally:
        _CURRENT_OBSERVER.reset(token)


class RunObserver:
    """Thread-safe, Windows zero-lock run logger writing `orchestrator.log` and `events.jsonl`."""

    def __init__(
        self,
        *,
        run_key: str | None = None,
        state_root: Path | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        events_soft_cap_bytes: int = EVENTS_SOFT_CAP_BYTES,
        log_soft_cap_bytes: int = LOG_SOFT_CAP_BYTES,
    ) -> None:
        self._lock = threading.RLock()
        self._clock_fn = clock_fn
        self._t0 = float(clock_fn())
        self.run_key = run_key
        self.state_root = state_root
        self._run_dir: Path | None = None
        self._bound = False
        self._current_state: str | None = None
        self._current_step: str | None = None
        self._pending_events: list[tuple[dict[str, Any], bool]] = []
        self._pending_logs: list[tuple[str, bool]] = []
        self._events_bytes = 0
        self._log_bytes = 0
        self._events_soft_cap = max(1, int(events_soft_cap_bytes))
        self._log_soft_cap = max(1, int(log_soft_cap_bytes))
        self._folded_events = 0
        self._folded_logs = 0
        self._events_folding_announced = False
        self._log_folding_announced = False

    @property
    def is_bound(self) -> bool:
        with self._lock:
            return self._bound

    @property
    def run_dir(self) -> Path | None:
        with self._lock:
            return self._run_dir

    @property
    def events_path(self) -> Path | None:
        with self._lock:
            return (self._run_dir / "events.jsonl") if self._run_dir is not None else None

    @property
    def log_path(self) -> Path | None:
        with self._lock:
            return (self._run_dir / "orchestrator.log") if self._run_dir is not None else None

    @property
    def folded_events(self) -> int:
        with self._lock:
            return self._folded_events

    def _mono_s(self) -> float:
        try:
            return round(max(0.0, float(self._clock_fn()) - self._t0), 3)
        except Exception:
            return 0.0

    def set_context(self, *, state: Any = _UNSET, step: Any = _UNSET) -> None:
        try:
            with self._lock:
                if state is not _UNSET:
                    self._current_state = str(state) if state is not None else None
                if step is not _UNSET:
                    self._current_step = str(step) if step is not None else None
        except Exception:
            pass

    def bind_run_dir(self, run_dir: Path, *, run_key: str | None = None, is_resume: bool = False) -> None:
        """Bind target `run_dir` AFTER `run_dir.mkdir()` and flush buffered pre-mkdir events."""
        try:
            with self._lock:
                target = Path(run_dir)
                target.mkdir(parents=True, exist_ok=True)
                self._run_dir = target
                if run_key is not None:
                    self.run_key = run_key
                ev_path = target / "events.jsonl"
                lg_path = target / "orchestrator.log"
                self._events_bytes = ev_path.stat().st_size if ev_path.is_file() else 0
                self._log_bytes = lg_path.stat().st_size if lg_path.is_file() else 0
                self._bound = True

                if is_resume:
                    banner = f"[{utc_now_iso_ms()}] [INFO] ===== RESUME run_key={self.run_key or target.name} ====="
                    self._flush_log_line_locked(banner, routine=False)

                pending_ev = self._pending_events
                pending_lg = self._pending_logs
                self._pending_events = []
                self._pending_logs = []

                for rec, must_keep in pending_ev:
                    self._flush_event_locked(rec, must_keep=must_keep)
                for line, routine in pending_lg:
                    self._flush_log_line_locked(line, routine=routine)
        except Exception:
            pass

    def _flush_event_locked(self, record: dict[str, Any], *, must_keep: bool) -> None:
        assert self._run_dir is not None
        if not must_keep and self._events_bytes >= self._events_soft_cap:
            self._folded_events += 1
            if not self._events_folding_announced:
                self._events_folding_announced = True
                self._flush_log_line_locked(
                    f"[{utc_now_iso_ms()}] [WARN] events.jsonl reached soft cap "
                    f"({self._events_soft_cap} bytes); folding routine fast polling events.",
                    routine=False,
                )
            return
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        self._events_bytes += _append_line_no_lock(self._run_dir / "events.jsonl", line)

    def _flush_log_line_locked(self, line: str, *, routine: bool) -> None:
        assert self._run_dir is not None
        if routine and self._log_bytes >= self._log_soft_cap:
            self._folded_logs += 1
            if not self._log_folding_announced:
                self._log_folding_announced = True
                self._log_bytes += _append_line_no_lock(
                    self._run_dir / "orchestrator.log",
                    f"[{utc_now_iso_ms()}] [WARN] orchestrator.log reached soft cap "
                    f"({self._log_soft_cap} bytes); folding routine progress lines.",
                )
            return
        self._log_bytes += _append_line_no_lock(self._run_dir / "orchestrator.log", line)

    def _emit_event(self, record: dict[str, Any], *, must_keep: bool = True) -> None:
        try:
            with self._lock:
                if not self._bound:
                    if len(self._pending_events) < _MAX_PRE_BIND_BUFFER or must_keep:
                        self._pending_events.append((record, must_keep))
                    else:
                        self._folded_events += 1
                    return
                self._flush_event_locked(record, must_keep=must_keep)
        except Exception:
            pass

    def _emit_log(self, line: str, *, routine: bool = False, env: Mapping[str, str] | None = None) -> None:
        try:
            clean = redact_text_secrets(line, _collect_env_secrets(env))
            with self._lock:
                if not self._bound:
                    if len(self._pending_logs) < _MAX_PRE_BIND_BUFFER or not routine:
                        self._pending_logs.append((clean, routine))
                    else:
                        self._folded_logs += 1
                    return
                self._flush_log_line_locked(clean, routine=routine)
        except Exception:
            pass

    def _make_record(
        self,
        *,
        ev_type: str,
        tool: str,
        op: str,
        state: str | None = None,
        step: str | None = None,
        argv_redacted: list[str] | None = None,
        dur_ms: float | None = None,
        rc: int | None = None,
        ok: bool | None = None,
        err_class: str | None = None,
        retryable: bool | None = None,
        stderr_tail: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            eff_state = state if state is not None else self._current_state
            eff_step = step if step is not None else self._current_step
        return {
            "ts": utc_now_iso_ms(),
            "mono_s": self._mono_s(),
            "type": ev_type,
            "state": eff_state,
            "step": eff_step,
            "tool": tool,
            "op": op,
            "argv_redacted": argv_redacted,
            "dur_ms": round(float(dur_ms), 2) if dur_ms is not None else None,
            "rc": int(rc) if rc is not None else None,
            "ok": ok,
            "err_class": err_class,
            "retryable": retryable,
            "stderr_tail": stderr_tail,
            "meta": meta or {},
        }

    def log_info(self, message: str, *, routine: bool = False) -> None:
        self._emit_log(f"[{utc_now_iso_ms()}] [INFO] {message}", routine=routine)

    def log_warn(self, message: str) -> None:
        self._emit_log(f"[{utc_now_iso_ms()}] [WARN] {message}", routine=False)

    def log_error(self, message: str, *, exc: BaseException | None = None) -> None:
        try:
            body = f"[{utc_now_iso_ms()}] [ERROR] {message}"
            if exc is not None:
                tb_str = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
                body = f"{body}\n{tb_str}"
            self._emit_log(body, routine=False)
        except Exception:
            pass

    def record_state(self, to_state: str, *, from_state: str | None = None, note: str = "") -> None:
        try:
            secret_env = _collect_env_secrets()
            clean_note = redact_text_secrets(note, secret_env)
            with self._lock:
                prev = from_state if from_state is not None else self._current_state
                self._current_state = str(to_state)
            rec = self._make_record(
                ev_type="state",
                state=str(to_state),
                tool="orchestrator",
                op="transition",
                ok=True,
                meta={"from_state": prev, "to_state": str(to_state), "note": clean_note},
            )
            self._emit_event(rec, must_keep=True)
            self._emit_log(
                f"[{rec['ts']}] [STATE] {prev or 'START'} -> {to_state}"
                + (f" ({clean_note})" if clean_note else ""),
                routine=False,
            )
        except Exception:
            pass

    def record_subproc(
        self,
        *,
        tool: str,
        op: str,
        argv: Sequence[str],
        dur_ms: float,
        rc: int | None,
        ok: bool,
        err_class: str | None = None,
        retryable: bool | None = None,
        stderr: str | bytes | None = None,
        env: Mapping[str, str] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        try:
            secret_env = _collect_env_secrets(env)
            argv_red = redact_argv(argv, secret_env)
            stderr_tail = redact_and_truncate_tail(
                stderr,
                max_bytes=STDERR_TAIL_MAX_BYTES,
                env=secret_env,
            )
            clean_meta: dict[str, Any] = {}
            if meta:
                for k, v in meta.items():
                    clean_meta[k] = redact_text_secrets(v, secret_env) if isinstance(v, str) else v
            rec = self._make_record(
                ev_type="subproc",
                tool=tool,
                op=op,
                argv_redacted=argv_red,
                dur_ms=dur_ms,
                rc=rc,
                ok=ok,
                err_class=err_class,
                retryable=retryable,
                stderr_tail=stderr_tail,
                meta=clean_meta,
            )
            must_keep = (not ok) or (float(dur_ms) > SLOW_CALL_THRESHOLD_MS)
            self._emit_event(rec, must_keep=must_keep)
            if not ok:
                self._emit_log(
                    f"[{rec['ts']}] [WARN] subproc failed tool={tool} op={op} rc={rc} "
                    f"dur_ms={rec['dur_ms']} err_class={err_class} retryable={retryable}"
                    + (f" stderr={stderr_tail.splitlines()[-1][:240]}" if stderr_tail else ""),
                    routine=False,
                )
            elif float(dur_ms) > SLOW_CALL_THRESHOLD_MS:
                self._emit_log(
                    f"[{rec['ts']}] [WARN] slow subproc tool={tool} op={op} dur_ms={rec['dur_ms']} rc={rc}",
                    routine=False,
                )
        except Exception:
            pass

    def record_retry(
        self,
        *,
        label: str,
        attempt: int,
        max_attempts: int,
        delay_s: float,
        exc: BaseException | None = None,
        tool: str = "orchestrator",
        op: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        try:
            secret_env = _collect_env_secrets()
            err_cls = exc.error_class.value if isinstance(exc, RunnerError) else (type(exc).__name__ if exc else None)
            retryable = exc.retryable if isinstance(exc, RunnerError) else True
            msg = redact_text_secrets(str(exc) if exc is not None else "", secret_env)
            rec_meta = {
                "label": label,
                "attempt": int(attempt),
                "max_attempts": int(max_attempts),
                "delay_s": round(float(delay_s), 2),
                "message": msg[:512],
                **(meta or {}),
            }
            rec = self._make_record(
                ev_type="retry",
                tool=tool,
                op=op or label,
                ok=False,
                err_class=err_cls,
                retryable=retryable,
                stderr_tail=redact_and_truncate_tail(msg, max_bytes=STDERR_TAIL_MAX_BYTES, env=secret_env),
                meta=rec_meta,
            )
            self._emit_event(rec, must_keep=True)
            self._emit_log(
                f"[{rec['ts']}] [WARN] retry label={label} attempt={attempt}/{max_attempts} "
                f"delay_s={delay_s:.1f} err={err_cls}: {msg}",
                routine=False,
            )
        except Exception:
            pass

    def record_swallowed_error(
        self,
        location: str,
        exc: BaseException,
        *,
        fallback: str = "",
        meta: dict[str, Any] | None = None,
    ) -> None:
        try:
            secret_env = _collect_env_secrets()
            err_cls = exc.error_class.value if isinstance(exc, RunnerError) else type(exc).__name__
            retryable = exc.retryable if isinstance(exc, RunnerError) else False
            msg = redact_text_secrets(str(exc), secret_env)
            rec_meta = {
                "location": location,
                "fallback": fallback,
                "message": msg[:512],
                **(meta or {}),
            }
            rec = self._make_record(
                ev_type="swallowed_err",
                tool="orchestrator",
                op=location,
                ok=False,
                err_class=err_cls,
                retryable=retryable,
                stderr_tail=redact_and_truncate_tail(msg, max_bytes=STDERR_TAIL_MAX_BYTES, env=secret_env),
                meta=rec_meta,
            )
            self._emit_event(rec, must_keep=True)
            self._emit_log(
                f"[{rec['ts']}] [WARN] swallowed_err location={location} err={err_cls}: {msg}"
                + (f" (fallback={fallback})" if fallback else ""),
                routine=False,
            )
        except Exception:
            pass

    def record_step_tail(
        self,
        *,
        step_id: str,
        job_name: str,
        exit_code: int | None,
        tail: str | bytes | None,
        reason: str = "",
        env: Mapping[str, str] | None = None,
    ) -> None:
        try:
            secret_env = _collect_env_secrets(env)
            clean_tail = redact_and_truncate_tail(
                tail,
                max_bytes=STEP_TAIL_MAX_BYTES,
                max_lines=STEP_TAIL_MAX_LINES,
                env=secret_env,
            )
            short_tail = redact_and_truncate_tail(
                clean_tail,
                max_bytes=STDERR_TAIL_MAX_BYTES,
                env=secret_env,
            )
            clean_reason = redact_text_secrets(reason, secret_env)
            rec = self._make_record(
                ev_type="step_tail",
                step=step_id,
                tool="remote",
                op=job_name,
                rc=exit_code,
                ok=(exit_code == 0),
                err_class=None if exit_code == 0 else "STEP_FAILED",
                retryable=False,
                stderr_tail=short_tail,
                meta={
                    "job": job_name,
                    "reason": clean_reason,
                    "lines": len(clean_tail.splitlines()) if clean_tail else 0,
                    "step_tail": clean_tail,
                },
            )
            self._emit_event(rec, must_keep=True)
            header = (
                f"[{rec['ts']}] [STEP_TAIL] step={step_id} job={job_name} "
                f"rc={exit_code}" + (f" reason={clean_reason}" if clean_reason else "")
            )
            if clean_tail:
                self._emit_log(f"{header}\n{clean_tail}", routine=False)
            else:
                self._emit_log(f"{header} (empty remote log_tail)", routine=False)
        except Exception:
            pass

    def record_step_metrics(
        self,
        *,
        step_id: str,
        kind: str | None,
        gpu: str | None,
        duration_s: float | None,
        gpu_metrics: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Record per-step GPU utilization metrics into events.jsonl and warn immediately if underutilized."""
        alert = evaluate_step_gpu_alert(
            step_id=step_id,
            kind=kind,
            gpu=gpu,
            duration_s=duration_s,
            gpu_metrics=gpu_metrics,
        )
        try:
            if not isinstance(gpu_metrics, Mapping):
                return alert
            meta = {
                "kind": kind,
                "gpu": gpu,
                "duration_s": round(float(duration_s), 3) if duration_s is not None else None,
                "gpu_metrics": dict(gpu_metrics),
                "alert_code": alert["code"] if alert else None,
            }
            rec = self._make_record(
                ev_type="step_metrics",
                step=step_id,
                tool="remote",
                op="gpu_metrics",
                ok=(alert is None),
                meta=meta,
            )
            self._emit_event(rec, must_keep=True)
            if alert is not None:
                self._emit_log(f"[{rec['ts']}] {alert['suggestion']}", routine=False)
        except Exception:
            pass
        return alert

    def record_step_alert(self, alert: Mapping[str, Any]) -> None:
        """Record a runtime step health alert (cpu_stall / gpu_idle_chatty / ram_high) into events.jsonl + log."""
        try:
            secret_env = _collect_env_secrets()
            code = str(alert.get("code") or "unknown")
            step_id = str(alert.get("step_id") or "")
            msg = redact_text_secrets(str(alert.get("message") or ""), secret_env)
            tail = redact_and_truncate_tail(
                str(alert.get("log_tail") or ""), max_bytes=STDERR_TAIL_MAX_BYTES, env=secret_env
            )
            rec = self._make_record(
                ev_type="step_alert",
                step=step_id or None,
                tool="health",
                op=code,
                ok=False,
                stderr_tail=tail or None,
                meta={
                    "seq": alert.get("seq"),
                    "code": code,
                    "severity": alert.get("severity", "warning"),
                    "action": alert.get("action", "warn"),
                    "attempt": alert.get("attempt"),
                    "message": msg[:512],
                    "telemetry": dict(alert.get("telemetry") or {})
                    if isinstance(alert.get("telemetry"), Mapping)
                    else {},
                },
            )
            self._emit_event(rec, must_keep=True)
            self._emit_log(
                f"[{rec['ts']}] [ALERT:{code}] seq={alert.get('seq')} step={step_id} {msg}",
                routine=False,
            )
        except Exception:
            pass

    def record_run_end(
        self,
        *,
        final_state: str,
        note: str = "",
        exc: BaseException | None = None,
        cu_summary: dict[str, Any] | None = None,
        extra_meta: dict[str, Any] | None = None,
    ) -> None:
        try:
            secret_env = _collect_env_secrets()
            clean_note = redact_text_secrets(note, secret_env)
            err_cls: str | None = None
            retryable: bool | None = None
            err_msg: str | None = None
            if exc is not None:
                err_cls = exc.error_class.value if isinstance(exc, RunnerError) else type(exc).__name__
                retryable = exc.retryable if isinstance(exc, RunnerError) else False
                err_msg = redact_text_secrets(str(exc), secret_env)
            with self._lock:
                folded_ev = self._folded_events
                folded_lg = self._folded_logs
            rec = self._make_record(
                ev_type="run_end",
                state=final_state,
                tool="orchestrator",
                op="run_end",
                ok=(final_state == "DONE" and exc is None),
                err_class=err_cls,
                retryable=retryable,
                stderr_tail=redact_and_truncate_tail(err_msg, max_bytes=STDERR_TAIL_MAX_BYTES, env=secret_env)
                if err_msg
                else "",
                meta={
                    "run_key": self.run_key,
                    "final_state": final_state,
                    "note": clean_note,
                    "error": err_msg,
                    "folded_events": folded_ev,
                    "folded_logs": folded_lg,
                    "cu": cu_summary,
                    **(extra_meta or {}),
                },
            )
            self._emit_event(rec, must_keep=True)
            summary_line = (
                f"[{rec['ts']}] [RUN_END] final_state={final_state} "
                f"mono_s={rec['mono_s']} folded_events={folded_ev}"
                + (f" note={clean_note}" if clean_note else "")
            )
            if exc is not None:
                tb_str = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
                self._emit_log(f"{summary_line}\n{tb_str}", routine=False)
            else:
                self._emit_log(summary_line, routine=False)
        except Exception:
            pass


def prepare_truncated_events_file(
    events_path: Path,
    *,
    max_bytes: int = DRIVE_EVENTS_UPLOAD_MAX_BYTES,
) -> tuple[Path, bool]:
    """Return `(upload_path, should_unlink)` ensuring uploaded `events.jsonl` is <= `max_bytes` and line-aligned."""
    size = events_path.stat().st_size
    if size <= max_bytes:
        return (events_path, False)
    with events_path.open("rb") as fh:
        fh.seek(max(0, size - max_bytes))
        chunk = fh.read()
    nl = chunk.find(b"\n")
    if nl != -1 and nl + 1 < len(chunk):
        chunk = chunk[nl + 1 :]
    tmp_path = events_path.with_name(f"events.upload.{os.getpid()}.jsonl")
    tmp_path.write_bytes(chunk)
    return (tmp_path, True)


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(float(sorted_vals[0]), 2)
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = k - lo
    val = float(sorted_vals[lo]) + frac * (float(sorted_vals[hi]) - float(sorted_vals[lo]))
    return round(val, 2)


def _read_events_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                events.append(obj)
        except json.JSONDecodeError:
            continue
    return events


def _compute_stage_durations(
    state_data: dict[str, Any] | None,
    events: list[dict[str, Any]],
) -> tuple[float, list[dict[str, Any]]]:
    """Compute per-stage wall-clock duration (seconds & %) from state events or state_history."""
    timeline: list[tuple[str, str | None, float | None]] = []

    state_events = [e for e in events if e.get("type") == "state" and e.get("state")]
    if len(state_events) >= 2:
        for ev in state_events:
            timeline.append((str(ev["state"]), ev.get("ts"), ev.get("mono_s")))
        # Close out the last active stage with run_end if the last state wasn't already terminal
        run_ends = [e for e in events if e.get("type") == "run_end"]
        if run_ends and str(state_events[-1]["state"]) not in ("DONE", "FAILED", "ABORTED"):
            re_ev = run_ends[-1]
            timeline.append((str(re_ev.get("state") or state_events[-1]["state"]), re_ev.get("ts"), re_ev.get("mono_s")))
    elif state_data and isinstance(state_data.get("state_history"), list):
        for entry in state_data["state_history"]:
            if isinstance(entry, dict) and entry.get("state"):
                timeline.append((str(entry["state"]), entry.get("ts"), None))

    durations: dict[str, float] = {}
    order: list[str] = []
    for idx in range(len(timeline) - 1):
        st_name, ts1, mono1 = timeline[idx]
        _next_st, ts2, mono2 = timeline[idx + 1]
        wall_dt: float | None = None
        if ts1 and ts2:
            try:
                wall_dt = max(0.0, (parse_iso_utc(ts2) - parse_iso_utc(ts1)).total_seconds())
            except ValueError:
                wall_dt = None
        dt = 0.0
        if mono1 is not None and mono2 is not None and float(mono2) >= float(mono1):
            mono_dt = float(mono2) - float(mono1)
            # Use sub-second mono_dt when consistent with wall clock (same process)
            if wall_dt is None or abs(mono_dt - wall_dt) <= 5.0:
                dt = mono_dt
            else:
                dt = wall_dt
        elif wall_dt is not None:
            dt = wall_dt

        if st_name not in durations:
            durations[st_name] = 0.0
            order.append(st_name)
        durations[st_name] += dt

    total_wall = round(sum(durations.values()), 3)
    stages_list: list[dict[str, Any]] = []
    for st_name in order:
        dur = round(durations[st_name], 3)
        pct = round((dur / total_wall) * 100.0, 2) if total_wall > 0 else 0.0
        stages_list.append({"state": st_name, "duration_s": dur, "pct": pct})
    return total_wall, stages_list


def _aggregate_subprocs(
    subproc_events: list[dict[str, Any]],
    *,
    include_run_key: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    total_calls = 0
    total_failures = 0
    total_dur_ms = 0.0
    all_entries: list[dict[str, Any]] = []

    for ev in subproc_events:
        tool = str(ev.get("tool") or "unknown")
        op = str(ev.get("op") or "unknown")
        dur = float(ev.get("dur_ms") or 0.0)
        ok = bool(ev.get("ok", True))
        total_calls += 1
        total_dur_ms += dur
        if not ok:
            total_failures += 1

        g = groups.setdefault((tool, op), {"durs": [], "failures": 0, "total_ms": 0.0})
        g["durs"].append(dur)
        g["total_ms"] += dur
        if not ok:
            g["failures"] += 1

        entry: dict[str, Any] = {
            "ts": ev.get("ts"),
            "state": ev.get("state"),
            "step": ev.get("step"),
            "tool": tool,
            "op": op,
            "dur_ms": round(dur, 2),
            "rc": ev.get("rc"),
            "ok": ok,
            "err_class": ev.get("err_class"),
            "argv_redacted": list(ev.get("argv_redacted") or [])[:12],
        }
        if include_run_key and ev.get("_run_key"):
            entry["run_key"] = ev["_run_key"]
        all_entries.append(entry)

    stats: list[dict[str, Any]] = []
    for (tool, op), g in groups.items():
        durs = sorted(g["durs"])
        cnt = len(durs)
        fails = int(g["failures"])
        stats.append(
            {
                "tool": tool,
                "op": op,
                "count": cnt,
                "failures": fails,
                "failure_rate": round(fails / cnt, 4) if cnt > 0 else 0.0,
                "total_ms": round(float(g["total_ms"]), 2),
                "p50_ms": _percentile(durs, 50.0),
                "p95_ms": _percentile(durs, 95.0),
                "max_ms": round(float(durs[-1]), 2) if durs else 0.0,
            }
        )
    stats.sort(key=lambda x: (-x["total_ms"], -x["count"], x["tool"], x["op"]))

    top_slow = sorted(all_entries, key=lambda x: -float(x["dur_ms"]))[:5]
    summary = {
        "total_calls": total_calls,
        "total_failures": total_failures,
        "overall_failure_rate": round(total_failures / total_calls, 4) if total_calls > 0 else 0.0,
        "total_dur_ms": round(total_dur_ms, 2),
    }
    return summary, stats, top_slow


def _shrink_summary_to_budget(summary: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Ensure serialized diagnose summary stays strictly <= `max_bytes` (e.g. <20 KB for Drive upload)."""

    def _size(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    if _size(summary) <= max_bytes:
        return summary

    trimmed = json.loads(json.dumps(summary, ensure_ascii=False))
    trimmed["truncated"] = True

    # Step 1: Trim remote_tails first (keep last 2, shrink each tail to 1500 -> 600 bytes)
    fa = trimmed.get("failure_analysis") or {}
    if isinstance(fa.get("remote_tails"), list):
        fa["remote_tails"] = fa["remote_tails"][-2:]
        for item in fa["remote_tails"]:
            if isinstance(item, dict) and isinstance(item.get("tail"), str):
                item["tail"] = redact_and_truncate_tail(item["tail"], max_bytes=1500)
    if _size(trimmed) <= max_bytes:
        return trimmed

    # Step 2: Trim argv_redacted in top_slow_subprocs
    for item in trimmed.get("top_slow_subprocs") or []:
        if isinstance(item, dict) and isinstance(item.get("argv_redacted"), list):
            item["argv_redacted"] = [str(x)[:60] for x in item["argv_redacted"][:6]]
    if _size(trimmed) <= max_bytes:
        return trimmed

    # Step 3: Trim retry/swallowed item lists and remote tail further
    for section_key in ("retries", "swallowed_errors"):
        sec = trimmed.get(section_key)
        if isinstance(sec, dict) and isinstance(sec.get("items"), list):
            sec["items"] = sec["items"][-8:]
    if isinstance(fa.get("remote_tails"), list):
        fa["remote_tails"] = fa["remote_tails"][-1:]
        for item in fa["remote_tails"]:
            if isinstance(item, dict) and isinstance(item.get("tail"), str):
                item["tail"] = redact_and_truncate_tail(item["tail"], max_bytes=600)
    if _size(trimmed) <= max_bytes:
        return trimmed

    # Step 4: Hard trim remaining lists
    if isinstance(trimmed.get("subproc_stats"), list):
        trimmed["subproc_stats"] = trimmed["subproc_stats"][:15]
    for section_key in ("retries", "swallowed_errors"):
        sec = trimmed.get(section_key)
        if isinstance(sec, dict) and isinstance(sec.get("items"), list):
            sec["items"] = sec["items"][-3:]
    if isinstance(fa.get("remote_tails"), list):
        fa["remote_tails"] = []
    gpu_u = trimmed.get("gpu_utilization")
    if isinstance(gpu_u, dict) and isinstance(gpu_u.get("steps"), list):
        gpu_u["steps"] = gpu_u["steps"][:8]
    return trimmed


def diagnose_run(run_dir: Path, *, max_summary_bytes: int | None = None) -> dict[str, Any]:
    """Offline (0 network, 0 CU) diagnostic report for a single run directory."""
    run_path = Path(run_dir)
    state_path = run_path / "run_state.json"
    ledger_path = run_path / "cu_ledger.jsonl"
    events_path = run_path / "events.jsonl"

    if not run_path.is_dir() or not (state_path.is_file() or events_path.is_file()):
        raise RunnerError(
            ErrorClass.NOT_FOUND,
            f"No run diagnostics found in '{run_path}'.",
            exit_code=ExitCode.NOT_FOUND,
        )

    state_data: dict[str, Any] | None = None
    if state_path.is_file():
        try:
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state_data = None

    events = _read_events_jsonl(events_path)
    run_key = str((state_data or {}).get("run_key") or run_path.name)
    task = (state_data or {}).get("task")
    final_state = str((state_data or {}).get("state") or "UNKNOWN")

    run_end_events = [e for e in events if e.get("type") == "run_end"]
    if final_state == "UNKNOWN" and run_end_events:
        final_state = str(run_end_events[-1].get("state") or "UNKNOWN")

    # 1. Stage wall-clock breakdown
    total_wall_s, stages = _compute_stage_durations(state_data, events)

    # 2. Subprocess stats & Top-5 slowest
    subproc_events = [e for e in events if e.get("type") == "subproc"]
    subproc_summary, subproc_stats, top_slow_subprocs = _aggregate_subprocs(subproc_events)

    # 3. Retries & swallowed degradations
    retry_events = [e for e in events if e.get("type") == "retry"]
    retries_by_label: dict[str, int] = {}
    retry_items: list[dict[str, Any]] = []
    for ev in retry_events:
        meta = ev.get("meta") or {}
        label = str(meta.get("label") or ev.get("op") or "unknown")
        retries_by_label[label] = retries_by_label.get(label, 0) + 1
        retry_items.append(
            {
                "ts": ev.get("ts"),
                "state": ev.get("state"),
                "step": ev.get("step"),
                "label": label,
                "attempt": meta.get("attempt"),
                "max_attempts": meta.get("max_attempts"),
                "delay_s": meta.get("delay_s"),
                "err_class": ev.get("err_class"),
                "message": str(meta.get("message") or ev.get("stderr_tail") or "")[:240],
            }
        )

    swallowed_events = [e for e in events if e.get("type") == "swallowed_err"]
    swallowed_by_loc: dict[str, int] = {}
    swallowed_items: list[dict[str, Any]] = []
    for ev in swallowed_events:
        meta = ev.get("meta") or {}
        loc = str(meta.get("location") or ev.get("op") or "unknown")
        swallowed_by_loc[loc] = swallowed_by_loc.get(loc, 0) + 1
        swallowed_items.append(
            {
                "ts": ev.get("ts"),
                "state": ev.get("state"),
                "step": ev.get("step"),
                "location": loc,
                "err_class": ev.get("err_class"),
                "fallback": meta.get("fallback") or "",
                "message": str(meta.get("message") or ev.get("stderr_tail") or "")[:240],
            }
        )

    # 4. Failure root cause & remote tails
    step_tail_events = [e for e in events if e.get("type") == "step_tail"]
    remote_tails: list[dict[str, Any]] = []
    for ev in step_tail_events[-3:]:
        meta = ev.get("meta") or {}
        remote_tails.append(
            {
                "ts": ev.get("ts"),
                "step": ev.get("step"),
                "job": meta.get("job") or ev.get("op"),
                "rc": ev.get("rc"),
                "reason": meta.get("reason") or "",
                "tail": str(meta.get("step_tail") or ev.get("stderr_tail") or ""),
            }
        )

    failed_steps: list[dict[str, Any]] = []
    if state_data and isinstance(state_data.get("steps"), dict):
        for sid, sinfo in state_data["steps"].items():
            if isinstance(sinfo, dict) and sinfo.get("status") not in ("done", "pending"):
                failed_steps.append(
                    {
                        "step": sid,
                        "status": sinfo.get("status"),
                        "attempts": sinfo.get("attempts"),
                        "gpu": sinfo.get("gpu"),
                        "last_error": sinfo.get("last_error"),
                    }
                )

    is_failed = final_state in ("FAILED", "ABORTED")
    root_cause: str | None = None
    if is_failed:
        if run_end_events:
            re_meta = run_end_events[-1].get("meta") or {}
            root_cause = re_meta.get("error") or re_meta.get("note") or None
        if not root_cause and failed_steps:
            root_cause = f"step '{failed_steps[-1]['step']}': {failed_steps[-1].get('last_error') or failed_steps[-1].get('status')}"
        if not root_cause:
            unrecovered_subprocs = [
                e
                for idx, e in enumerate(subproc_events)
                if e.get("ok") is False
                and not any(
                    later.get("ok") is True
                    and later.get("tool") == e.get("tool")
                    and later.get("op") == e.get("op")
                    for later in subproc_events[idx + 1 :]
                )
            ]
            if unrecovered_subprocs:
                last_f = unrecovered_subprocs[-1]
                root_cause = (
                    f"{last_f.get('tool')}.{last_f.get('op')} failed "
                    f"(rc={last_f.get('rc')}, err_class={last_f.get('err_class')}): "
                    f"{str(last_f.get('stderr_tail') or '')[:200]}"
                )
        if not root_cause and state_data and state_data.get("state_history"):
            root_cause = str(state_data["state_history"][-1].get("note") or "") or None
        if not root_cause:
            failed_subprocs = [e for e in subproc_events if e.get("ok") is False]
            if failed_subprocs:
                last_f = failed_subprocs[-1]
                root_cause = (
                    f"{last_f.get('tool')}.{last_f.get('op')} failed "
                    f"(rc={last_f.get('rc')}, err_class={last_f.get('err_class')}): "
                    f"{str(last_f.get('stderr_tail') or '')[:200]}"
                )

    # 5. Per-step GPU utilization & automated underutilization alerts
    gpu_steps_map: dict[str, dict[str, Any]] = {}
    gpu_steps_order: list[str] = []
    for ev in events:
        if ev.get("type") == "step_metrics" and ev.get("step"):
            sid = str(ev["step"])
            meta = ev.get("meta") or {}
            gm = meta.get("gpu_metrics")
            if isinstance(gm, dict):
                if sid not in gpu_steps_map:
                    gpu_steps_order.append(sid)
                gpu_steps_map[sid] = {
                    "step": sid,
                    "kind": meta.get("kind"),
                    "gpu": meta.get("gpu"),
                    "duration_s": meta.get("duration_s"),
                    "gpu_metrics": gm,
                }
    if state_data and isinstance(state_data.get("steps"), dict):
        for sid, sinfo in state_data["steps"].items():
            if not isinstance(sinfo, dict):
                continue
            gm = sinfo.get("gpu_metrics")
            if isinstance(gm, dict):
                if sid not in gpu_steps_map:
                    gpu_steps_order.append(sid)
                gpu_steps_map[sid] = {
                    "step": sid,
                    "kind": sinfo.get("kind"),
                    "gpu": sinfo.get("gpu"),
                    "duration_s": sinfo.get("duration_s"),
                    "gpu_metrics": gm,
                }

    gpu_util_steps: list[dict[str, Any]] = []
    gpu_util_alerts: list[dict[str, Any]] = []
    for sid in gpu_steps_order:
        rec_g = gpu_steps_map[sid]
        gm = rec_g["gpu_metrics"]
        gpu_util_steps.append(
            {
                "step": sid,
                "kind": rec_g.get("kind"),
                "gpu": rec_g.get("gpu"),
                "duration_s": rec_g.get("duration_s"),
                "samples": gm.get("samples"),
                "gpu_util_mean": gm.get("gpu_util_mean"),
                "gpu_util_p50": gm.get("gpu_util_p50"),
                "gpu_util_p90": gm.get("gpu_util_p90"),
                "gpu_util_max": gm.get("gpu_util_max"),
                "vram_peak_mb": gm.get("vram_peak_mb"),
                "vram_total_mb": gm.get("vram_total_mb"),
                "vram_peak_pct": gm.get("vram_peak_pct"),
            }
        )
        alert = evaluate_step_gpu_alert(
            step_id=sid,
            kind=rec_g.get("kind"),
            gpu=rec_g.get("gpu"),
            duration_s=rec_g.get("duration_s"),
            gpu_metrics=gm,
        )
        if alert is not None:
            gpu_util_alerts.append(alert)

    # CU summary
    cu_summary: dict[str, Any] = {}
    if ledger_path.is_file():
        try:
            cu_summary = CULedger(ledger_path, run_key).summarize_total()
        except Exception:
            cu_summary = {}
    if state_data and isinstance(state_data.get("cu"), dict):
        cu_st = state_data["cu"]
        cu_summary = {
            **cu_summary,
            "budget": cu_st.get("budget"),
            "mode": cu_st.get("mode", "per_vm"),
            "consumed_total_state": cu_st.get("consumed_total"),
            "cu_own_est": cu_st.get("consumed_own_est", cu_st.get("consumed_total")),
            "account_delta": cu_st.get("account_delta_total"),
            "rate_source": cu_st.get("rate_source"),
            "effective_rate_per_hr": cu_st.get("effective_rate_per_hr"),
            "last_balance": cu_st.get("last_balance"),
            "last_active_assignments": cu_st.get("last_active_assignments"),
            "last_api_rate_per_hr": cu_st.get("last_api_rate_per_hr"),
            "min_account_balance": cu_st.get("min_account_balance"),
            "account_delta_cap": cu_st.get("account_delta_cap"),
            "untracked_vm_burn_active": bool(cu_st.get("untracked_vm_burn_active", False)),
            "untracked_vm_burn_warnings": int(cu_st.get("untracked_vm_burn_warnings") or 0),
            "tripped": cu_st.get("tripped"),
            "trip_reason": cu_st.get("trip_reason"),
        }

    event_counts: dict[str, int] = {}
    for ev in events:
        et = str(ev.get("type") or "unknown")
        event_counts[et] = event_counts.get(et, 0) + 1
    folded_events = int(((run_end_events[-1].get("meta") or {}).get("folded_events") or 0)) if run_end_events else 0

    history = (state_data or {}).get("state_history") or []
    created_at = history[0].get("ts") if history else (events[0].get("ts") if events else None)
    finished_at = history[-1].get("ts") if history else (events[-1].get("ts") if events else None)

    report: dict[str, Any] = {
        "schema_version": 1,
        "run_key": run_key,
        "dir_name": run_path.name,
        "task": task,
        "state": final_state,
        "created_at": created_at,
        "finished_at": finished_at,
        "gpu_history": list((state_data or {}).get("gpu_history") or []),
        "total_wall_s": total_wall_s,
        "stages": stages,
        "subproc_summary": subproc_summary,
        "subproc_stats": subproc_stats,
        "top_slow_subprocs": top_slow_subprocs,
        "retries": {
            "count": len(retry_events),
            "by_label": retries_by_label,
            "items": retry_items[-20:],
        },
        "swallowed_errors": {
            "count": len(swallowed_events),
            "by_location": swallowed_by_loc,
            "items": swallowed_items[-20:],
        },
        "failure_analysis": {
            "failed": is_failed,
            "final_state": final_state,
            "root_cause": root_cause,
            "failed_steps": failed_steps,
            "remote_tails": remote_tails,
        },
        "gpu_utilization": {
            "steps": gpu_util_steps,
            "alerts": gpu_util_alerts,
        },
        "cu": cu_summary,
        "event_counts": event_counts,
        "folded_events": folded_events,
    }
    if max_summary_bytes is not None:
        return _shrink_summary_to_budget(report, max_summary_bytes)
    return report


def _run_dir_sort_key(run_dir: Path) -> float:
    """Sort key (epoch seconds) favoring latest state_history/events timestamp, falling back to mtime."""
    for fname in ("run_state.json", "events.jsonl"):
        p = run_dir / fname
        if not p.is_file():
            continue
        if fname == "run_state.json":
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                hist = data.get("state_history") or []
                if hist and isinstance(hist[-1], dict) and hist[-1].get("ts"):
                    return parse_iso_utc(str(hist[-1]["ts"])).timestamp()
            except Exception:
                pass
        try:
            return p.stat().st_mtime
        except OSError:
            pass
    try:
        return run_dir.stat().st_mtime
    except OSError:
        return 0.0


def _build_optimization_priorities(
    *,
    subproc_stats: list[dict[str, Any]],
    retries_by_label: dict[str, int],
    swallowed_by_loc: dict[str, int],
    stage_totals: list[dict[str, Any]],
    gpu_alerts: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    priorities: list[dict[str, Any]] = []

    for ga in (gpu_alerts or [])[:5]:
        priorities.append(
            {
                "priority": ga.get("severity") or "medium",
                "category": "gpu_utilization",
                "target": f"{ga.get('run_key') or 'run'}:{ga.get('step')}",
                "metric": (
                    f"{ga.get('code')} gpu={ga.get('gpu')} util_p50={ga.get('gpu_util_p50')}% "
                    f"vram_peak={ga.get('vram_peak_mb')}MB"
                ),
                "suggestion": str(ga.get("suggestion") or ""),
            }
        )

    for st in subproc_stats:
        if st["failures"] >= 2 or (st["count"] >= 3 and st["failure_rate"] >= 0.1):
            priorities.append(
                {
                    "priority": "high",
                    "category": "subproc_reliability",
                    "target": f"{st['tool']}.{st['op']}",
                    "metric": f"failure_rate={st['failure_rate'] * 100:.1f}% ({st['failures']}/{st['count']})",
                    "suggestion": f"Investigate recurring failures in {st['tool']}.{st['op']} and harden error/retry handling.",
                }
            )
        elif st["p95_ms"] >= 10000.0 or st["total_ms"] >= 60000.0:
            priorities.append(
                {
                    "priority": "medium",
                    "category": "subproc_latency",
                    "target": f"{st['tool']}.{st['op']}",
                    "metric": f"p95_ms={st['p95_ms']} max_ms={st['max_ms']} total_ms={st['total_ms']}",
                    "suggestion": f"Optimize or reduce polling frequency for slow call {st['tool']}.{st['op']}.",
                }
            )

    for label, cnt in sorted(retries_by_label.items(), key=lambda kv: -kv[1])[:5]:
        if cnt >= 2:
            priorities.append(
                {
                    "priority": "high" if cnt >= 5 else "medium",
                    "category": "retries",
                    "target": label,
                    "metric": f"retries={cnt}",
                    "suggestion": f"Reduce transient retries on '{label}' (check timeout/proxy/backoff tuning).",
                }
            )

    for loc, cnt in sorted(swallowed_by_loc.items(), key=lambda kv: -kv[1])[:5]:
        if cnt >= 2:
            priorities.append(
                {
                    "priority": "medium",
                    "category": "swallowed_degradation",
                    "target": loc,
                    "metric": f"count={cnt}",
                    "suggestion": f"Audit silent degradation at '{loc}' so fallback does not hide real regressions.",
                }
            )

    overhead_pct = sum(
        float(s["pct"]) for s in stage_totals if s["state"] in ("PREFLIGHT", "STAGE0", "PROVISIONING", "COLLECTING", "TEARDOWN")
    )
    if overhead_pct >= 30.0:
        priorities.append(
            {
                "priority": "low",
                "category": "stage_overhead",
                "target": "non_running_stages",
                "metric": f"overhead_pct={overhead_pct:.1f}%",
                "suggestion": "High non-RUNNING stage share; consider env_snapshot caching or input prefetch.",
            }
        )

    rank = {"high": 0, "medium": 1, "low": 2}
    priorities.sort(key=lambda p: (rank.get(p["priority"], 3), p["category"], p["target"]))
    return priorities[:10]


def diagnose_all(state_root: Path, *, last: int = 10) -> dict[str, Any]:
    """Aggregate offline diagnostics across the most recent `last` runs (including archived dirs)."""
    runs_root = Path(state_root) / "runs"
    candidates: list[Path] = []
    if runs_root.is_dir():
        for entry in runs_root.iterdir():
            if entry.is_dir() and ((entry / "run_state.json").is_file() or (entry / "events.jsonl").is_file()):
                candidates.append(entry)

    candidates.sort(key=_run_dir_sort_key, reverse=True)
    selected = candidates[: max(1, int(last))]

    per_run_briefs: list[dict[str, Any]] = []
    state_dist: dict[str, int] = {}
    stage_secs: dict[str, float] = {}
    stage_order: list[str] = []
    pooled_subprocs: list[dict[str, Any]] = []
    retries_by_label: dict[str, int] = {}
    swallowed_by_loc: dict[str, int] = {}
    retries_total = 0
    swallowed_total = 0
    cu_total = 0.0
    pooled_gpu_alerts: list[dict[str, Any]] = []

    for rdir in selected:
        try:
            rep = diagnose_run(rdir)
        except RunnerError:
            continue
        rkey = rep["run_key"]
        st_val = rep["state"]
        state_dist[st_val] = state_dist.get(st_val, 0) + 1

        run_gpu_alerts = list((rep.get("gpu_utilization") or {}).get("alerts") or [])
        for ga in run_gpu_alerts:
            pooled_gpu_alerts.append({**ga, "run_key": rkey})

        for st_item in rep.get("stages") or []:
            sname = str(st_item["state"])
            if sname not in stage_secs:
                stage_secs[sname] = 0.0
                stage_order.append(sname)
            stage_secs[sname] += float(st_item["duration_s"])

        for ev in _read_events_jsonl(rdir / "events.jsonl"):
            if ev.get("type") == "subproc":
                ev_copy = dict(ev)
                ev_copy["_run_key"] = rkey
                pooled_subprocs.append(ev_copy)

        retries_total += int((rep.get("retries") or {}).get("count") or 0)
        for lbl, cnt in ((rep.get("retries") or {}).get("by_label") or {}).items():
            retries_by_label[lbl] = retries_by_label.get(lbl, 0) + int(cnt)

        swallowed_total += int((rep.get("swallowed_errors") or {}).get("count") or 0)
        for loc, cnt in ((rep.get("swallowed_errors") or {}).get("by_location") or {}).items():
            swallowed_by_loc[loc] = swallowed_by_loc.get(loc, 0) + int(cnt)

        cu_val = (rep.get("cu") or {}).get("consumed")
        if cu_val is None:
            cu_val = (rep.get("cu") or {}).get("consumed_total_state")
        if cu_val is not None:
            cu_total += float(cu_val)

        per_run_briefs.append(
            {
                "run_key": rkey,
                "dir_name": rep["dir_name"],
                "task": rep["task"],
                "state": st_val,
                "total_wall_s": rep["total_wall_s"],
                "cu_consumed": round(float(cu_val), 4) if cu_val is not None else 0.0,
                "subproc_count": int((rep.get("subproc_summary") or {}).get("total_calls") or 0),
                "retry_count": int((rep.get("retries") or {}).get("count") or 0),
                "swallowed_err_count": int((rep.get("swallowed_errors") or {}).get("count") or 0),
                "low_gpu_util_alerts": len(run_gpu_alerts),
                "root_cause": (rep.get("failure_analysis") or {}).get("root_cause"),
            }
        )

    total_wall_s = round(sum(stage_secs.values()), 3)
    stage_totals = [
        {
            "state": sname,
            "duration_s": round(stage_secs[sname], 3),
            "pct": round((stage_secs[sname] / total_wall_s) * 100.0, 2) if total_wall_s > 0 else 0.0,
        }
        for sname in stage_order
    ]

    subproc_summary, subproc_stats, top_slow_subprocs = _aggregate_subprocs(pooled_subprocs, include_run_key=True)
    optimization_priorities = _build_optimization_priorities(
        subproc_stats=subproc_stats,
        retries_by_label=retries_by_label,
        swallowed_by_loc=swallowed_by_loc,
        stage_totals=stage_totals,
        gpu_alerts=pooled_gpu_alerts,
    )

    return {
        "schema_version": 1,
        "mode": "all",
        "runs_analyzed": len(per_run_briefs),
        "last_requested": int(last),
        "state_distribution": state_dist,
        "total_wall_s": total_wall_s,
        "cu_total_consumed": round(cu_total, 4),
        "stages": stage_totals,
        "subproc_summary": subproc_summary,
        "subproc_stats": subproc_stats,
        "top_slow_subprocs": top_slow_subprocs,
        "retries": {
            "count": retries_total,
            "by_label": retries_by_label,
        },
        "swallowed_errors": {
            "count": swallowed_total,
            "by_location": swallowed_by_loc,
        },
        "gpu_utilization_alerts": pooled_gpu_alerts[:20],
        "optimization_priorities": optimization_priorities,
        "runs": per_run_briefs,
    }
