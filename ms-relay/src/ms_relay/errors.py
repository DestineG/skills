"""Shared diagnostics and CLI result protocol."""

import errno
import re
import zlib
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
# A group containing Ctrl-C is a BaseExceptionGroup, outside Exception.
OPERATION_ERRORS = (Exception, KeyboardInterrupt, BaseExceptionGroup)
_RETRYABLE_CLASSES = {
    ErrorClass.UNAVAILABLE,
    ErrorClass.TRANSIENT,
    ErrorClass.WAIT_TIMEOUT,
}
_CLEANUP_KEYS = frozenset({"cleanup_error", "cleanup_errors", "close_errors"})
TEARDOWN_KEYS = _CLEANUP_KEYS | {"unreaped"}


def _cleanup_reports(data):
    """Inspect nested site, worker and rollback reports, including cycles."""
    pending, seen = [data], set()
    while pending:
        report = pending.pop()
        if not isinstance(report, (dict, list, tuple)) or id(report) in seen:
            continue
        seen.add(id(report))
        if isinstance(report, dict):
            yield report
            pending.extend(report.values())
        else:
            pending.extend(report)


def cleanup_flags(exc, *, chained=True):
    """Retain safety flags without copying arbitrary exception data into reports."""
    flags = {}
    errors = _exception_graph(exc) if chained else (exc,)
    for error in errors:
        if getattr(error, "unreaped", False) is True:
            return {"unresolved_cleanup": True, "unreaped": True}
        if (
            not isinstance(error, RelayError)
            and getattr(error, "unresolved_cleanup", False) is True
        ):
            flags["unresolved_cleanup"] = True
        for report in _cleanup_reports(getattr(error, "data", None)):
            if report.get("unreaped"):
                return {"unresolved_cleanup": True, "unreaped": True}
            # Some aggregates retain only error_details(). A normally retryable
            # class with retryable=False carries the same teardown restriction.
            if (
                report.get("unresolved_cleanup")
                or _CLEANUP_KEYS & report.keys()
                or (
                    report.get("retryable") is False
                    and isinstance(report.get("class"), str)
                    and report["class"] in _RETRYABLE_CLASSES
                )
            ):
                flags["unresolved_cleanup"] = True
    return flags


class RelayError(Exception):
    def __init__(self, code, message, *, data=None):
        super().__init__(message)
        self.exit_code = ExitCode(code)
        self.error_class = ErrorClass[self.exit_code.name]
        self.data = data

    @property
    def unresolved_cleanup(self):
        return bool(cleanup_flags(self, chained=False))

    @property
    def retryable(self):
        # A cleanup problem can be attached after the operation has failed.
        return self.error_class in _RETRYABLE_CLASSES and not self.unresolved_cleanup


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
        tokens = (token,) if isinstance(token, str) else token
        forms = set()
        for value in tokens:
            if value:
                forms.update(
                    (value, quote(value), quote(value, safe=""), quote_plus(value))
                )
        self.secrets = sorted(forms, key=len, reverse=True)
        self._known = (
            re.compile("|".join(map(re.escape, self.secrets)), re.IGNORECASE)
            if self.secrets
            else None
        )

    def scrub(self, text):
        if self._known:
            text = self._known.sub("[REDACTED]", text)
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


# The SDK's default "HTTP 404 on GET /..." message echoes a relative URL.
_URL = re.compile(r"""(?i)(?:https?://|\b(?:GET|HEAD|DELETE)\s+/)[^\s<>"']+""")


def http_status(exc, *, structured_only=False):
    code = getattr(exc, "status_code", None) or getattr(
        getattr(exc, "response", None), "status_code", None
    )
    if code:
        return int(code)
    if structured_only:
        return None
    m = re.search(
        r"(?i)(?:HTTP(?: error)?\s+|status(?:_code)?[=: ]+|\[)([45]\d\d)\b",
        _URL.sub("", str(exc)),
    )
    return int(m[1]) if m else None


