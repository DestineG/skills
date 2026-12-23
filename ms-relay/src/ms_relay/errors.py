"""Shared diagnostics and CLI result protocol."""

import errno
import re
from enum import IntEnum, StrEnum
from urllib.parse import quote, quote_plus


class ExitCode(IntEnum):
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


ErrorClass = StrEnum("ErrorClass", {code.name: code.name for code in ExitCode})


class RelayError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.exit_code = ExitCode(code)
        self.error_class = ErrorClass[self.exit_code.name]
        self.retryable = code in (4, 6, 10)


def require(test, message, code=8):
    if not test:
        raise RelayError(code, message)


class SecretRedactor:
    pattern = re.compile(
        r"(?i)(?<![\w-])ms[_-](?!relay(?:\b|_))[a-z0-9._~-]{6,}|(?:https?|socks\w*)://[^/\s@]+@|(?:bearer\s+|(?:access[_-]?token|api[_-]?token|password|secret|token)[\"']?\s*[:=]\s*[\"']?)[^\"'\s,}]+"
    )

    def __init__(self, token=""):
        self.secrets = sorted(
            {token, quote(token, safe=""), quote_plus(token)} - {""},
            key=len,
            reverse=True,
        )

    def scrub(self, text):
        for item in self.secrets:
            text = re.sub(re.escape(item), "[REDACTED]", text, flags=re.I)
        return self.pattern.sub("[REDACTED]", text)

    def check(self, obj):
        if isinstance(obj, str):
            require(self.scrub(obj) == obj, "Sensitive value blocked")
        elif isinstance(obj, dict):
            for k, v in obj.items():
                self.check(k)
                self.check(v)
        elif isinstance(obj, list):
            for v in obj:
                self.check(v)


def http_status(exc):
    code = getattr(exc, "status_code", None) or getattr(
        getattr(exc, "response", None), "status_code", None
    )
    if code:
        return int(code)
    m = re.search(
        r"(?i)(?:HTTP(?: error)?\s+|status(?:_code)?[=: ]+|\[)([45]\d\d)\b", str(exc)
    )
    return int(m[1]) if m else None


def forbidden(exc):
    return http_status(exc) == 403 or bool(
        re.search(
            r"\b10020301011\b",
            f"{exc} {getattr(exc, 'response_body', '')} {getattr(exc, 'error_code', '')}",
        )
    )


def classify_error(exc):
    if isinstance(exc, RelayError):
        return exc
    s = http_status(exc)
    kind = type(exc).__name__
    if (
        forbidden(exc)
        or s == 401
        or kind in ("PermissionDeniedError", "AuthenticationError")
    ):
        code = 3
    elif s == 404 or kind == "NotExistError":
        code = 5
    elif (
        s == 429
        or (s and s >= 500)
        or isinstance(exc, (ConnectionError, TimeoutError))
        or re.search(
            "Timeout|Connection|SSLError|ProxyError|RateLimit|ServerError|gaierror",
            kind,
        )
    ):
        code = 6
    elif s in (400, 409, 412, 413) or "Quota" in kind:
        code = 4
    elif kind in (
        "FileIntegrityError",
        "FileSizeMismatchError",
        "CorruptedCacheException",
        "ReadError",
        "EOFError",
        "BadGzipFile",
        "ZstdError",
    ):
        code = 7
    elif (
        isinstance(exc, PermissionError) or getattr(exc, "errno", None) == errno.ENOSPC
    ):
        code = 8
    else:
        code = 1
    return RelayError(code, f"{kind} (HTTP {s})" if s else kind)


def make_success_payload(cmd, data, duration_s):
    return dict(ok=True, cmd=cmd, data=data, duration_s=round(duration_s, 3))


def make_error_payload(cmd, error):
    return dict(
        ok=False,
        cmd=cmd,
        error={
            "class": error.error_class.value,
            "message": str(error),
            "retryable": error.retryable,
        },
    )
