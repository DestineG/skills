"""Step failure classification and smart retry policy (Step A).

Rules (``retry.policy = "smart"``, the default):

1. *Transient* failures always remain retryable (bounded by ``max_retries``):
   exit 75 (EX_TEMPFAIL / cooperative stop), lost exit code (SIGKILL / VM loss), job missing on VM,
   SIGKILL/SIGTERM (137/143), or a log tail matching a known transient pattern
   (network / NCCL / Drive FUSE IO / CUDA hardware faults) or a user-supplied ``retry.transient_patterns`` regex.
2. *Non-transient* failures are retried only while their error signature keeps changing:
   - a **strong** signature (the last Python exception line of the log tail) repeating on two
     consecutive attempts -> stop immediately (deterministic bug; do not burn GPU on more retries);
   - a **weak** signature (no exception line, only ``rc=<n>``) repeating -> stop only if both attempts
     failed within ``retry.fast_fail_window_s`` seconds (default 60 s).

``retry.policy = "always"`` restores the legacy behaviour (retry every failure up to ``max_retries``).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Iterable, Mapping

RETRY_POLICIES: tuple[str, ...] = ("smart", "always")
DEFAULT_RETRY_POLICY = "smart"
DEFAULT_FAST_FAIL_WINDOW_S = 60.0
MAX_FAILURE_HISTORY = 10

# Exit codes that indicate infrastructure-level (not code-level) failure.
TRANSIENT_EXIT_CODES: frozenset[int] = frozenset({75, -1, 137, 143})

_BUILTIN_TRANSIENT_PATTERNS: tuple[str, ...] = (
    r"\bNCCL\b",
    r"ConnectionResetError|Connection reset by peer|ECONNRESET",
    r"ConnectionRefusedError|Connection refused",
    r"BrokenPipeError|Broken pipe",
    r"RemoteDisconnected|IncompleteRead|ChunkedEncodingError",
    r"ReadTimeout|ConnectTimeout|ReadTimeoutError|socket\.timeout|TimeoutError: \[Errno 110\]",
    r"Temporary failure in name resolution|Name or service not known|Network is unreachable",
    r"\bHTTP(?:Error)?\s*(?:Error\s*)?(?:500|502|503|504)\b|\b(?:502|503|504) (?:Bad Gateway|Service Unavailable|Gateway Time-?out)\b",
    r"Transport endpoint is not connected|Stale file handle|\[Errno 5\] Input/output error",
)
_TRANSIENT_RE = re.compile("|".join(f"(?:{p})" for p in _BUILTIN_TRANSIENT_PATTERNS))

# Hardware/VM-local GPU faults: retrying on the SAME VM is pointless, and holding the broken VM is forbidden;
# the orchestrator releases the faulty VM and re-acquires a fresh one (counted toward max_preemptions).
_HARDWARE_FAULT_PATTERNS: tuple[str, ...] = (
    r"CUDA error:\s*(?:unspecified launch failure|an illegal instruction was encountered|uncorrectable ECC error|device-side assert)",
    r"\bXid\b",
    r"ECC error",
    r"GPU has fallen off the bus",
    r"nvidia-smi[^\n]*failed",
)
_HARDWARE_RE = re.compile("|".join(f"(?:{p})" for p in _HARDWARE_FAULT_PATTERNS), re.IGNORECASE)

# A Python exception line, e.g. "RuntimeError: Error(s) in loading state_dict for Foo:" or
# "torch.OutOfMemoryError: CUDA out of memory." or "KeyError: 'head.weight'".
_EXC_LINE_RE = re.compile(
    r"^(?:[A-Za-z_][\w]*\.)*[A-Za-z_]\w*(?:Error|Exception|Exit|Interrupt|Failure)\b(?::.*)?$"
)
_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_LONG_NUM_RE = re.compile(r"\d{6,}")
_ATTEMPT_RE = re.compile(r"attempt\d+")
_WS_RE = re.compile(r"\s+")


def normalize_signature_line(line: str) -> str:
    """Strip volatile tokens (addresses, long ids, attempt numbers) so identical bugs hash identically."""
    s = _HEX_RE.sub("0x?", line.strip())
    s = _LONG_NUM_RE.sub("<n>", s)
    s = _ATTEMPT_RE.sub("attempt<n>", s)
    s = _WS_RE.sub(" ", s)
    return s[:300]


def extract_exception_line(tail: str) -> str | None:
    """Return the last Python exception line in a log tail, or None."""
    for raw in reversed((tail or "").splitlines()):
        line = raw.strip()
        if line and _EXC_LINE_RE.match(line):
            return line
    return None


def compute_signature(exit_code: int | None, tail: str) -> tuple[str, bool, str | None]:
    """Return ``(signature, is_strong, exception_line)``.

    Strong signatures hash the normalized last exception line plus exit code; weak ones are ``rc=<n>``.
    """
    exc_line = extract_exception_line(tail)
    if exc_line:
        norm = normalize_signature_line(exc_line)
        digest = hashlib.sha1(f"{exit_code}|{norm}".encode("utf-8", errors="replace")).hexdigest()[:16]
        return f"exc:{digest}", True, exc_line[:300]
    return f"rc={exit_code}", False, None


def _compile_user_patterns(patterns: Iterable[str]) -> list[re.Pattern[str]]:
    compiled: list[re.Pattern[str]] = []
    for p in patterns or ():
        try:
            compiled.append(re.compile(p))
        except re.error:
            continue
    return compiled


def classify_failure_kind(
    exit_code: int | None,
    tail: str = "",
    *,
    error: str | None = None,
    extra_transient_patterns: Iterable[str] = (),
) -> tuple[str, str]:
    """Return ``(kind, reason)`` where *kind* is ``'hardware'``, ``'transient'``, or ``'non_transient'``."""
    haystack = tail or ""
    hw = _HARDWARE_RE.search(haystack)
    if hw:
        return "hardware", f"hardware fault: {hw.group(0)[:80]}"
    if exit_code is None:
        return "transient", "no exit code (job lost)"
    if exit_code in TRANSIENT_EXIT_CODES:
        return "transient", f"transient exit code {exit_code}"
    if error and "went missing on VM" in error:
        return "transient", "job missing on VM"
    m = _TRANSIENT_RE.search(haystack)
    if m:
        return "transient", f"transient pattern: {m.group(0)[:80]}"
    for rx in _compile_user_patterns(extra_transient_patterns):
        m2 = rx.search(haystack)
        if m2:
            return "transient", f"user transient pattern: {m2.group(0)[:80]}"
    return "non_transient", "non-transient"


def classify_failure(
    exit_code: int | None,
    tail: str = "",
    *,
    error: str | None = None,
    extra_transient_patterns: Iterable[str] = (),
) -> tuple[bool, str]:
    """Return ``(is_transient, reason)`` for a failed step attempt (hardware faults return False)."""
    kind, reason = classify_failure_kind(
        exit_code, tail, error=error, extra_transient_patterns=extra_transient_patterns
    )
    return kind == "transient", reason


def build_failure_record(
    *,
    attempt: int,
    exit_code: int | None,
    tail: str,
    duration_s: float | None,
    at: str,
    error: str | None = None,
    extra_transient_patterns: Iterable[str] = (),
) -> dict[str, Any]:
    """Build a compact, JSON-safe failure record persisted under ``run_state.steps[<id>].failures``."""
    kind, reason = classify_failure_kind(
        exit_code, tail, error=error, extra_transient_patterns=extra_transient_patterns
    )
    signature, strong, exc_line = compute_signature(exit_code, tail)
    return {
        "attempt": int(attempt),
        "exit_code": exit_code,
        "duration_s": round(float(duration_s), 3) if duration_s is not None else None,
        "transient": kind == "transient",
        "hardware_fault": kind == "hardware",
        "reason": reason,
        "signature": signature,
        "signature_strong": strong,
        "exception": exc_line,
        "at": at,
    }


def append_failure(step_state: dict[str, Any], record: Mapping[str, Any]) -> None:
    hist = step_state.get("failures")
    if not isinstance(hist, list):
        hist = []
    hist.append(dict(record))
    step_state["failures"] = hist[-MAX_FAILURE_HISTORY:]


def should_retry_failed_step(
    step_state: Mapping[str, Any],
    *,
    policy: str = DEFAULT_RETRY_POLICY,
    fast_fail_window_s: float = DEFAULT_FAST_FAIL_WINDOW_S,
) -> tuple[bool, str]:
    """Decide whether a failed step should be retried (caller still enforces ``max_retries``).

    Returns ``(retry, reason)``.
    """
    if policy == "always":
        return True, "retry policy 'always'"
    hist = step_state.get("failures")
    if not isinstance(hist, list) or not hist:
        return True, "no failure record (legacy/unknown) -> retry"
    last = hist[-1]
    if last.get("transient"):
        return True, f"transient failure ({last.get('reason')})"
    if len(hist) < 2:
        return True, "first non-transient failure -> one diagnostic retry"
    prev = hist[-2]
    if prev.get("transient") or prev.get("signature") != last.get("signature"):
        return True, "error signature changed -> retry"
    if last.get("signature_strong"):
        return False, (
            f"deterministic failure: identical exception on consecutive attempts "
            f"({(last.get('exception') or last.get('signature'))!s:.200})"
        )
    d_last = last.get("duration_s")
    d_prev = prev.get("duration_s")
    window = float(fast_fail_window_s)
    if d_last is not None and d_prev is not None and float(d_last) < window and float(d_prev) < window:
        return False, (
            f"deterministic fast-fail: same {last.get('signature')} twice within {window:.0f}s "
            f"({float(d_prev):.1f}s, {float(d_last):.1f}s)"
        )
    return True, "weak signature repeated but not within fast-fail window -> retry"
