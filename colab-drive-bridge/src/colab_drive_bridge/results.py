"""Unified structured results, exit codes, and error classification for colab-drive-bridge."""

from __future__ import annotations

import json
import re
import sys
from enum import IntEnum
from typing import Any


class ExitCode(IntEnum):
    """Shared exit-code contract across colab-drive-bridge and colab-operator."""

    OK = 0
    UNKNOWN = 1
    USAGE = 2
    AUTH = 3
    UNAVAILABLE = 4
    NOT_FOUND = 5
    TRANSIENT = 6
    INTEGRITY = 7
    GUARDRAIL = 8
    BUDGET = 9
    WAIT_TIMEOUT = 10


class BridgeError(RuntimeError):
    """Structured error carrying an exit code, error class, retryability flag, and optional data."""

    def __init__(
        self,
        message: str,
        *,
        error_class: str = "UNKNOWN",
        exit_code: ExitCode = ExitCode.UNKNOWN,
        retryable: bool = False,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_class = error_class
        self.exit_code = exit_code
        self.retryable = retryable
        self.data = data


class GuardrailError(BridgeError):
    """Raised when a safety guardrail blocks a dangerous operation."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            error_class="GUARDRAIL",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
        )


class IntegrityError(BridgeError):
    """Raised when a checksum/integrity check fails."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            error_class="INTEGRITY",
            exit_code=ExitCode.INTEGRITY,
            retryable=False,
        )


class AuthError(BridgeError):
    """Raised on authentication/authorization failures."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            error_class="AUTH",
            exit_code=ExitCode.AUTH,
            retryable=False,
        )


class NotFoundError(BridgeError):
    """Raised when a Colab session is lost/preempted (exit code 5)."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            error_class="NOT_FOUND",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
        )