_DENIAL = re.compile(
    r"(?i)operation[\s_-]*not[\s_-]*allowed"
    r"|(?:access|permission)(?: is| was| has been)?[\s_-]*denied"
    r"|\b(?:denied|permissions?|authenticat(?:e|ion)|authori[sz]ation|quota)\b"
    r"|forbidden|(?:un|(?:not|n['’]t)[\s_-]*)authori[sz]ed|invalid[\s_-]*authentication"
    r"|not[\s_-]*(?:logged|signed)[\s_-]*in|unauthenticated"
    r"|\b(?:must|(?:need|have|required) to)\s+(?:first\s+)?be\s+(?:logged|signed)[\s_-]*in\b"
    r"|\b(?:log|sign)[\s_-]*in(?:[\s_-]*required)?\b"
    r"|\b(?:needs?|requires?)[\s_-]*(?:log|sign)[\s_-]*in\b"
    r"|\b(?:auth(?:entication)?|(?:logged|signed)[\s_-]*in)[\s_-]*required\b"
    r"|\b(?:logged|signed)[\s_-]*in\s+users?\b"
    r"|\b(?:is|was|may be|might be|could be)\s+(?:private|restricted)\b"
    r"|\baccess(?: to (?:this |the )?(?:private )?(?:datasets?|repositor(?:y|ies)|repos?|resources?|models?))?"
    r"(?: is| was| has been)?[\s_-]*restricted\b|\brestricted[\s_-]*access\b"
    r"|\bprivate (?:dataset|repository|repo) (?:access )?is restricted\b"
    r"|(?:invalid|expired) (?:(?:access|api) )?(?:token|credentials?)"
    r"|\b(?:token|credentials?)(?: is| was| are| were)? (?:invalid|rejected|expired)"
    r"|(?:no|insufficient|(?:not|n['’]t)\s+have(?: sufficient)?)[\s_-]*(?:permissions?|access)"
    r"|not (?:allowed|permitted) to access|cannot access"
    r"|\b(?:storage[\s_-]*)?quota(?:[\s_-]*limit)?[\s_-]*exceed(?:ed)?\b"
    r"|\binsufficient[\s_-]*(?:space|storage)\b|空间不足"
    r"|\b(?:401|403|10020301011|10010103009|E300[12]|E3027)\b"
    r"|无权限|没有权限|权限不足|拒绝访问|无权访问|未登录|请先?登录"
)
_MESSAGE_FIELD = re.compile(
    r"errors?|(?:err(?:or)?|status)?(?:message|msg|detail|reason|description)s?"
    r"|(?:http)?status(?:code)?|(?:err(?:or)?)?type"
)
_DENIAL_FLAG = re.compile(
    r"(?:is)?(?:(?:login|signin|loggedin|signedin|auth|authentication)required"
    r"|(?:needs?|requires?)(?:login|signin|auth|authentication)|accessrestricted)"
)


def _denial_message(value):
    return _DENIAL.search(_URL.sub("", str(value)))


def _denial_field(field, value):
    if _DENIAL_FLAG.fullmatch(field):
        return str(value).strip().casefold() in {"true", "yes", "1"}
    if field in {
        "loggedin",
        "isloggedin",
        "signedin",
        "issignedin",
        "authenticated",
        "isauthenticated",
        "hasaccess",
    }:
        return str(value).strip().casefold() in {"false", "no", "0"}
    return _MESSAGE_FIELD.fullmatch(field) and _denial_message(value)


def _response_field(key):
    return str(key).casefold().replace("-", "").replace("_", "")


def _canonical_code(value):
    text = str(value).strip()
    return _CODE_ALIASES.get(_response_field(text), text)


def _response_codes(body):
    """Inspect response fields without treating echoed request URLs as denials."""
    pending, seen = [("error", body)], set()
    while pending:
        field, value = pending.pop()
        if isinstance(value, (dict, list)):
            if id(value) in seen:
                continue
            seen.add(id(value))
            if isinstance(value, dict):
                pending.extend((_response_field(k), v) for k, v in value.items())
            else:
                pending.extend((field, item) for item in value)
            continue
        if field in ("code", "errorcode") or (
            field in ("error", "errors", "type", "errortype")
            and _canonical_code(value) in _BUSINESS_CODES
        ):
            yield value
        elif field in ("status", "statuscode", "httpstatus", "httpstatuscode") and (
            re.fullmatch(r"[45]\d\d", str(value).strip())
        ):
            # Conflicting HTTP failures in an error envelope veto a 404.
            yield value
        elif _denial_field(field, value):
            # Free text only vetoes absence. Never authorize a fallback or
            # classify credentials or quota from a substring in a message.
            yield "OperationNotAllowed"


def structured_codes(exc):
    # SDK exception text includes the request URL, which can contain any code.
    body = getattr(exc, "response_body", None)
    codes = [getattr(exc, "error_code", None), getattr(exc, "code", None)]
    codes.extend(_response_codes(body))
    return {_canonical_code(code) for code in codes if code is not None}


