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
    def __init__(self, code, message, *, data=None):
        super().__init__(message)
        self.exit_code = ExitCode(code)
        self.error_class = ErrorClass[self.exit_code.name]
        self.retryable = code in (4, 6, 10)
        self.data = data


def require(test, message, code=8):
    if not test:
        raise RelayError(code, message)


class SecretRedactor:
    pattern = re.compile(
        r"(?i)ms-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
        r"|[a-z][a-z0-9+.-]*://[^/\s@]+@"
        r"|\bbearer\s+[^\s\"',}]+"
        r"|(?:gh[pousr]_|github_pat_|sk-)[a-z0-9_-]{16,}"
        r"|\b(?:access[_-]?token|api[_-]?token|password|secret|token)[\"']?\s*[:=]\s*[\"']?[^\"'\s,}]+"
    )

    def __init__(self, token=""):
        self.secrets = sorted(
            {token, quote(token), quote(token, safe=""), quote_plus(token)} - {""},
            key=len,
            reverse=True,
        )

    def scrub(self, text):
        for item in self.secrets:
            text = re.sub(re.escape(item), "[REDACTED]", text, flags=re.IGNORECASE)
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


def http_status(exc, *, structured_only=False):
    code = getattr(exc, "status_code", None) or getattr(
        getattr(exc, "response", None), "status_code", None
    )
    if code:
        return int(code)
    if structured_only:
        return None
    m = re.search(
        r"(?i)(?:HTTP(?: error)?\s+|status(?:_code)?[=: ]+|\[)([45]\d\d)\b", str(exc)
    )
    return int(m[1]) if m else None


def structured_codes(exc):
    # SDK exception text includes the request URL, which can contain any code.
    body = getattr(exc, "response_body", None)
    codes = [getattr(exc, "error_code", None), getattr(exc, "code", None)]
    if isinstance(body, dict):
        codes.extend(body.get(k) for k in ("code", "Code", "error_code"))
    return {str(code) for code in codes if code is not None}


AUTH_CODES = {"10010103009", "InvalidAuthentication"}
QUOTA_CODES = {
    "E3027",
    "QuotaLimitExceed",
    "QuotaLimitExceeded",
    "QuotaExceeded",
    "StorageQuotaExceeded",
    "InsufficientSpace",
    "InsufficientStorage",
    "空间不足",
}


def quota_error(exc):
    return "QuotaExceeded" in type(exc).__name__ or bool(
        QUOTA_CODES & structured_codes(exc)
    )


def auth_rejected(exc):
    status = http_status(exc)
    return status == 401 or (
        status in (None, 400)
        and not quota_error(exc)
        and (
            type(exc).__name__ in ("AuthenticationError", "InvalidAuthentication")
            or bool(AUTH_CODES & structured_codes(exc))
            or str(exc).strip().casefold() == "token rejected"
        )
    )


def forbidden(exc):
    status = http_status(exc)
    if status == 404 or (status is not None and status >= 500):
        return False
    return not quota_error(exc) and (
        status == 403
        or type(exc).__name__ == "PermissionDeniedError"
        or (status in (None, 400) and "10020301011" in structured_codes(exc))
    )


def classify_error(exc):
    if isinstance(exc, RelayError):
        return exc
    s = http_status(exc)
    kind = type(exc).__name__
    if isinstance(exc, BrokenPipeError):
        code = 7
    elif quota_error(exc):
        code = 4
    elif forbidden(exc) or auth_rejected(exc):
        code = 3
    elif s == 404 or kind == "NotExistError":
        code = 5
    elif (
        s == 429
        or kind
        in (
            "StorageError",
            "FileDownloadError",
            "ChunkedEncodingError",
            "ContentDecodingError",
        )
        or (s and s >= 500)
        or isinstance(exc, (ConnectionError, TimeoutError))
        or re.search(
            "Timeout|Connection|SSLError|ProxyError|RateLimit|ServerError|gaierror",
            kind,
        )
    ):
        code = 6
    elif s in (400, 409, 412, 413):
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
    return {"ok": True, "cmd": cmd, "data": data, "duration_s": round(duration_s, 3)}


def make_error_payload(cmd, error):
    return dict(
        ok=False,
        cmd=cmd,
        **({"data": error.data} if error.data is not None else {}),
        error={
            "class": error.error_class.value,
            "message": str(error),
            "retryable": error.retryable,
        },
    )