class TransientError(BridgeError):
    """Raised on retryable network/timeout/rate-limit failures."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            error_class="TRANSIENT",
            exit_code=ExitCode.TRANSIENT,
            retryable=True,
        )


_CLASSIFY_TAIL_LINES = 40

# Ordered by precedence:
# 1. INTEGRITY & GUARDRAIL (explicit text markers only; never raw rc 7/8 because rclone uses 7/8)
# 2. NOT_FOUND (Colab session lost — must precede AUTH because colab-cli prints "(404/401)")
# 3. Specific Drive 403 rate-limit (TRANSIENT) & storageQuotaExceeded (UNAVAILABLE) before generic 403 AUTH
# 4. UNAVAILABLE (400 accelerator rejection, 412 allocation refused, quota)
# 5. TRANSIENT (connection lost, kernel dead/restarting, idle timeout, HTTP 429/5xx, network/proxy/SSL)
# 6. AUTH (HTTP 401/403, invalid_grant, unauthorized_client)
# All numeric HTTP status codes are anchored to HTTP/Error/status/reason context so rclone stats
# like "Transferred: 404 MiB" never false-positive.
_ERROR_PATTERNS: list[tuple[re.Pattern[str], str, ExitCode, bool]] = [
    (
        re.compile(r"INTEGRITY_ERROR|sha256.*mismatch|checksum.*mismatch", re.IGNORECASE),
        "INTEGRITY",
        ExitCode.INTEGRITY,
        False,
    ),
    (
        re.compile(r"\bGUARDRAIL\s*:|\bDUPLICATE_PARENT\b", re.IGNORECASE),
        "GUARDRAIL",
        ExitCode.GUARDRAIL,
        False,
    ),
    (
        re.compile(
            r"appears\s+to\s+be\s+lost|session\s+'[^']+'\s+not\s+found|"
            r"session\s+not\s+found|no\s+such\s+session|session\s+terminated|"
            r"runtime\s+disconnected|"
            r"(?:HTTP|Error|status|code)[\s/:=]*404\b|\b404\s+Not\s+Found\b",
            re.IGNORECASE,
        ),
        "NOT_FOUND",
        ExitCode.NOT_FOUND,
        False,
    ),
    (
        re.compile(
            r"userRateLimitExceeded|rateLimitExceeded|user\s+rate\s+limit\s+exceeded",
            re.IGNORECASE,
        ),
        "TRANSIENT",
        ExitCode.TRANSIENT,
        True,
    ),
    (
        re.compile(
            r"storageQuotaExceeded|Backend\s+rejected\s+accelerator|"
            r"Allocation\s+refused|precondition\s+failed|"
            r"(?:HTTP|Error|status|code)[\s/:=]*400\b.*(?:quota|gpu|unavailable|assignment|capacity|entitlement)|"
            r"no\s+.*quota|insufficient\s+compute|cannot\s+assign",
            re.IGNORECASE,
        ),
        "UNAVAILABLE",
        ExitCode.UNAVAILABLE,
        False,
    ),
    (
        re.compile(
            r"Connection\s+was\s+lost|Kernel\s+dead|Kernel\s+restarting|"
            r"Timeout\s+waiting\s+for\s+output|TimeoutError|"
            r"(?:HTTP|Error|status|code)[\s/:=]*429\b|\b429\s+Too\s+Many|"
            r"(?:HTTP|Error|status|code)[\s/:=]*50[0234]\b|"
            r"\b50[0234]\s+(?:Internal|Bad|Service|Gateway)|"
            r"rate.?limit|too\s+many\s+requests|"
            r"timed?\s*out|\btimeout\b|connection\s+(?:reset|refused|aborted|closed)|"
            r"proxyerror|sslerror|connecttimeout|readtimeout|temporary\s+failure|"
            r"network\s+is\s+unreachable|broken\s+pipe|eof\s+occurred",
            re.IGNORECASE,
        ),
        "TRANSIENT",
        ExitCode.TRANSIENT,
        True,
    ),
    (
        re.compile(
            r"(?:HTTP|Error|status|code)[\s/:=]*40[13]\b|"
            r"\b401\s+Unauthorized|\b403\s+Forbidden|"
            r"invalid_grant|unauthorized_client|token\s+expired|"
            r"unauthenticated|not\s+authenticated|forbidden|auth(?:entication)?\s+fail",
            re.IGNORECASE,
        ),
        "AUTH",
        ExitCode.AUTH,
        False,
    ),
]


def _tail_lines(text: str, max_lines: int = _CLASSIFY_TAIL_LINES) -> str:
    if not text:
        return ""
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    return "\n".join(lines[-max_lines:])


_DRIVE_API_CLASS_MAP: dict[str, tuple[str, ExitCode, bool]] = {
    "AUTH": ("AUTH", ExitCode.AUTH, False),
    "AUTH_EXPIRED": ("AUTH", ExitCode.AUTH, False),
    "QUOTA": ("UNAVAILABLE", ExitCode.UNAVAILABLE, False),
    "RATE": ("TRANSIENT", ExitCode.TRANSIENT, True),
    "NETWORK": ("TRANSIENT", ExitCode.TRANSIENT, True),
    "NOT_FOUND": ("NOT_FOUND", ExitCode.NOT_FOUND, False),
    "INTEGRITY": ("INTEGRITY", ExitCode.INTEGRITY, False),
    "DUPLICATE_PARENT": ("GUARDRAIL", ExitCode.GUARDRAIL, False),
    "GUARDRAIL": ("GUARDRAIL", ExitCode.GUARDRAIL, False),
}


def _extract_drive_api_error_json(text: str) -> tuple[str, ExitCode, bool] | None:
    """Parse structured final JSON line emitted by `/tmp/cdb/drive_api.py` on stderr."""
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not (s.startswith("{") and s.endswith("}")):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("error_class"), str):
            mapped = _DRIVE_API_CLASS_MAP.get(obj["error_class"].upper())
            if mapped is not None:
                return mapped
    return None


def classify_error(
    stderr: str,
    stdout: str = "",
    returncode: int = 1,
) -> tuple[str, ExitCode, bool]:
    """Classify subprocess failure into (error_class, ExitCode, retryable).

    Checks structured `drive_api.py` JSON error lines first, then falls back to scanning
    the last ~40 lines of stderr and stdout so earlier stats lines do not pollute classification.
    """
    combined = f"{_tail_lines(stderr)}\n{_tail_lines(stdout)}"
    structured = _extract_drive_api_error_json(combined)
    if structured is not None:
        return structured

    for pattern, err_class, exit_code, retryable in _ERROR_PATTERNS:
        if pattern.search(combined):
            return (err_class, exit_code, retryable)

    if returncode == 124:
        return ("TRANSIENT", ExitCode.TRANSIENT, True)

    return ("UNKNOWN", ExitCode.UNKNOWN, False)


def emit_ok(cmd: str, data: dict[str, Any], duration_s: float) -> None:
    """Write a single success JSON object to stdout."""
    payload = {
        "ok": True,
        "cmd": cmd,
        "data": data,
        "duration_s": round(duration_s, 3),
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def emit_error(
    cmd: str,
    error_class: str,
    message: str,
    retryable: bool,
    *,
    data: dict[str, Any] | None = None,
) -> None:
    """Write a single error JSON object to stdout."""
    payload: dict[str, Any] = {
        "ok": False,
        "cmd": cmd,
        "error": {
            "class": error_class,
            "message": message,
            "retryable": retryable,
        },
    }
    if data is not None:
        payload["data"] = data
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