AUTH_CODES = {"10010103009", "InvalidAuthentication"}
_AUTH_REJECT_SIGNALS = AUTH_CODES | {"AuthenticationError", "E3001"}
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
# The SDK decodes business codes before consulting a generic 4xx status.
# Wrappers may preserve only the exception name, SDK code or server code.
_NON_AUTH_SIGNALS = {
    ExitCode.UNAVAILABLE: QUOTA_CODES
    | {
        "InvalidParameter",
        "InputParameterError",
        "E3021",
        "AlreadyExistsError",
        "DuplicateEntity",
        "E3026",
        "10020101001",
        "10010101001",
        "10010202004",
    },
    ExitCode.NOT_FOUND: {"NotExistError", "ResourceNotFound", "E3020"},
    ExitCode.TRANSIENT: {
        "RateLimitError",
        "RateLimitExceed",
        "RateLimitExceeded",
        "E1021",
        "ServerError",
        "ServiceUnavailable",
        "InternalServerError",
        "E1002",
    },
}
_NON_AUTH_CODES = set().union(*_NON_AUTH_SIGNALS.values())
_BUSINESS_CODES = _NON_AUTH_CODES | _AUTH_REJECT_SIGNALS | {"401"}
_CODE_ALIASES = {
    _response_field(code): code for code in _BUSINESS_CODES if code[0].isalpha()
}


def _quota_exception(exc):
    return "QuotaExceeded" in type(exc).__name__


def quota_error(exc, *, chained=False):
    errors = _exception_graph(exc) if chained else (exc,)
    return any(_quota_exception(e) or QUOTA_CODES & structured_codes(e) for e in errors)


def _explicit_auth_rejection(exc):
    codes = structured_codes(exc)
    response_status = getattr(getattr(exc, "response", None), "status_code", None)
    return (
        type(exc).__name__ in ("AuthenticationError", "InvalidAuthentication")
        or str(response_status) == "401"
        or "401" in codes
        or bool(_AUTH_REJECT_SIGNALS & codes)
    )


def auth_rejected(exc):
    status = http_status(exc)
    if status == 401:
        return True
    if status not in (None, 400, 403) or quota_error(exc):
        return False
    if status == 403 and _permission_result(exc, status, chained=True) != ExitCode.AUTH:
        return False
    return _explicit_auth_rejection(exc) or (
        status != 403 and str(exc).strip().casefold() == "token rejected"
    )


def _absence_result(exc):
    # SDK business codes can override HTTP 404. Do not turn an ambiguous
    # response (especially a private repository denial) into proof of deletion.
    codes = structured_codes(exc)
    if _quota_exception(exc) or codes - {"404", "ResourceNotFound", "E3020", "E9001"}:
        return False
    # Use the SDK message without the request URL and arbitrary response metadata.
    message = getattr(exc, "message", exc.args[0] if exc.args else "")
    if isinstance(message, str) and _denial_message(message):
        return False
    if type(exc).__name__ in (
        "AuthenticationError",
        "InvalidAuthentication",
        "PermissionDeniedError",
        "OperationNotAllowed",
    ):
        return False
    if isinstance(exc, (ConnectionError, TimeoutError, PermissionError)):
        return False
    status = http_status(exc, structured_only=True)
    response_status = getattr(getattr(exc, "response", None), "status_code", None)
    if status not in (None, 404) or response_status not in (None, 404):
        return False
    if isinstance(exc, RelayError):
        return exc.exit_code == ExitCode.NOT_FOUND
    return status == 404 or type(exc).__name__ == "NotExistError"


def _permission_result(exc, status, *, chained):
    if status == 404 or (status is not None and status >= 500):
        return None
    if not (
        status == 403
        or type(exc).__name__ == "PermissionDeniedError"
        or (status in (None, 400) and "10020301011" in structured_codes(exc))
    ):
        return None
    # A contradictory SDK failure must never authorize file deletion.
    signals = set()
    errors = _exception_graph(exc) if chained else (exc,)
    for error in errors:
        if _quota_exception(error):
            return ExitCode.UNAVAILABLE
        codes = structured_codes(error)
        kind = type(error).__name__
        # InvalidParameter is also the SDK's default for *any* HTTP 400.
        # Preserve the explicit legacy permission code on that response.
        if status == 400 and error is exc and kind == "InvalidParameter":
            codes.discard("E3021")
        else:
            signals.add(kind)
        signals.update(codes)
    for code, names in _NON_AUTH_SIGNALS.items():
        if names & signals:
            return code
    return ExitCode.AUTH


def forbidden(exc, *, structured_only=False):
    status = http_status(exc, structured_only=structured_only)
    return (
        _permission_result(exc, status, chained=True) == ExitCode.AUTH
        and classify_error(exc).exit_code == ExitCode.AUTH
        and not any(
            http_status(error, structured_only=True) == 401
            or _explicit_auth_rejection(error)
            for error in _exception_graph(exc)
        )
    )


def _exception_graph(exc):
    """Walk explicit causes, implicit contexts and groups, including cycles."""
    pending, seen = [exc], set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend((current.__context__, current.__cause__))
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)


