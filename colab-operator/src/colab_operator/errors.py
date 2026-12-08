"""Error classification, unified exit codes, and JSON result helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Any


class ExitCode(IntEnum):
    """Unified exit codes shared across colab-operator, colab-drive-bridge, and colab-ml-runner."""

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


class ErrorClass(str, Enum):
    """Structured error categories matching ExitCode."""

    UNKNOWN = "UNKNOWN"
    USAGE = "USAGE"
    AUTH = "AUTH"
    UNAVAILABLE = "UNAVAILABLE"
    NOT_FOUND = "NOT_FOUND"
    TRANSIENT = "TRANSIENT"
    INTEGRITY = "INTEGRITY"
    GUARDRAIL = "GUARDRAIL"
    BUDGET = "BUDGET"
    WAIT_TIMEOUT = "WAIT_TIMEOUT"


ERROR_CLASS_TO_EXIT_CODE: dict[ErrorClass, ExitCode] = {
    ErrorClass.UNKNOWN: ExitCode.UNKNOWN,
    ErrorClass.USAGE: ExitCode.USAGE,
    ErrorClass.AUTH: ExitCode.AUTH,
    ErrorClass.UNAVAILABLE: ExitCode.UNAVAILABLE,
    ErrorClass.NOT_FOUND: ExitCode.NOT_FOUND,
    ErrorClass.TRANSIENT: ExitCode.TRANSIENT,
    ErrorClass.INTEGRITY: ExitCode.INTEGRITY,
    ErrorClass.GUARDRAIL: ExitCode.GUARDRAIL,
    ErrorClass.BUDGET: ExitCode.BUDGET,
    ErrorClass.WAIT_TIMEOUT: ExitCode.WAIT_TIMEOUT,
}


@dataclass(frozen=True)
class ClassifiedError:
    """Result of classifying colab CLI error output."""

    error_class: ErrorClass
    exit_code: ExitCode
    retryable: bool
    matched_rule: str
    message: str


@dataclass(frozen=True)
class _ErrorRule:
    name: str
    error_class: ErrorClass
    retryable: bool
    pattern: re.Pattern[str]


# Helper regex fragment for structured HTTP status code matching.
# Avoids matching bare numbers (e.g. "step 400", "loss 404", "epoch 500") in business logs.
_HTTP_STATUS_PREFIX = (
    r"(?:"
    r"http(?:/\d(?:\.\d)?)?\s+(?:error\s+|status\s+)?|"
    r"status(?:[_\s-]*code)?\s*[:=]\s*|"
    r"error\s+code\s*[:=]\s*|"
    r"returned\s+(?:http\s+)?|"
    r"response\s+(?:code\s*[:=]?\s*)?"
    r")"
)

# Table-driven classifier: order matters!
# NOT_FOUND MUST precede AUTH because colab-cli prints:
#   "[colab] Session 'X' appears to be lost (404/401). Cleaning up."
# which contains "401" but is a session-loss/preemption event (exit 5), NOT an auth error.
_ERROR_RULES: tuple[_ErrorRule, ...] = (
    _ErrorRule(
        name="transient_ssl_transport",
        error_class=ErrorClass.TRANSIENT,
        retryable=True,
        pattern=re.compile(
            r"(?i)("
            r"ssleoferror|"
            r"eof\s+occurred\s+in\s+violation\s+of\s+protocol|"
            r"violation\s+of\s+protocol\s*\(_ssl\.c|"
            r"unexpected\s+eof\s+while\s+reading|"
            r"connectionabortederror|connection\s+aborted|connectionreseterror|brokenpipeerror|"
            r"\[?winerror\s*(?:10051|10052|10053|10054|10058|10060|10061|10065|11001|11002|11004)\]?|"
            r"errno\s*(?:10053|10054|10060|10061|104|110|111|32)\b|"
            r"wsae(?:connreset|connaborted|timedout|connrefused|netunreach|hostunreach)|"
            r"websocketconnectionclosedexception|connection\s+is\s+already\s+closed|"
            r"你的主机中的软件中止了一个已建立的连接|"
            r"远程主机强迫关闭了一个现有的连接|"
            r"中止了一个已建立的连接|强迫关闭了一个现有的连接|"
            r"连接被中止|连接已中止|连接被重置|连接已重置|连接尝试失败|连接超时|"
            r"由于连接方在一段时间后没有正确答复|由于目标计算机积极拒绝|"
            r"向一个无法连接的网络尝试了一个套接字操作|"
            r"无法连接到代理|代理服务器[^\n]{0,20}(?:拒绝|失败|超时)|"
            r"(?:winerror|httpsconnectionpool|urllib3|requests\.exceptions|socket\.error)[^\n]*\ufffd|"
            r"\ufffd[^\n]*(?:winerror|httpsconnectionpool|urllib3|requests\.exceptions|socket\.error)"
            r")"
        ),
    ),
    _ErrorRule(
        name="not_found_session",
        error_class=ErrorClass.NOT_FOUND,
        retryable=False,
        pattern=re.compile(
            r"(?i)("
            r"appears\s+to\s+be\s+lost|"
            r"session\s+['\"][^'\"]+['\"]\s+not\s+found\.?|"
            r"session\s+not\s+found|"
            + _HTTP_STATUS_PREFIX
            + r"404\b|"
            r"\b404\s+(?:not\s+found|client\s+error)\b|"
            r"\(404/401\)|"
            r"no\s+active\s+session|"
            r"assignment\s+not\s+found|"
            r"kernel\s+['\"]?[\w.-]*['\"]?\s*not\s+found|"
            r"runtime\s+was\s+disconnected"
            r")"
        ),
    ),
    _ErrorRule(
        name="auth_oauth_or_http",
        error_class=ErrorClass.AUTH,
        retryable=False,
        pattern=re.compile(
            r"(?i)("
            + _HTTP_STATUS_PREFIX
            + r"(?:401|403)\b|"
            r"\b401\s+(?:unauthorized|client\s+error)\b|"
            r"\b403\s+(?:forbidden|client\s+error)\b|"
            r"invalid_grant|unauthorized_client|access_denied|"
            r"unauthenticated|permission\s+denied|insufficient\s+authentication\s+scopes|"
            r"reauthentication\s+is\s+needed|refresherror|"
            r"credentials\s+(?:have\s+)?expired|token\s+has\s+been\s+expired\s+or\s+revoked"
            r")"
        ),
    ),
    _ErrorRule(
        name="transient_network_or_5xx",
        error_class=ErrorClass.TRANSIENT,
        retryable=True,
        pattern=re.compile(
            r"(?i)("
            + _HTTP_STATUS_PREFIX
            + r"(?:429|500|502|503|504)\b|"
            r"\b429\s+(?:too\s+many\s+requests|client\s+error)\b|"
            r"\b500\s+(?:internal\s+server\s+error|server\s+error)\b|"
            r"\b502\s+(?:bad\s+gateway|server\s+error)\b|"
            r"\b503\s+(?:service\s+unavailable|server\s+error)\b|"
            r"\b504\s+(?:gateway\s+timeout|server\s+error)\b|"
            r"too\s+many\s+requests|"
            r"connection\s+was\s+lost|"
            r"kernel\s+dead/restarting|"
            r"timeout\s+waiting\s+for\s+output|"
            r"no\s+message\s+from\s+the\s+kernel|"
            r"connecttimeout|readtimeout|proxyerror|sslerror|"
            r"connectionerror|remotedisconnected|"
            r"max\s+retries\s+exceeded|timed\s*out|timeout\s+expired|"
            r"temporarily\s+unavailable|service\s+unavailable|"
            r"bad\s+gateway|gateway\s+timeout|name\s+or\s+service\s+not\s+known"
            r")"
        ),
    ),
    _ErrorRule(
        name="unavailable_quota_or_400_412",
        error_class=ErrorClass.UNAVAILABLE,
        retryable=True,
        pattern=re.compile(
            r"(?i)("
            + _HTTP_STATUS_PREFIX
            + r"(?:400|412)\b|"
            r"\b400\s+(?:bad\s+request|client\s+error)\b|"
            r"\b412\s+(?:precondition\s+failed|client\s+error)\b|"
            r"backend\s+rejected\s+accelerator|"
            r"allocation\s+refused|precondition\s+failed|"
            r"quota|entitlement|usage\s+limit|capacity\s+limit|"
            r"cannot\s+connect\s+to\s+gpu|"
            r"no\s+[\w\s-]*backend\s+available|"
            r"accelerator\s+[\w\s-]*unavailable|"
            r"too\s+many\s+active\s+sessions|too\s+many\s+sessions|"
            r"unable\s+to\s+assign|"
            r"not\s+available\s+at\s+this\s+time|insufficient\s+compute\s+units"
            r")"
        ),
    ),
)


class OperatorError(Exception):
    """Structured error raised by colab-operator operations."""

    def __init__(
        self,
        error_class: ErrorClass,
        message: str,
        *,
        retryable: bool = False,
        exit_code: ExitCode | None = None,
        raw_output: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_class = error_class
        self.message = message
        self.retryable = retryable
        self.exit_code = exit_code if exit_code is not None else ERROR_CLASS_TO_EXIT_CODE[error_class]
        self.raw_output = raw_output
        self.details = details or {}


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def decode_subprocess_output(data: bytes | str | None) -> str:
    """Decode subprocess bytes cleanly, falling back from UTF-8 to GB18030 (Windows CP936) before replacement."""
    if data is None:
        return ""
    if isinstance(data, str):
        return _maybe_repair_gbk_mojibake(data)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("gb18030")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def _maybe_repair_gbk_mojibake(text: str) -> str:
    """Repair GBK bytes that were previously decoded as latin-1 into readable Chinese text."""
    if not text:
        return text
    if any(0x80 <= ord(ch) <= 0xFF for ch in text) and all(ord(ch) <= 0xFF for ch in text):
        try:
            repaired = text.encode("latin-1").decode("gb18030")
            if _CJK_RE.search(repaired):
                return repaired
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return text


def _tail_lines(text: str, max_lines: int) -> str:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""
    return "\n".join(lines[-max_lines:])


def _extract_summary_line(stderr: str, stdout: str) -> str:
    """Extract a concise non-empty line for human-readable error reporting."""
    for blob in (stderr, stdout):
        if not blob:
            continue
        lines = [line.strip() for line in blob.splitlines() if line.strip()]
        if lines:
            return lines[-1][:400]
    return "colab command failed with no output"


def classify_error(
    stderr: str | bytes,
    stdout: str | bytes = "",
    returncode: int | None = None,
) -> ClassifiedError:
    """Classify colab CLI stderr/stdout into a structured error category and exit code.

    Prioritizes stderr (tail first, then full stderr) over stdout tail so business logs on
    stdout cannot shadow real errors or trigger false positives on bare numbers.
    """
    norm_stderr = decode_subprocess_output(stderr).strip()
    norm_stdout = decode_subprocess_output(stdout).strip()
    summary = _extract_summary_line(norm_stderr, norm_stdout)

    candidates: list[str] = []
    if norm_stderr:
        stderr_tail = _tail_lines(norm_stderr, 30)
        if stderr_tail:
            candidates.append(stderr_tail)
        if stderr_tail != norm_stderr:
            candidates.append(norm_stderr)
    if norm_stdout:
        stdout_tail = _tail_lines(norm_stdout, 20)
        if stdout_tail:
            candidates.append(stdout_tail)

    for text in candidates:
        for rule in _ERROR_RULES:
            if rule.pattern.search(text):
                return ClassifiedError(
                    error_class=rule.error_class,
                    exit_code=ERROR_CLASS_TO_EXIT_CODE[rule.error_class],
                    retryable=rule.retryable,
                    matched_rule=rule.name,
                    message=summary,
                )

    rc_note = f" (exit {returncode})" if returncode is not None else ""
    return ClassifiedError(
        error_class=ErrorClass.UNKNOWN,
        exit_code=ExitCode.UNKNOWN,
        retryable=False,
        matched_rule="fallback_unknown",
        message=f"{summary}{rc_note}",
    )


def make_success_payload(cmd: str, data: Any, duration_s: float) -> dict[str, Any]:
    """Build standard success JSON payload per architecture spec §2."""
    return {
        "ok": True,
        "cmd": cmd,
        "data": data,
        "duration_s": round(max(0.0, duration_s), 3),
    }


def make_error_payload(
    cmd: str,
    error_class: ErrorClass | str,
    message: str,
    retryable: bool = False,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build standard error JSON payload per architecture spec §2."""
    cls_str = error_class.value if isinstance(error_class, ErrorClass) else str(error_class)
    payload: dict[str, Any] = {
        "ok": False,
        "cmd": cmd,
        "error": {
            "class": cls_str,
            "message": message,
            "retryable": bool(retryable),
        },
    }
    if data:
        payload["data"] = data
    return payload