def repo_missing(exc):
    """Require unambiguous absence across SDK wrappers and legacy fallbacks."""
    return exc is not None and all(_absence_result(e) for e in _exception_graph(exc))


def is_interrupted(exc):
    return any(isinstance(e, KeyboardInterrupt) for e in _exception_graph(exc))


_INTEGRITY_ERRORS = {
    "FileIntegrityError",
    "FileSizeMismatchError",
    "CorruptedCacheException",
    "ReadError",
    "BadGzipFile",
    "ZstdError",
}


def _is_integrity_error(exc):
    return (
        getattr(exc, "exit_code", None) == ExitCode.INTEGRITY
        or isinstance(exc, (BrokenPipeError, EOFError, zlib.error))
        or any(cls.__name__ in _INTEGRITY_ERRORS for cls in type(exc).__mro__)
    )


def integrity_failure(exc):
    return any(_is_integrity_error(e) for e in _exception_graph(exc))


def classify_error(exc, *, chained=True):
    error = _classify_error(exc, chained=chained)
    flags = cleanup_flags(exc, chained=chained)
    if not flags:
        return error
    if flags.get("unreaped"):
        if (error.data or {}).get("unreaped"):
            return error
    elif error.unresolved_cleanup:
        return error
    # A secondary diagnostic may later be classified with chained=False.
    # Preserve the wrapper's own data and never add its causes' flags in place.
    return RelayError(error.exit_code, str(error), data=dict(error.data or {}, **flags))


def _classify_error(exc, *, chained):
    # A response close or SDK wrapper can mask the first, decisive failure.
    # Secondary diagnostics must not inherit that failure via __context__.
    data = exc.data if isinstance(exc, RelayError) else None
    if chained and integrity_failure(exc):
        if isinstance(exc, RelayError) and exc.exit_code == ExitCode.INTEGRITY:
            return exc
        return RelayError(7, "Download integrity check failed", data=data)
    if chained and is_interrupted(exc):
        if isinstance(exc, RelayError) and exc.exit_code == ExitCode.UNKNOWN:
            return exc
        return RelayError(1, "KeyboardInterrupt", data=data)
    if isinstance(exc, RelayError):
        return exc
    s = http_status(exc)
    kind = type(exc).__name__
    return RelayError(
        _error_code(exc, s, chained=chained), f"{kind} (HTTP {s})" if s else kind
    )


def _error_code(exc, s, *, chained):
    kind = type(exc).__name__
    if _is_integrity_error(exc):
        return 7
    permission = _permission_result(exc, s, chained=chained)
    if permission is not None:
        return permission
    if quota_error(exc):
        return 4
    if auth_rejected(exc):
        return 3
    if s == 404 or kind == "NotExistError":
        return 5
    if (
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
        return 6
    if s in (400, 409, 412, 413):
        return 4
    if isinstance(exc, PermissionError) or getattr(exc, "errno", None) == errno.ENOSPC:
        return 8
    return 1


def make_success_payload(cmd, data, duration_s):
    return {"ok": True, "cmd": cmd, "data": data, "duration_s": round(duration_s, 3)}


def error_details(error):
    return {
        "class": error.error_class.value,
        "message": str(error),
        "retryable": error.retryable,
    }


def record_cleanup(error, details):
    """Keep the original diagnostic key and retain each additional failure."""
    if error.data is None:
        error.data = {}
    if "cleanup_error" in error.data:
        first = error.data["cleanup_error"]
        error.data.setdefault("cleanup_errors", [first]).append(details)
    else:
        error.data["cleanup_error"] = details


def check_teardown(error, failures):
    """After recording diagnostics, prioritize corruption and then Ctrl-C."""
    for exc in failures:
        flags = cleanup_flags(exc)
        if flags.get("unreaped"):
            error.data = dict(error.data or {}, **flags)
            break
    if error.exit_code == ExitCode.INTEGRITY:
        return
    for exc in failures:
        if integrity_failure(exc):
            raise RelayError(
                7, "Download integrity check failed", data=error.data
            ) from exc
    for exc in failures:
        if is_interrupted(exc):
            raise RelayError(1, "KeyboardInterrupt", data=error.data) from exc


def cleanup_failure(primary, failure, *others):
    """Keep teardown details alongside the original failure."""
    original = primary if primary is not None else failure
    error = classify_error(original)
    failures = (failure, *others)
    for exc in failures:
        record_cleanup(error, error_details(classify_error(exc, chained=False)))
    check_teardown(error, failures)
    if error is original:
        raise error
    raise error from original


def make_error_payload(cmd, error):
    return dict(
        ok=False,
        cmd=cmd,
        **({"data": error.data} if error.data is not None else {}),
        error=error_details(error),
    )
