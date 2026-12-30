#!/usr/bin/env python3
"""rulesctl.py - Pure Python 3.11+ stdlib CLI for rules-manager.

Manages curated global and project agent rule presets using SHA-256 verified
managed blocks without modifying external hand-written content.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as _dt
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, NoReturn

SKILL_ROOT = Path(__file__).resolve().parent.parent
PRESETS_DIR = SKILL_ROOT / "presets"
PRESETS_INDEX = PRESETS_DIR / "presets.toml"

VALID_HOSTS = ("agy", "claude", "codex")
VALID_SCOPES = ("global", "project")
PROJECT_FILE_CHOICES = ("AGENTS.md", "CLAUDE.md", "both")
SUBCOMMANDS = ("list", "show", "apply", "status", "remove", "restore")
VALUE_FLAGS = ("--user-home", "--host", "--project", "--project-file", "--scope", "--backup")
KNOWN_FLAGS = frozenset(VALUE_FLAGS) | frozenset(("--json", "--dry-run", "-h", "--help"))

PRESET_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
BEGIN_MARKER_RE = re.compile(
    r"^<!-- rules-manager:begin id=([a-z0-9]+(?:-[a-z0-9]+)*) sha=([0-9a-f]{64}) -->$"
)
END_MARKER_RE = re.compile(r"^<!-- rules-manager:end -->$")
MARKER_LINE_RE = re.compile(r"<!--\s*rules-manager\b|rules-manager:", re.IGNORECASE)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_TAMPERED = 4
EXIT_SECURITY = 5

DEFAULT_LOCK_TIMEOUT_SEC = 30.0
ERROR_PRIORITY = {
    EXIT_TAMPERED: 5,
    EXIT_SECURITY: 4,
    EXIT_CONFLICT: 3,
    EXIT_USAGE: 2,
    EXIT_ERROR: 1,
}

# Common English nouns that legitimately follow the auth-header word in prose.
PROSE_AUTH_NOUNS = frozenset(
    {
        "token",
        "tokens",
        "auth",
        "authentication",
        "authorization",
        "header",
        "headers",
        "scheme",
        "credential",
        "credentials",
        "secret",
        "secrets",
        "value",
        "values",
        "string",
        "prefix",
        "format",
        "mode",
        "type",
        "grant",
        "flow",
        "access",
        "variable",
        "variables",
        "support",
    }
)


def _build_secret_patterns() -> tuple[
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
]:
    """Assemble secret-lint regexes dynamically so source files hold zero literal token prefixes."""
    p_gh = "|".join(
        "".join(parts)
        for parts in (("gh", "p"), ("gh", "o"), ("gh", "u"), ("gh", "s"), ("gh", "r"))
    )
    p_ghpat = "".join(("github", "_pat_"))
    p_sk = "".join(("s", "k-"))
    p_aiza = "".join(("AI", "za"))
    p_bearer = "".join(("Be", "arer"))
    p_jwt_hdr = "".join(("e", "yJ"))
    p_pem_beg = "".join(("-----BE", "GIN "))
    p_pem_end = "".join(("PRI", "VATE KEY-----"))

    prefix_re = re.compile(
        rf"(?:"
        rf"\b(?:{p_gh})_[A-Za-z0-9_]{{6,}}"
        rf"|\b{p_ghpat}[A-Za-z0-9_]{{10,}}"
        rf"|(?<![A-Za-z0-9]){p_sk}[A-Za-z0-9_-]{{8,}}"
        rf"|\b{p_aiza}[0-9A-Za-z_-]{{8,}}"
        rf"|\b{p_jwt_hdr}[A-Za-z0-9_-]{{8,}}\.{p_jwt_hdr}[A-Za-z0-9_-]{{8,}}\.[A-Za-z0-9_-]{{6,}}"
        rf"|{p_pem_beg}[A-Z0-9 ]*{p_pem_end}"
        rf")"
    )
    # R7-W03: Capture auth-header credential candidates (including alphabetic credentials),
    # filtering prose nouns & placeholders in helper logic.
    auth_scheme_re = re.compile(rf"(?i)\b{p_bearer}\s+([A-Za-z0-9._~+/=-]{{6,}})")

    key_stem = (
        r"(?:"
        r"(?:[A-Za-z0-9_.-]*(?:secret|token|password|passwd|cookie|credential)[A-Za-z0-9_.-]*)"
        r"|(?:(?:[A-Za-z0-9_.-]*[_.-])?(?:pass|pwd|key|auth)(?:[_.-][A-Za-z0-9_.-]*)?)"
        r"|(?:(?:api|access|private|client)[_-]?key[A-Za-z0-9_.-]*)"
        r")"
    )
    eq_re = re.compile(
        rf"(?i)(?:^|[\s,{{;(\[`\"'])(?:export\s+)?({key_stem})\s*(?<![=!<>])=(?!=)\s*"
        r"(?:\"([^\r\n\"]{4,})\"|'([^\r\n']{4,})'|(\$\{[^}\r\n]+\})|([^\s\"'`#,;}\])]{4,}))"
    )
    json_kv_re = re.compile(
        rf"(?i)[\"']({key_stem})[\"']\s*:\s*[\"']([^\"'\r\n]{{4,}})[\"']"
    )
    yaml_kv_re = re.compile(
        rf"(?i)^\s*(?:-\s+)?({key_stem})\s*:\s*"
        r"(?:\"([^\r\n\"]{4,})\"|'([^\r\n']{4,})'|(\$\{[^}\r\n]+\})|([^\s\"'`#,;}\])]{4,}))\s*(?:#.*)?$"
    )
    # R7-W03: URL query parameters carrying sensitive parameter names.
    url_query_re = re.compile(
        rf"(?i)([?&])({key_stem})=(\$\{{[^}}\r\n]+\}}|<[^>\r\n]+>|[^\s&#\"'>)\]]{{3,}})"
    )
    benign_key_re = re.compile(
        r"(?i)(?:_budget|_limit|_count|_estimate|_tokens|tokens|_name|_var|_env|_env_var|_path|_file|_dir|_id|_type|_mode|_enabled|_required)$"
    )
    return prefix_re, auth_scheme_re, eq_re, json_kv_re, yaml_kv_re, url_query_re, benign_key_re


(
    SECRET_PREFIX_RE,
    AUTH_SCHEME_RE,
    SENSITIVE_EQ_RE,
    SENSITIVE_JSON_RE,
    SENSITIVE_YAML_RE,
    SENSITIVE_URL_QUERY_RE,
    BENIGN_KEY_SUFFIX_RE,
) = _build_secret_patterns()
HIGH_ENTROPY_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_-]{32,}")
HIGH_ENTROPY_SEG_RE = re.compile(r"[A-Za-z0-9+=_-]{32,}")
SAFE_PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:\$\{[^}]+\}|\$[A-Z_][A-Z0-9_]*|<[^>]+>|true|false|null|none|empty|redacted|changeme|placeholder|example|your[_-].*)$"
)


class RulesCtlError(Exception):
    def __init__(
        self,
        message: str,
        exit_code: int = EXIT_ERROR,
        *,
        extra_errors: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.extra_errors = list(extra_errors or [])


class _ArgParseError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _HelpRequested(Exception):
    def __init__(self, command: str, help_text: str) -> None:
        super().__init__("help requested")
        self.command = command
        self.help_text = help_text


def _sanitize_argparse_message(message: str) -> str:
    """Never echo raw untrusted CLI argument values into JSON errors (R5-W05)."""
    lower = message.lower()
    if "invalid choice:" in lower:
        prefix = message.split("invalid choice:", 1)[0].strip()
        return f"{prefix} invalid choice (see --help)".strip()
    if "unrecognized arguments:" in lower:
        return "Unrecognized CLI arguments (see --help)"
    if "expected one argument" in lower:
        prefix = message.split("expected one argument", 1)[0].strip()
        return f"{prefix} expected one argument".strip()
    if "required:" in lower:
        return "Missing required CLI arguments (see --help)"
    return "Invalid CLI arguments (see --help)"


class _StructuredArgumentParser(argparse.ArgumentParser):
    """R7-W08: Supports --json with --help/-h/-hh cleanly while keeping exit 2 on invalid args."""

    def __init__(
        self,
        *args: Any,
        json_mode: bool = False,
        cmd_name: str = "help",
        **kwargs: Any,
    ) -> None:
        self._json_mode = json_mode
        self._cmd_name = cmd_name
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        raise _ArgParseError(_sanitize_argparse_message(message))

    def print_help(self, file: Any = None) -> None:
        if self._json_mode:
            raise _HelpRequested(self._cmd_name, self.format_help())
        super().print_help(file=file)


@dataclass(frozen=True)
class Preset:
    preset_id: str
    scope: str
    title: str
    file: str
    summary: str
    characteristics: tuple[str, ...]
    token_estimate: int
    canary: str
    body: str
    sha256: str


@dataclass(frozen=True)
class BlockInspection:
    state: str  # "absent" | "installed" | "tampered"
    preset_id: str | None = None
    recorded_sha: str | None = None
    actual_sha: str | None = None
    block_start: int | None = None
    block_end: int | None = None
    has_external_content: bool = False
    reason: str | None = None


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def compute_block_sha256(preset_id: str, body: str) -> str:
    """Bind both header preset id and block body into the integrity SHA-256."""
    return _sha256_text(f"id={preset_id}\n{body}")


def compute_target_baseline_sha256(record: dict[str, Any]) -> str:
    """R7-W02: Compute deterministic integrity SHA-256 over an active ledger target baseline record."""
    body = {k: v for k, v in record.items() if k != "entry_sha256"}
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return _sha256_text(payload)


def compute_backup_snapshot_sha256(
    target_path: str,
    backup_sha256: str,
    size: int,
    baseline_snapshot: dict[str, Any] | None,
) -> str:
    """Bind backup metadata and baseline_snapshot to detect ledger tampering on restore."""
    payload = json.dumps(
        {
            "target_path": target_path,
            "sha256": backup_sha256,
            "size": size,
            "baseline_snapshot": baseline_snapshot,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return _sha256_text(payload)


def _canonical_key(path: Path) -> str:
    resolved = str(path.resolve())
    if os.name == "nt":
        return os.path.normcase(resolved).replace("\\", "/")
    return resolved


def _format_path(path: Path) -> str:
    raw = str(path)
    return raw.replace("\\", "/") if os.name == "nt" else raw


def _safe_print(text: str = "", *, file: Any = None) -> None:
    stream = sys.stdout if file is None else file
    try:
        print(text, file=stream)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "utf-8"
        safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, file=stream)


def _shannon_entropy(token: str) -> float:
    if not token:
        return 0.0
    length = len(token)
    counts: dict[str, int] = {}
    for ch in token:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _has_mixed_char_classes(token: str) -> bool:
    classes = (
        any("a" <= c <= "z" for c in token)
        + any("A" <= c <= "Z" for c in token)
        + any("0" <= c <= "9" for c in token)
    )
    return classes >= 2


_ORDINARY_PATH_SEG_RE = re.compile(
    r"^(?:"
    r"[A-Z]?[a-z]+(?:[-_.][a-z0-9]+)*\d{0,4}"
    r"|[A-Z]{2,20}"
    r"|\d{8}T\d{6,14}Z-[0-9a-f]{8}-[A-Za-z0-9._-]+"
    r")$"
)


def _is_ordinary_path(token: str) -> bool:
    """Distinguish normal slash-delimited filesystem/URL paths from Base64/slash secrets (R7-W03)."""
    if "/" not in token or token.endswith("=") or "+" in token:
        return False
    parts = [p for p in token.strip("/").split("/") if p]
    if len(parts) < 2:
        return False
    ordinary = sum(bool(_ORDINARY_PATH_SEG_RE.fullmatch(p)) for p in parts)
    has_all_three = (
        any("a" <= c <= "z" for c in token)
        and any("A" <= c <= "Z" for c in token)
        and any("0" <= c <= "9" for c in token)
    )
    if has_all_three and ordinary < 3:
        return False
    return ordinary >= 2 and ordinary >= len(parts) - 2


def _is_auth_scheme_credential(token: str, line: str) -> bool:
    """Classify whether the value after auth-header keyword is a real credential vs English prose."""
    if not token or SAFE_PLACEHOLDER_RE.match(token):
        return False
    if token.lower() in PROSE_AUTH_NOUNS:
        return False
    # Any digit or credential punctuation => definitely credential.
    if any(ch.isdigit() or ch in "._~+/=-" for ch in token):
        return True
    # Pure alphabetic: mixed case (e.g. MySecretToken), length >= 10 (e.g. abcdefghijklmnop),
    # or explicit Authorization: header context.
    has_lower = any("a" <= c <= "z" for c in token)
    has_upper = any("A" <= c <= "Z" for c in token)
    if (has_lower and has_upper) or len(token) >= 10:
        return True
    if "authorization:" in line.lower():
        return True
    return False


def _redact_text(message: str, *, scan_slash_tokens: bool = True) -> str:
    """R6-W03 & R7-W04: Redact ALL secret categories checked by lint_secrets()."""
    redacted = SECRET_PREFIX_RE.sub("[REDACTED]", message)

    def _redact_auth(match: re.Match[str]) -> str:
        tok = match.group(1)
        if _is_auth_scheme_credential(tok, message):
            return match.group(0)[: match.start(1) - match.start(0)] + "[REDACTED]"
        return match.group(0)

    redacted = AUTH_SCHEME_RE.sub(_redact_auth, redacted)

    def _redact_url_q(match: re.Match[str]) -> str:
        sep, key_name, val = match.group(1), match.group(2), match.group(3)
        if BENIGN_KEY_SUFFIX_RE.search(key_name) or SAFE_PLACEHOLDER_RE.match(val):
            return match.group(0)
        return f"{sep}{key_name}=[REDACTED]"

    redacted = SENSITIVE_URL_QUERY_RE.sub(_redact_url_q, redacted)
    redacted = SENSITIVE_JSON_RE.sub(lambda m: f'"{m.group(1)}": "[REDACTED]"', redacted)
    redacted = SENSITIVE_EQ_RE.sub(
        lambda m: f"{m.group(0)[: m.start(1) - m.start(0)]}{m.group(1)}=[REDACTED]",
        redacted,
    )
    redacted = SENSITIVE_YAML_RE.sub(lambda m: f"{m.group(1)}: [REDACTED]", redacted)

    def _redact_high_entropy_slash(match: re.Match[str]) -> str:
        tok = match.group(0)
        if (
            "/" in tok
            and _has_mixed_char_classes(tok)
            and _shannon_entropy(tok) >= 4.4
            and not _is_ordinary_path(tok)
        ):
            return "[REDACTED]"
        return tok

    def _redact_high_entropy_seg(match: re.Match[str]) -> str:
        tok = match.group(0)
        if _has_mixed_char_classes(tok) and _shannon_entropy(tok) >= 4.4:
            return "[REDACTED]"
        return tok

    if scan_slash_tokens:
        redacted = HIGH_ENTROPY_TOKEN_RE.sub(_redact_high_entropy_slash, redacted)
    redacted = HIGH_ENTROPY_SEG_RE.sub(_redact_high_entropy_seg, redacted)
    return redacted


def _redact_error_text(message: str) -> str:
    return _redact_text(message, scan_slash_tokens=True)


_PATH_RESULT_KEYS = frozenset({"path", "backup_path", "latest_backup", "pre_restore_backup"})


def _redact_json_value(obj: Any, *, key_name: str | None = None) -> Any:
    """R7-W04: Recursively redact secret-shaped string fields inside results[] JSON payloads."""
    if isinstance(obj, dict):
        return {k: _redact_json_value(v, key_name=k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_json_value(item, key_name=key_name) for item in obj]
    if isinstance(obj, str):
        if key_name in ("sha256", "canary", "body", "help") or (
            key_name is not None and key_name.endswith("_sha256")
        ):
            return obj
        if key_name in _PATH_RESULT_KEYS:
            return _redact_text(obj, scan_slash_tokens=False)
        return _redact_error_text(obj)
    return obj


def _pick_error_code(errors: list[RulesCtlError]) -> int:
    best = errors[0].exit_code
    best_rank = ERROR_PRIORITY.get(best, 0)
    for err in errors[1:]:
        rank = ERROR_PRIORITY.get(err.exit_code, 0)
        if rank > best_rank:
            best = err.exit_code
            best_rank = rank
    return best


def lint_secrets(text: str, path: Path) -> None:
    """Reject secret-like literals before copying an existing file into backups/ (R4-W06, R5-W03, R6-W02, R7-W03)."""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if BEGIN_MARKER_RE.match(line) or END_MARKER_RE.match(line):
            continue
        if SECRET_PREFIX_RE.search(line):
            raise RulesCtlError(
                f"Secret-like token detected in {path}; refusing mutation/backup",
                EXIT_SECURITY,
            )
        for auth_match in AUTH_SCHEME_RE.finditer(line):
            if _is_auth_scheme_credential(auth_match.group(1), line):
                raise RulesCtlError(
                    f"Auth-header credential detected in {path}; refusing mutation/backup",
                    EXIT_SECURITY,
                )
        for q_match in SENSITIVE_URL_QUERY_RE.finditer(line):
            key_name = q_match.group(2)
            val_clean = q_match.group(3).strip()
            if (
                not BENIGN_KEY_SUFFIX_RE.search(key_name)
                and val_clean
                and not SAFE_PLACEHOLDER_RE.match(val_clean)
            ):
                raise RulesCtlError(
                    f"Sensitive URL query parameter detected in {path}; refusing mutation/backup",
                    EXIT_SECURITY,
                )
        for match in SENSITIVE_JSON_RE.finditer(line):
            key_name = match.group(1)
            val_clean = (match.group(2) or "").strip()
            if (
                not BENIGN_KEY_SUFFIX_RE.search(key_name)
                and val_clean
                and not SAFE_PLACEHOLDER_RE.match(val_clean)
            ):
                raise RulesCtlError(
                    f"Sensitive JSON credential field detected in {path}; refusing mutation/backup",
                    EXIT_SECURITY,
                )
        for pattern in (SENSITIVE_EQ_RE, SENSITIVE_YAML_RE):
            for match in pattern.finditer(line):
                key_name = match.group(1)
                if BENIGN_KEY_SUFFIX_RE.search(key_name):
                    continue
                val = match.group(2) or match.group(3) or match.group(4) or match.group(5) or ""
                val_clean = val.strip()
                if val_clean and not SAFE_PLACEHOLDER_RE.match(val_clean):
                    raise RulesCtlError(
                        f"Sensitive credential assignment detected in {path}; refusing mutation/backup",
                        EXIT_SECURITY,
                    )
        # R7-W03: Check slash-containing Base64/high-entropy credentials BEFORE splitting on `/`,
        # and also check each individual `/` segment.
        for chunk in re.split(r"[\s\\?&='\"`<>()\[\]{},;]+", line):
            for tok_match in HIGH_ENTROPY_TOKEN_RE.finditer(chunk):
                tok = tok_match.group(0)
                if (
                    _has_mixed_char_classes(tok)
                    and _shannon_entropy(tok) >= 4.4
                    and not _is_ordinary_path(tok)
                ):
                    raise RulesCtlError(
                        f"High-entropy credential-like string detected in {path}; refusing mutation/backup",
                        EXIT_SECURITY,
                    )
            for seg in chunk.split("/"):
                for seg_match in HIGH_ENTROPY_SEG_RE.finditer(seg):
                    st = seg_match.group(0)
                    if _has_mixed_char_classes(st) and _shannon_entropy(st) >= 4.4:
                        raise RulesCtlError(
                            f"High-entropy credential-like string detected in {path}; refusing mutation/backup",
                            EXIT_SECURITY,
                        )


# ---------------------------------------------------------------------------
# Windows non-mutating preflight probe (R4-W02: NEVER writes or truncates!)
# ---------------------------------------------------------------------------
_WIN32_KERNEL32: Any = None
_WIN32_INVALID_HANDLE: int = -1
_WIN32_BY_HANDLE_INFO_CLS: Any = None


def _get_win32_probe_api() -> tuple[Any, Any]:
    global _WIN32_KERNEL32, _WIN32_INVALID_HANDLE, _WIN32_BY_HANDLE_INFO_CLS
    if _WIN32_KERNEL32 is not None:
        return _WIN32_KERNEL32, _WIN32_BY_HANDLE_INFO_CLS

    import ctypes
    from ctypes import wintypes

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", _FILETIME),
            ("ftLastAccessTime", _FILETIME),
            ("ftLastWriteTime", _FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE

    k32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    k32.GetFileInformationByHandle.restype = wintypes.BOOL

    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    _WIN32_INVALID_HANDLE = ctypes.c_void_p(-1).value
    _WIN32_KERNEL32 = k32
    _WIN32_BY_HANDLE_INFO_CLS = _BY_HANDLE_FILE_INFORMATION
    return k32, _BY_HANDLE_FILE_INFORMATION


def _win32_non_mutating_probe(path: Path, *, check_delete_lock: bool) -> None:
    """Strictly non-mutating probe: checks reparse points, hard links (nlink>1), read-only, and DELETE lock."""
    import ctypes

    k32, info_cls = _get_win32_probe_api()
    DELETE = 0x00010000
    FILE_READ_ATTRIBUTES = 0x0080
    OPEN_EXISTING = 3
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_ATTRIBUTE_READONLY = 0x0001
    FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

    desired = (DELETE | FILE_READ_ATTRIBUTES) if check_delete_lock else FILE_READ_ATTRIBUTES
    share = 0 if check_delete_lock else (0x0001 | 0x0002 | 0x0004)

    handle = k32.CreateFileW(
        str(path),
        desired,
        share,
        None,
        OPEN_EXISTING,
        FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle is None or handle == _WIN32_INVALID_HANDLE:
        err = ctypes.get_last_error()
        raise RulesCtlError(
            f"Target file is locked or cannot be atomically replaced ({path}, winerror={err})",
            EXIT_ERROR,
        )
    try:
        info = info_cls()
        if not k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            err = ctypes.get_last_error()
            raise RulesCtlError(
                f"Failed to inspect file metadata on {path} (winerror={err})", EXIT_ERROR
            )
        if info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
            raise RulesCtlError(
                f"Refusing to access symlink or reparse point: {path}", EXIT_CONFLICT
            )
        if info.nNumberOfLinks > 1:
            raise RulesCtlError(
                f"Refusing to access hard-linked file (links={info.nNumberOfLinks}): {path}",
                EXIT_CONFLICT,
            )
        if check_delete_lock and (info.dwFileAttributes & FILE_ATTRIBUTE_READONLY):
            raise RulesCtlError(f"Target file is read-only: {path}", EXIT_ERROR)
    finally:
        k32.CloseHandle(handle)


def _is_reparse_or_symlink(lst: os.stat_result) -> bool:
    if stat.S_ISLNK(lst.st_mode):
        return True
    if os.name == "nt" and bool(getattr(lst, "st_file_attributes", 0) & 0x0400):
        return True
    return False


def _reject_reparse_in_supplied_path(raw_str: str, flag_name: str) -> None:
    """R6-W01, R7-W05 & R7-W07: Reject symlinks/Windows junctions BEFORE calling .resolve()."""
    try:
        expanded = Path(raw_str).expanduser()
        abs_no_resolve = Path(os.path.abspath(str(expanded)))
    except (OSError, ValueError, RuntimeError) as exc:
        raise RulesCtlError(f"Invalid {flag_name} path", EXIT_USAGE) from exc

    parts = abs_no_resolve.parts
    if not parts:
        return
    cur = Path(parts[0])
    for depth, part in enumerate(parts[1:], start=1):
        cur = cur / part
        if sys.platform == "darwin" and depth == 1 and part in ("var", "tmp", "etc"):
            continue
        try:
            lst = os.lstat(cur)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise RulesCtlError(f"Failed to inspect {flag_name} path: {exc}", EXIT_ERROR) from exc
        if _is_reparse_or_symlink(lst):
            raise RulesCtlError(
                f"Refusing to traverse symlink or reparse point in {flag_name}: {cur}",
                EXIT_CONFLICT,
            )


def _check_directory_chain_no_reparse(
    anchor: Path,
    target_path: Path,
    *,
    include_leaf_as_dir: bool = False,
    check_writable: bool = True,
) -> None:
    """Walk every directory component from anchor down to target; reject any symlink/junction."""
    try:
        rel = target_path.relative_to(anchor)
    except ValueError as exc:
        raise RulesCtlError(
            f"Target path escapes root directory: {target_path}", EXIT_CONFLICT
        ) from exc

    dir_parts = rel.parts if include_leaf_as_dir else rel.parts[:-1]
    cur = anchor
    last_existing: Path | None = None

    try:
        anchor_lst = os.lstat(cur)
        if _is_reparse_or_symlink(anchor_lst):
            raise RulesCtlError(
                f"Refusing to traverse symlink or reparse point directory: {cur}", EXIT_CONFLICT
            )
        if not stat.S_ISDIR(anchor_lst.st_mode):
            raise RulesCtlError(f"Root path is blocked by non-directory: {cur}", EXIT_ERROR)
        last_existing = cur
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise RulesCtlError(f"Failed to inspect directory {cur}: {exc}", EXIT_ERROR) from exc

    for part in dir_parts:
        cur = cur / part
        try:
            lst = os.lstat(cur)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise RulesCtlError(f"Failed to inspect directory {cur}: {exc}", EXIT_ERROR) from exc
        if _is_reparse_or_symlink(lst):
            raise RulesCtlError(
                f"Refusing to traverse symlink or reparse point directory: {cur}", EXIT_CONFLICT
            )
        if not stat.S_ISDIR(lst.st_mode):
            raise RulesCtlError(f"Parent path is blocked by non-directory: {cur}", EXIT_ERROR)
        last_existing = cur

    if check_writable and last_existing is not None and os.name != "nt":
        if not os.access(last_existing, os.W_OK | os.X_OK):
            raise RulesCtlError(f"Directory is not writable: {last_existing}", EXIT_ERROR)


def _check_not_symlink_or_hardlink(path: Path) -> bool:
    """Inspect `path` via lstat without following symlinks. Returns True if path exists as a regular file."""
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise RulesCtlError(f"Failed to lstat {path}: {exc}", EXIT_ERROR) from exc

    if _is_reparse_or_symlink(lst):
        raise RulesCtlError(f"Refusing to access symlink or reparse point: {path}", EXIT_CONFLICT)
    if stat.S_ISDIR(lst.st_mode):
        raise RulesCtlError(f"Target path is an existing directory, not a file: {path}", EXIT_ERROR)
    if not stat.S_ISREG(lst.st_mode):
        raise RulesCtlError(f"Target path is not a regular file: {path}", EXIT_ERROR)
    if lst.st_nlink > 1:
        raise RulesCtlError(
            f"Refusing to access hard-linked file (links={lst.st_nlink}): {path}", EXIT_CONFLICT
        )
    if os.name == "nt":
        _win32_non_mutating_probe(path, check_delete_lock=False)
    return True


def _check_file_writable(path: Path, *, probe_delete_lock: bool = True) -> None:
    _check_not_symlink_or_hardlink(path)
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise RulesCtlError(f"Failed to stat file {path}: {exc}", EXIT_ERROR) from exc
    if (st.st_mode & stat.S_IWRITE) == 0:
        raise RulesCtlError(f"Target file is read-only: {path}", EXIT_ERROR)
    if os.name == "nt":
        if probe_delete_lock:
            _win32_non_mutating_probe(path, check_delete_lock=True)
        return
    try:
        with path.open("r+b"):
            pass
    except OSError as exc:
        raise RulesCtlError(f"Target file is not writable ({path}): {exc}", EXIT_ERROR) from exc


def _atomic_write_bytes(
    target: Path,
    data: bytes,
    *,
    before_replace: Any = None,
) -> None:
    """Write `data` to a temp file, flush/fsync, run optional pre-replace check, then os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _preflight_target_path(
    anchor: Path, path: Path, *, check_writable: bool = True
) -> tuple[bool, bytes, str | None]:
    """Read-only check: ancestor chain has no symlinks/junctions, leaf is unobstructed & readable."""
    _check_directory_chain_no_reparse(
        anchor, path, include_leaf_as_dir=False, check_writable=check_writable
    )
    existed = _check_not_symlink_or_hardlink(path)

    if not existed:
        return False, b"", None

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise RulesCtlError(f"Failed to read target file {path}: {exc}", EXIT_ERROR) from exc

    if check_writable:
        _check_file_writable(path, probe_delete_lock=True)

    return True, raw_bytes, _sha256_bytes(raw_bytes)


def _verify_disk_unchanged(
    path: Path, expected_exists: bool, expected_sha256: str | None
) -> None:
    """Verify disk state matches snapshot immediately before atomic replacement/unlink."""
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        if expected_exists:
            raise RulesCtlError(
                f"Concurrent external modification detected on {path} (file removed)",
                EXIT_CONFLICT,
            )
        return
    except OSError as exc:
        raise RulesCtlError(f"Failed to lstat target file {path}: {exc}", EXIT_ERROR) from exc

    if not expected_exists:
        raise RulesCtlError(
            f"Concurrent external modification detected on {path} (file created concurrently)",
            EXIT_CONFLICT,
        )
    if _is_reparse_or_symlink(lst):
        raise RulesCtlError(
            f"Concurrent external conflict: target became a symlink/reparse point ({path})",
            EXIT_CONFLICT,
        )
    if not stat.S_ISREG(lst.st_mode):
        raise RulesCtlError(
            f"Concurrent external conflict: target is no longer a regular file ({path})",
            EXIT_CONFLICT,
        )
    if lst.st_nlink > 1:
        raise RulesCtlError(
            f"Concurrent external conflict: target became hard-linked ({path})", EXIT_CONFLICT
        )
    try:
        current_bytes = path.read_bytes()
    except OSError as exc:
        raise RulesCtlError(f"Failed to re-read target file {path}: {exc}", EXIT_ERROR) from exc
    if _sha256_bytes(current_bytes) != expected_sha256:
        raise RulesCtlError(
            f"Concurrent external modification detected on {path}; aborting without overwriting",
            EXIT_CONFLICT,
        )


def _commit_write_bytes(
    path: Path, data: bytes, expected_exists: bool, expected_sha256: str | None
) -> None:
    """All target writes use temp-file + fsync + pre-replace SHA verification + os.replace."""
    _verify_disk_unchanged(path, expected_exists, expected_sha256)
    try:
        _atomic_write_bytes(
            path,
            data,
            before_replace=lambda: _verify_disk_unchanged(path, expected_exists, expected_sha256),
        )
    except RulesCtlError:
        raise
    except OSError as exc:
        raise RulesCtlError(f"Failed to write target file {path}: {exc}", EXIT_ERROR) from exc


def _commit_unlink(path: Path, expected_sha256: str | None) -> None:
    _verify_disk_unchanged(path, True, expected_sha256)
    try:
        path.unlink()
    except OSError as exc:
        raise RulesCtlError(f"Failed to delete target file {path}: {exc}", EXIT_ERROR) from exc


def _rollback_transaction(
    committed_targets: list[tuple[Path, bool, bytes, bytes | None]],
    created_backups: list[Path],
) -> list[str]:
    """Verify target still matches our written bytes before reverting; never drop recovery backups on failure."""
    rollback_errors: list[str] = []

    for path, existed_before, orig_bytes, written_bytes in reversed(committed_targets):
        expected_written_exists = written_bytes is not None
        expected_written_sha = _sha256_bytes(written_bytes) if written_bytes is not None else None
        try:
            _verify_disk_unchanged(path, expected_written_exists, expected_written_sha)
        except RulesCtlError as exc:
            rollback_errors.append(
                f"Rollback skipped for {_format_path(path)} to protect external edit: {exc.message}"
            )
            continue

        try:
            if existed_before:
                _atomic_write_bytes(
                    path,
                    orig_bytes,
                    before_replace=lambda p=path, ex=expected_written_exists, sha=expected_written_sha: _verify_disk_unchanged(
                        p, ex, sha
                    ),
                )
            else:
                _verify_disk_unchanged(path, expected_written_exists, expected_written_sha)
                path.unlink()
        except (RulesCtlError, OSError) as exc:
            rollback_errors.append(f"Rollback failed for {_format_path(path)}: {exc}")

    if rollback_errors:
        if created_backups:
            kept = ", ".join(_format_path(p) for p in created_backups)
            rollback_errors.append(f"Recovery backups preserved on disk: {kept}")
        return rollback_errors

    for bak_path in reversed(created_backups):
        try:
            bak_path.unlink(missing_ok=True)
        except OSError as exc:
            rollback_errors.append(
                f"Rollback cleanup failed for backup {_format_path(bak_path)}: {exc}"
            )
    return rollback_errors


def _raise_with_rollback(
    primary_exc: BaseException,
    committed_targets: list[tuple[Path, bool, bytes, bytes | None]],
    created_backups: list[Path],
) -> NoReturn:
    rb_errors = _rollback_transaction(committed_targets, created_backups)
    if isinstance(primary_exc, RulesCtlError):
        if rb_errors:
            raise RulesCtlError(
                primary_exc.message,
                exit_code=primary_exc.exit_code,
                extra_errors=primary_exc.extra_errors + rb_errors,
            ) from primary_exc
        raise primary_exc
    if rb_errors:
        raise RulesCtlError(
            f"Transaction failed: {primary_exc}",
            exit_code=EXIT_ERROR,
            extra_errors=rb_errors,
        ) from primary_exc
    raise primary_exc


def _lock_timeout() -> float:
    raw = os.environ.get("RULESCTL_LOCK_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_LOCK_TIMEOUT_SEC


@contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    """Cross-platform advisory cross-process exclusive lock without Windows LK_LOCK 10s EDEADLK."""
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = lock_path.open("a+b")
    except OSError as exc:
        raise RulesCtlError(f"Failed to open lock file {lock_path}: {exc}", EXIT_ERROR) from exc

    acquired = False
    deadline = time.monotonic() + _lock_timeout()
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            if os.fstat(fh.fileno()).st_size == 0:
                fh.write(b"\0")
                fh.flush()
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RulesCtlError(
                            f"Timed out waiting for exclusive lock: {lock_path}",
                            EXIT_CONFLICT,
                        )
                    time.sleep(0.05)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RulesCtlError(
                            f"Timed out waiting for exclusive lock: {lock_path}",
                            EXIT_CONFLICT,
                        )
                    time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def load_presets(index_path: Path = PRESETS_INDEX) -> dict[str, Preset]:
    if not index_path.is_file():
        raise RulesCtlError(f"Presets index not found: {index_path}", EXIT_ERROR)
    try:
        data = tomllib.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise RulesCtlError(f"Failed to parse presets.toml: {exc}", EXIT_USAGE) from exc

    sv = data.get("schema_version")
    if isinstance(sv, bool) or sv != 1:
        raise RulesCtlError("Unsupported presets.toml schema_version", EXIT_USAGE)

    raw_presets = data.get("presets")
    if not isinstance(raw_presets, dict) or not raw_presets:
        raise RulesCtlError("presets.toml defines no [presets.<id>] entries", EXIT_USAGE)

    presets_root = index_path.parent.resolve()
    result: dict[str, Preset] = {}
    for preset_id, meta in raw_presets.items():
        if not PRESET_ID_RE.match(preset_id):
            raise RulesCtlError("Invalid preset id in presets.toml", EXIT_USAGE)
        if not isinstance(meta, dict):
            raise RulesCtlError(f"Preset {preset_id!r} must be a table", EXIT_USAGE)
        scope = meta.get("scope")
        if scope not in VALID_SCOPES:
            raise RulesCtlError(f"Invalid scope for preset {preset_id!r}", EXIT_USAGE)
        rel_file = meta.get("file")
        if not isinstance(rel_file, str) or not rel_file or rel_file.startswith(("/", "\\")):
            raise RulesCtlError(f"Invalid file path for {preset_id!r}", EXIT_USAGE)
        file_path = (presets_root / rel_file).resolve()
        if not file_path.is_relative_to(presets_root) or not file_path.is_file():
            raise RulesCtlError(
                f"Preset markdown file missing or outside presets/: {rel_file}",
                EXIT_USAGE,
            )

        try:
            raw_body = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RulesCtlError(
                f"Failed to read preset markdown file {rel_file}: {exc}", EXIT_ERROR
            ) from exc

        body = raw_body.replace("\r\n", "\n").rstrip("\n")
        canary = str(meta.get("canary", ""))
        if not canary or canary not in body:
            raise RulesCtlError(
                f"Preset {preset_id!r} is missing its declared canary string",
                EXIT_USAGE,
            )
        chars = meta.get("characteristics", [])
        if not isinstance(chars, list) or not all(isinstance(x, str) for x in chars):
            raise RulesCtlError(f"Preset {preset_id!r} has invalid characteristics", EXIT_USAGE)
        token_est = meta.get("token_estimate")
        if isinstance(token_est, bool) or not isinstance(token_est, int) or token_est <= 0:
            raise RulesCtlError(f"Preset {preset_id!r} has invalid token_estimate", EXIT_USAGE)

        result[preset_id] = Preset(
            preset_id=preset_id,
            scope=scope,
            title=str(meta.get("title", preset_id)),
            file=rel_file,
            summary=str(meta.get("summary", "")),
            characteristics=tuple(chars),
            token_estimate=token_est,
            canary=canary,
            body=body,
            sha256=compute_block_sha256(preset_id, body),
        )
    return result


def render_managed_block(preset: Preset) -> str:
    return (
        f"<!-- rules-manager:begin id={preset.preset_id} sha={preset.sha256} -->\n"
        f"{preset.body}\n"
        f"<!-- rules-manager:end -->"
    )


def inspect_managed_block(text: str) -> BlockInspection:
    """Inspect a file's text for a rules-manager managed block and verify its SHA-256."""
    if not text:
        return BlockInspection(state="absent", has_external_content=False)

    raw_lines = text.split("\n")
    clean_lines = [line[:-1] if line.endswith("\r") else line for line in raw_lines]
    line_starts: list[int] = []
    offset = 0
    for idx, line in enumerate(raw_lines):
        line_starts.append(offset)
        offset += len(line) + (1 if idx < len(raw_lines) - 1 else 0)

    marker_indices = [
        idx for idx, line in enumerate(clean_lines) if MARKER_LINE_RE.search(line)
    ]

    if not marker_indices:
        return BlockInspection(state="absent", has_external_content=len(text) > 0)

    if len(marker_indices) != 2:
        return BlockInspection(
            state="tampered",
            has_external_content=True,
            reason=(
                f"Malformed or unpaired rules-manager marker lines "
                f"(expected 2 markers, found {len(marker_indices)})"
            ),
        )

    begin_idx, end_idx = marker_indices
    begin_match = BEGIN_MARKER_RE.match(clean_lines[begin_idx])
    end_match = END_MARKER_RE.match(clean_lines[end_idx])
    if not begin_match or not end_match:
        return BlockInspection(
            state="tampered",
            has_external_content=True,
            reason="Managed block marker syntax was modified, truncated, or reordered",
        )

    preset_id = begin_match.group(1)
    recorded_sha = begin_match.group(2)
    inner_body = "\n".join(clean_lines[begin_idx + 1 : end_idx])
    actual_sha = compute_block_sha256(preset_id, inner_body)

    block_start = line_starts[begin_idx]
    block_end = line_starts[end_idx] + len(clean_lines[end_idx])

    outside_before = text[:block_start]
    outside_after = text[block_end:]
    has_external = bool(outside_before) or (outside_after not in ("", "\n", "\r\n"))

    if actual_sha != recorded_sha:
        return BlockInspection(
            state="tampered",
            preset_id=preset_id,
            recorded_sha=recorded_sha,
            actual_sha=actual_sha,
            block_start=block_start,
            block_end=block_end,
            has_external_content=has_external,
            reason=(
                f"Managed block for '{preset_id}' failed SHA-256 integrity check "
                f"(expected {recorded_sha[:12]}..., got {actual_sha[:12]}...)"
            ),
        )

    return BlockInspection(
        state="installed",
        preset_id=preset_id,
        recorded_sha=recorded_sha,
        actual_sha=actual_sha,
        block_start=block_start,
        block_end=block_end,
        has_external_content=has_external,
    )


def apply_block_to_text(
    existing_text: str, preset: Preset
) -> tuple[str, BlockInspection, str, str, str, int, int, str | None, str | None]:
    """Return (new_text, prior_insp, action, prefix_sep, suffix_sep, prefix_eols, suffix_eols, orig_prefix_sha, orig_prefix_lf_sha)."""
    inspection = inspect_managed_block(existing_text)
    if inspection.state == "tampered":
        raise RulesCtlError(
            f"Refusing to modify tampered managed block: {inspection.reason}",
            EXIT_TAMPERED,
        )

    new_block = render_managed_block(preset)
    if inspection.state == "installed":
        assert inspection.block_start is not None and inspection.block_end is not None
        if inspection.preset_id == preset.preset_id and inspection.actual_sha == preset.sha256:
            return existing_text, inspection, "unchanged", "", "\n", 0, 1, None, None
        updated = (
            existing_text[: inspection.block_start]
            + new_block
            + existing_text[inspection.block_end :]
        )
        return updated, inspection, "switched", "", "\n", 0, 1, None, None

    orig_prefix_sha = _sha256_text(existing_text)
    orig_prefix_lf_sha = _sha256_text(existing_text.replace("\r\n", "\n"))
    if not existing_text:
        prefix_sep = ""
        prefix_eols = 0
        suffix_sep = "\n"
        suffix_eols = 1
        return (
            new_block + suffix_sep,
            inspection,
            "applied",
            prefix_sep,
            suffix_sep,
            prefix_eols,
            suffix_eols,
            orig_prefix_sha,
            orig_prefix_lf_sha,
        )
    if existing_text.endswith("\r\n"):
        prefix_sep = "\r\n"
        prefix_eols = 1
    elif existing_text.endswith("\n"):
        prefix_sep = "\n"
        prefix_eols = 1
    else:
        prefix_sep = "\n\n"
        prefix_eols = 2
    suffix_sep = "\n"
    suffix_eols = 1
    return (
        existing_text + prefix_sep + new_block + suffix_sep,
        inspection,
        "applied",
        prefix_sep,
        suffix_sep,
        prefix_eols,
        suffix_eols,
        orig_prefix_sha,
        orig_prefix_lf_sha,
    )


def _strip_trailing_eols(text: str, count: int) -> tuple[str, int]:
    """Strip up to `count` trailing EOLs atomically (CRLF is never split into CR)."""
    removed = 0
    for _ in range(count):
        if text.endswith("\r\n"):
            text = text[:-2]
            removed += 1
        elif text.endswith("\n"):
            text = text[:-1]
            removed += 1
        else:
            break
    return text, removed


def _strip_leading_eols(text: str, count: int) -> tuple[str, int]:
    """Strip up to `count` leading EOLs atomically (CRLF is never split into CR)."""
    removed = 0
    for _ in range(count):
        if text.startswith("\r\n"):
            text = text[2:]
            removed += 1
        elif text.startswith("\n"):
            text = text[1:]
            removed += 1
        else:
            break
    return text, removed


def remove_block_from_text(
    existing_text: str,
    *,
    insert_prefix_sep: str = "",
    insert_prefix_eols: int = 0,
    insert_suffix_eols: int = 1,
    orig_prefix_sha256: str | None = None,
    orig_prefix_lf_sha256: str | None = None,
) -> tuple[str, BlockInspection]:
    """Surgically strip ONLY the managed block and its exact recorded insertion separators."""
    inspection = inspect_managed_block(existing_text)
    if inspection.state == "tampered":
        raise RulesCtlError(
            f"Refusing to remove tampered managed block: {inspection.reason}",
            EXIT_TAMPERED,
        )
    if inspection.state == "absent":
        return existing_text, inspection

    assert inspection.block_start is not None and inspection.block_end is not None
    before = existing_text[: inspection.block_start]
    after = existing_text[inspection.block_end :]

    if (
        insert_prefix_sep
        and orig_prefix_sha256 is not None
        and before.endswith(insert_prefix_sep)
        and _sha256_text(before[: -len(insert_prefix_sep)]) == orig_prefix_sha256
    ):
        clean_before = before[: -len(insert_prefix_sep)]
    elif insert_prefix_eols > 0 and orig_prefix_lf_sha256 is not None:
        cand_before, removed = _strip_trailing_eols(before, insert_prefix_eols)
        if (
            removed == insert_prefix_eols
            and _sha256_text(cand_before.replace("\r\n", "\n")) == orig_prefix_lf_sha256
        ):
            clean_before = cand_before
        else:
            clean_before = before
    else:
        clean_before = before

    clean_after, _ = _strip_leading_eols(after, insert_suffix_eols)

    if (
        clean_before
        and clean_after
        and not clean_before.endswith(("\n", "\r"))
        and not clean_after.startswith(("\n", "\r"))
    ):
        return clean_before + "\n" + clean_after, inspection
    return clean_before + clean_after, inspection


def _validate_baseline_record(record: Any, context: str, *, exit_code: int = EXIT_ERROR) -> None:
    if not isinstance(record, dict):
        raise RulesCtlError(f"Corrupt rules-manager ledger: {context} must be an object", exit_code)
    for bkey in ("existed_before", "existed_empty"):
        if bkey in record and not isinstance(record[bkey], bool):
            raise RulesCtlError(
                f"Corrupt rules-manager ledger: {context}.{bkey} must be boolean", exit_code
            )
    if record.get("existed_before") is False and record.get("existed_empty") is True:
        raise RulesCtlError(
            f"Corrupt rules-manager ledger: {context} has contradictory existed_before=false and existed_empty=true",
            exit_code,
        )
    for skey in ("insert_prefix_sep", "insert_suffix_sep", "path", "preset_id", "sha256"):
        if skey in record and record[skey] is not None:
            if not isinstance(record[skey], str) or (skey == "path" and "\x00" in record[skey]):
                raise RulesCtlError(
                    f"Corrupt rules-manager ledger: {context}.{skey} invalid", exit_code
                )
    for ikey in ("insert_prefix_eols", "insert_suffix_eols"):
        if ikey in record:
            val = record[ikey]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise RulesCtlError(
                    f"Corrupt rules-manager ledger: {context}.{ikey} must be a non-negative int",
                    exit_code,
                )
    for hkey in ("orig_prefix_sha256", "orig_prefix_lf_sha256", "entry_sha256"):
        if hkey in record:
            val = record[hkey]
            if val is not None and (not isinstance(val, str) or not SHA256_HEX_RE.match(val)):
                raise RulesCtlError(
                    f"Corrupt rules-manager ledger: {context}.{hkey} invalid",
                    exit_code,
                )


def _validate_managed_baseline_semantics(
    target_key: str, snap: dict[str, Any], *, require_entry_sha: bool = False
) -> None:
    """Validate structural invariants & optional entry_sha256 on a managed baseline record (exit 4 on tamper)."""
    _validate_baseline_record(snap, "baseline", exit_code=EXIT_TAMPERED)

    if require_entry_sha:
        rec_sha = snap.get("entry_sha256")
        if not isinstance(rec_sha, str) or rec_sha != compute_target_baseline_sha256(snap):
            raise RulesCtlError(
                "Active ledger baseline failed integrity check (tampered metadata)",
                EXIT_TAMPERED,
            )
    elif "entry_sha256" in snap and snap["entry_sha256"] is not None:
        if snap["entry_sha256"] != compute_target_baseline_sha256(snap):
            raise RulesCtlError(
                "Baseline entry_sha256 failed integrity check (tampered metadata)",
                EXIT_TAMPERED,
            )

    snap_path = snap.get("path")
    if not isinstance(snap_path, str) or not snap_path or "\x00" in snap_path:
        raise RulesCtlError("Missing or invalid path in baseline metadata", EXIT_TAMPERED)
    try:
        if _canonical_key(Path(snap_path)) != target_key:
            raise RulesCtlError("Baseline path does not match target file", EXIT_TAMPERED)
    except (OSError, ValueError, RuntimeError) as exc:
        raise RulesCtlError(f"Invalid baseline path: {exc}", EXIT_TAMPERED) from exc

    existed_before = snap.get("existed_before")
    existed_empty = snap.get("existed_empty")
    if not isinstance(existed_before, bool) or not isinstance(existed_empty, bool):
        raise RulesCtlError(
            "Baseline missing boolean existed_before/existed_empty", EXIT_TAMPERED
        )
    if existed_before is False and existed_empty is True:
        raise RulesCtlError(
            "Baseline has contradictory existed_before=false and existed_empty=true",
            EXIT_TAMPERED,
        )

    psep = snap.get("insert_prefix_sep")
    ssep = snap.get("insert_suffix_sep")
    prefix_eols = snap.get("insert_prefix_eols")
    suffix_eols = snap.get("insert_suffix_eols")

    if psep not in ("", "\n", "\r\n", "\n\n"):
        raise RulesCtlError("Baseline has invalid insert_prefix_sep", EXIT_TAMPERED)
    if (
        isinstance(prefix_eols, bool)
        or not isinstance(prefix_eols, int)
        or prefix_eols != psep.count("\n")
    ):
        raise RulesCtlError(
            "Baseline insert_prefix_eols disagrees with insert_prefix_sep", EXIT_TAMPERED
        )
    if ssep != "\n" or isinstance(suffix_eols, bool) or suffix_eols != 1:
        raise RulesCtlError(
            "Baseline insert_suffix_sep/insert_suffix_eols tampered", EXIT_TAMPERED
        )

    empty_sha = _sha256_text("")
    orig_lf_sha = snap.get("orig_prefix_lf_sha256")
    orig_raw_sha = snap.get("orig_prefix_sha256")

    if existed_before is False or existed_empty is True:
        if prefix_eols != 0 or psep != "":
            raise RulesCtlError(
                "Baseline claims empty/non-existent baseline with non-zero prefix separator",
                EXIT_TAMPERED,
            )
        if orig_lf_sha != empty_sha or orig_raw_sha != empty_sha:
            raise RulesCtlError(
                "Baseline claims empty/non-existent baseline without empty prefix hashes",
                EXIT_TAMPERED,
            )
    else:
        if orig_lf_sha is None and orig_raw_sha is None:
            if prefix_eols != 0 or psep != "":
                raise RulesCtlError(
                    "Baseline missing prefix hashes despite non-zero prefix separator",
                    EXIT_TAMPERED,
                )
        else:
            if orig_lf_sha is None or orig_raw_sha is None:
                raise RulesCtlError("Baseline has incomplete prefix hashes", EXIT_TAMPERED)
            if orig_lf_sha == empty_sha or orig_raw_sha == empty_sha:
                raise RulesCtlError(
                    "Baseline claims non-empty baseline with empty prefix hash", EXIT_TAMPERED
                )
            if prefix_eols == 0:
                raise RulesCtlError(
                    "Baseline claims non-empty baseline with zero prefix separator", EXIT_TAMPERED
                )


def _validate_restore_baseline_consistency(
    target_key: str,
    entry: dict[str, Any],
    backup_bytes: bytes,
    backup_text: str | None,
    backup_insp: BlockInspection,
) -> None:
    """R4-W04, R5-W04 & R7-W06: Strictly validate backup metadata and baseline_snapshot (exit 4 on tamper)."""
    raw_tp = entry.get("target_path")
    if not isinstance(raw_tp, str) or not raw_tp or "\x00" in raw_tp:
        raise RulesCtlError("Missing or invalid target_path in backup entry", EXIT_TAMPERED)
    try:
        if _canonical_key(Path(raw_tp)) != target_key:
            raise RulesCtlError(
                "Backup entry target_path does not match target file", EXIT_TAMPERED
            )
    except (OSError, ValueError, RuntimeError) as exc:
        raise RulesCtlError(f"Invalid backup target_path: {exc}", EXIT_TAMPERED) from exc

    # R7-W06: Require explicit non-bool int `size` matching actual backup bytes.
    size_val = entry.get("size")
    if isinstance(size_val, bool) or not isinstance(size_val, int) or size_val != len(backup_bytes):
        raise RulesCtlError(
            "Backup entry size is missing, invalid, or does not match backup file size",
            EXIT_TAMPERED,
        )

    if backup_insp.state == "tampered":
        raise RulesCtlError(
            f"Refusing to restore tampered backup block: {backup_insp.reason}", EXIT_TAMPERED
        )

    snap = entry.get("baseline_snapshot")
    recorded_snap_sha = entry.get("snapshot_sha256")
    if not isinstance(recorded_snap_sha, str) or not SHA256_HEX_RE.match(recorded_snap_sha):
        raise RulesCtlError(
            "Backup entry is missing a valid snapshot_sha256 integrity hash", EXIT_TAMPERED
        )
    expected_snap_sha = compute_backup_snapshot_sha256(
        raw_tp,
        str(entry.get("sha256", "")),
        len(backup_bytes),
        snap if isinstance(snap, dict) else None,
    )
    if recorded_snap_sha != expected_snap_sha:
        raise RulesCtlError(
            "Backup baseline_snapshot failed integrity verification (tampered metadata)",
            EXIT_TAMPERED,
        )

    if backup_insp.state == "absent":
        if snap is None:
            return
        if not isinstance(snap, dict):
            raise RulesCtlError("Tampered baseline_snapshot in backup entry", EXIT_TAMPERED)
        _validate_baseline_record(snap, "baseline_snapshot", exit_code=EXIT_TAMPERED)
        snap_path = snap.get("path")
        if snap_path is not None:
            if not isinstance(snap_path, str) or not snap_path or "\x00" in snap_path:
                raise RulesCtlError("Invalid path in unmanaged baseline_snapshot", EXIT_TAMPERED)
            try:
                if _canonical_key(Path(snap_path)) != target_key:
                    raise RulesCtlError(
                        "baseline_snapshot path does not match target file", EXIT_TAMPERED
                    )
            except (OSError, ValueError, RuntimeError) as exc:
                raise RulesCtlError(f"Invalid baseline_snapshot path: {exc}", EXIT_TAMPERED) from exc
        if snap.get("preset_id") is not None or snap.get("sha256") is not None:
            raise RulesCtlError(
                "baseline_snapshot claims preset_id/sha256 on backup without managed block",
                EXIT_TAMPERED,
            )
        if snap.get("existed_empty") is True and len(backup_bytes) != 0:
            raise RulesCtlError(
                "baseline_snapshot claims existed_empty=true on non-empty unmanaged backup",
                EXIT_TAMPERED,
            )
        if snap.get("existed_before") is False and len(backup_bytes) != 0:
            raise RulesCtlError(
                "baseline_snapshot claims existed_before=false on non-empty unmanaged backup",
                EXIT_TAMPERED,
            )
        if (
            snap.get("existed_before") is True
            and snap.get("existed_empty") is False
            and len(backup_bytes) == 0
        ):
            raise RulesCtlError(
                "baseline_snapshot claims existed_empty=false on 0-byte unmanaged backup",
                EXIT_TAMPERED,
            )
        return

    assert backup_text is not None
    if not isinstance(snap, dict):
        raise RulesCtlError(
            "Refusing to restore managed backup without a valid baseline_snapshot",
            EXIT_TAMPERED,
        )
    _validate_managed_baseline_semantics(target_key, snap, require_entry_sha=False)
    if snap.get("preset_id") != backup_insp.preset_id:
        raise RulesCtlError(
            "baseline_snapshot preset_id does not match backup managed block", EXIT_TAMPERED
        )
    if snap.get("sha256") != backup_insp.actual_sha:
        raise RulesCtlError(
            "baseline_snapshot sha256 does not match backup managed block", EXIT_TAMPERED
        )


def _stamp_target_baseline(record: dict[str, Any]) -> dict[str, Any]:
    stamped = copy.deepcopy(record)
    stamped["entry_sha256"] = compute_target_baseline_sha256(stamped)
    return stamped


def _make_unmanaged_baseline_snapshot(path: Path, raw_bytes: bytes) -> dict[str, Any]:
    """Valid unmanaged snapshot matching actual unmanaged file bytes."""
    return {
        "path": _format_path(path.resolve()),
        "existed_before": True,
        "existed_empty": len(raw_bytes) == 0,
        "preset_id": None,
        "sha256": None,
        "created_at": _utc_now(),
    }


def _make_imported_baseline_snapshot(path: Path, insp: BlockInspection) -> dict[str, Any]:
    """Consistent baseline snapshot synthesized from an actual on-disk managed block."""
    now = _utc_now()
    return _stamp_target_baseline(
        {
            "path": _format_path(path.resolve()),
            "existed_before": True,
            "existed_empty": False,
            "insert_prefix_sep": "",
            "insert_suffix_sep": "\n",
            "insert_prefix_eols": 0,
            "insert_suffix_eols": 1,
            "orig_prefix_sha256": None,
            "orig_prefix_lf_sha256": None,
            "preset_id": insp.preset_id,
            "sha256": insp.actual_sha,
            "created_at": now,
            "updated_at": now,
        }
    )


def _effective_active_baseline(
    baseline: dict[str, Any] | None, insp: BlockInspection
) -> dict[str, Any] | None:
    """D-14: Trust local active baseline ONLY when on-disk block matches tracked preset_id & sha256."""
    if (
        isinstance(baseline, dict)
        and insp.state == "installed"
        and baseline.get("preset_id") == insp.preset_id
        and baseline.get("sha256") == insp.actual_sha
    ):
        return baseline
    return None


def _select_backup_baseline_snapshot(
    path: Path,
    raw_bytes: bytes,
    insp: BlockInspection,
    existing_baseline: dict[str, Any] | None,
) -> dict[str, Any]:
    """R7-W01 & D-14: Backup snapshot matches actual on-disk bytes/block; stale cross-home baseline becomes conservative."""
    if insp.state == "absent":
        return _make_unmanaged_baseline_snapshot(path, raw_bytes)
    effective = _effective_active_baseline(existing_baseline, insp)
    if effective is not None:
        return copy.deepcopy(effective)
    return _make_imported_baseline_snapshot(path, insp)


class LedgerStore:
    def __init__(self, user_home: Path) -> None:
        self.user_home = user_home
        self.root = user_home / ".rules-manager"
        self.ledger_path = self.root / "ledger.json"
        self.backups_dir = self.root / "backups"
        self.lock_path = self.root / "rules.lock"

    def preflight_storage(
        self, *, require_writable: bool, check_ledger_delete_lock: bool = True
    ) -> None:
        """Verify entire .rules-manager directory chain has no symlinks/junctions and is writable."""
        _check_directory_chain_no_reparse(
            self.user_home,
            self.root,
            include_leaf_as_dir=True,
            check_writable=require_writable,
        )
        _check_directory_chain_no_reparse(
            self.user_home,
            self.backups_dir,
            include_leaf_as_dir=True,
            check_writable=require_writable,
        )

        if self.ledger_path.exists() or self.ledger_path.is_symlink():
            _check_not_symlink_or_hardlink(self.ledger_path)
            if require_writable:
                _check_file_writable(self.ledger_path, probe_delete_lock=check_ledger_delete_lock)

        if self.lock_path.exists() or self.lock_path.is_symlink():
            _check_not_symlink_or_hardlink(self.lock_path)
            if require_writable:
                _check_file_writable(self.lock_path, probe_delete_lock=False)

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        self.preflight_storage(require_writable=True, check_ledger_delete_lock=False)
        with _exclusive_file_lock(self.lock_path):
            yield

    def parse_ledger_bytes(
        self,
        raw_bytes: bytes,
        *,
        defer_snapshot_validation: bool = False,
        defer_target_validation: bool = False,
    ) -> dict[str, Any]:
        if not raw_bytes:
            return {"schema_version": 1, "targets": {}, "backup_history": {}}
        try:
            raw = raw_bytes.decode("utf-8")
            if not raw.strip():
                return {"schema_version": 1, "targets": {}, "backup_history": {}}
            data = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise RulesCtlError(f"Corrupt rules-manager ledger: {exc}", EXIT_ERROR) from exc

        if not isinstance(data, dict):
            raise RulesCtlError(
                "Corrupt rules-manager ledger: top-level JSON value must be an object",
                EXIT_ERROR,
            )
        sv = data.get("schema_version")
        if isinstance(sv, bool) or sv != 1:
            raise RulesCtlError(
                "Corrupt rules-manager ledger: unsupported or missing schema_version",
                EXIT_ERROR,
            )
        targets = data.get("targets")
        if targets is None:
            targets = {}
            data["targets"] = targets
        if not isinstance(targets, dict):
            raise RulesCtlError(
                "Corrupt rules-manager ledger: 'targets' must be an object",
                EXIT_ERROR,
            )
        for tkey, trec in targets.items():
            if not isinstance(tkey, str) or "\x00" in tkey:
                raise RulesCtlError(
                    "Corrupt rules-manager ledger: target key invalid", EXIT_ERROR
                )
            if not defer_target_validation:
                _validate_baseline_record(trec, f"targets[{tkey!r}]")
            elif not isinstance(trec, dict):
                raise RulesCtlError(
                    f"Corrupt rules-manager ledger: targets[{tkey!r}] must be an object",
                    EXIT_ERROR,
                )

        history = data.get("backup_history")
        if history is None:
            history = {}
            data["backup_history"] = history
        if not isinstance(history, dict):
            raise RulesCtlError(
                "Corrupt rules-manager ledger: 'backup_history' must be an object",
                EXIT_ERROR,
            )
        for hkey, entries in history.items():
            if not isinstance(hkey, str) or "\x00" in hkey or not isinstance(entries, list):
                raise RulesCtlError(
                    "Corrupt rules-manager ledger: 'backup_history' values must be lists",
                    EXIT_ERROR,
                )
            for idx, item in enumerate(entries):
                if not isinstance(item, dict):
                    raise RulesCtlError(
                        f"Corrupt rules-manager ledger: backup_history[{hkey!r}][{idx}] must be an object",
                        EXIT_ERROR,
                    )
                bp = item.get("backup_path")
                sha = item.get("sha256")
                if not isinstance(bp, str) or not bp.strip() or "\x00" in bp:
                    raise RulesCtlError(
                        f"Corrupt rules-manager ledger: backup_history[{hkey!r}][{idx}].backup_path invalid",
                        EXIT_ERROR,
                    )
                if not isinstance(sha, str) or not SHA256_HEX_RE.match(sha):
                    raise RulesCtlError(
                        f"Corrupt rules-manager ledger: backup_history[{hkey!r}][{idx}].sha256 invalid",
                        EXIT_ERROR,
                    )
                if not defer_snapshot_validation:
                    if "baseline_snapshot" in item and item["baseline_snapshot"] is not None:
                        _validate_baseline_record(
                            item["baseline_snapshot"],
                            f"backup_history[{hkey!r}][{idx}].baseline_snapshot",
                        )
        return data

    def load_with_snapshot(
        self,
        *,
        defer_snapshot_validation: bool = False,
        defer_target_validation: bool = False,
    ) -> tuple[dict[str, Any], bool, str | None]:
        """Load ledger after verifying no symlink/junction on .rules-manager; return (dict, existed, sha)."""
        _check_directory_chain_no_reparse(
            self.user_home, self.root, include_leaf_as_dir=True, check_writable=False
        )
        existed = _check_not_symlink_or_hardlink(self.ledger_path)
        if not existed:
            return {"schema_version": 1, "targets": {}, "backup_history": {}}, False, None
        try:
            raw_bytes = self.ledger_path.read_bytes()
        except OSError as exc:
            raise RulesCtlError(f"Failed to read rules-manager ledger: {exc}", EXIT_ERROR) from exc
        return (
            self.parse_ledger_bytes(
                raw_bytes,
                defer_snapshot_validation=defer_snapshot_validation,
                defer_target_validation=defer_target_validation,
            ),
            True,
            _sha256_bytes(raw_bytes),
        )

    def load(
        self,
        *,
        defer_snapshot_validation: bool = False,
        defer_target_validation: bool = False,
    ) -> dict[str, Any]:
        data, _existed, _sha = self.load_with_snapshot(
            defer_snapshot_validation=defer_snapshot_validation,
            defer_target_validation=defer_target_validation,
        )
        return data

    def save(
        self,
        data: dict[str, Any],
        *,
        expected_exists: bool | None = None,
        expected_sha256: str | None = None,
    ) -> None:
        """Persist ledger via temp-file + fsync + pre-replace SHA check + os.replace."""
        data["updated_at"] = _utc_now()
        encoded = (json.dumps(data, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode(
            "utf-8"
        )
        before_replace = None
        if expected_exists is not None:
            before_replace = lambda: _verify_disk_unchanged(
                self.ledger_path, expected_exists, expected_sha256
            )
        try:
            _atomic_write_bytes(self.ledger_path, encoded, before_replace=before_replace)
        except RulesCtlError:
            raise
        except OSError as exc:
            raise RulesCtlError(
                f"Failed to persist rules-manager ledger: {exc}", EXIT_ERROR
            ) from exc

    def create_backup(
        self,
        target: Path,
        reason: str,
        data: dict[str, Any],
        *,
        raw_bytes: bytes | None = None,
        override_baseline_snapshot: Any = ...,
    ) -> str | None:
        if raw_bytes is None:
            if not target.is_file():
                return None
            try:
                raw_bytes = target.read_bytes()
            except OSError as exc:
                raise RulesCtlError(
                    f"Failed to read target for backup {target}: {exc}", EXIT_ERROR
                ) from exc
        try:
            self.backups_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RulesCtlError(
                f"Failed to create backups directory {self.backups_dir}: {exc}", EXIT_ERROR
            ) from exc
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        full_sha = _sha256_bytes(raw_bytes)
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", target.name)
        backup_file = self.backups_dir / f"{stamp}-{full_sha[:8]}-{safe_name}.bak"
        try:
            _atomic_write_bytes(backup_file, raw_bytes)
        except OSError as exc:
            raise RulesCtlError(
                f"Failed to write backup file {backup_file}: {exc}", EXIT_ERROR
            ) from exc
        key = _canonical_key(target)
        if override_baseline_snapshot is ...:
            baseline_snapshot = copy.deepcopy(data["targets"].get(key))
        else:
            baseline_snapshot = copy.deepcopy(override_baseline_snapshot)
        target_path_str = _format_path(target.resolve())
        snap_sha = compute_backup_snapshot_sha256(
            target_path_str, full_sha, len(raw_bytes), baseline_snapshot
        )
        history = data["backup_history"].setdefault(key, [])
        entry = {
            "backup_path": _format_path(backup_file.resolve()),
            "target_path": target_path_str,
            "reason": reason,
            "size": len(raw_bytes),
            "sha256": full_sha,
            "baseline_snapshot": baseline_snapshot,
            "snapshot_sha256": snap_sha,
            "created_at": _utc_now(),
        }
        history.append(entry)
        return entry["backup_path"]


def resolve_user_home(user_home_arg: str | None) -> Path:
    if user_home_arg is not None:
        if not user_home_arg.strip():
            raise RulesCtlError("--user-home must not be empty", EXIT_USAGE)
        if "\x00" in user_home_arg:
            raise RulesCtlError("Invalid --user-home path: contains NUL byte", EXIT_USAGE)
        _reject_reparse_in_supplied_path(user_home_arg, "--user-home")
        try:
            return Path(user_home_arg).expanduser().resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            raise RulesCtlError("Invalid --user-home path", EXIT_USAGE) from exc
    try:
        raw_home = Path.home()
    except (OSError, RuntimeError) as exc:
        raise RulesCtlError(f"Cannot resolve default user home: {exc}", EXIT_ERROR) from exc
    # R7-W05: Inspect raw default Path.home() for symlink/junction BEFORE calling .resolve().
    _reject_reparse_in_supplied_path(str(raw_home), "default user home")
    try:
        return raw_home.resolve()
    except (OSError, RuntimeError) as exc:
        raise RulesCtlError(f"Cannot resolve default user home: {exc}", EXIT_ERROR) from exc


def parse_hosts(host_args: list[str] | None) -> list[str]:
    if host_args is None:
        return []
    hosts: list[str] = []
    for raw in host_args:
        for item in raw.split(","):
            name = item.strip().lower()
            if not name:
                continue
            if name not in VALID_HOSTS:
                raise RulesCtlError(
                    f"Unsupported host; expected one of {', '.join(VALID_HOSTS)}",
                    EXIT_USAGE,
                )
            if name not in hosts:
                hosts.append(name)
    if not hosts:
        raise RulesCtlError("--host must specify at least one valid host", EXIT_USAGE)
    return hosts


def host_rule_path(user_home: Path, host: str) -> Path:
    if host == "agy":
        return user_home / ".gemini" / "config" / "AGENTS.md"
    if host == "claude":
        return user_home / ".claude" / "CLAUDE.md"
    if host == "codex":
        return user_home / ".codex" / "AGENTS.md"
    raise RulesCtlError("Unsupported host", EXIT_USAGE)


def project_rule_paths(project_dir: Path, project_file: str) -> list[tuple[str, Path, Path]]:
    if project_file == "both":
        names = ("AGENTS.md", "CLAUDE.md")
    elif project_file in ("AGENTS.md", "CLAUDE.md"):
        names = (project_file,)
    else:
        raise RulesCtlError(
            "Unsupported --project-file; expected AGENTS.md, CLAUDE.md, or both",
            EXIT_USAGE,
        )
    return [(f"project:{name}", project_dir / name, project_dir) for name in names]


def resolve_targets(
    *,
    user_home: Path,
    host_args: list[str] | None,
    project_arg: str | None,
    project_file: str,
    allow_both: bool = False,
    default_all_hosts: bool = False,
    require_project_dir_exists: bool = False,
) -> tuple[str | None, list[tuple[str, Path, Path]]]:
    """Return (scope, [(label, target_path, anchor_dir), ...])."""
    hosts = parse_hosts(host_args)
    has_hosts = bool(hosts)
    has_project = project_arg is not None

    if has_project:
        assert project_arg is not None
        if not project_arg.strip():
            raise RulesCtlError("--project must not be empty", EXIT_USAGE)
        if "\x00" in project_arg:
            raise RulesCtlError("Invalid --project path: contains NUL byte", EXIT_USAGE)

    if not allow_both and has_hosts and has_project:
        raise RulesCtlError("Cannot specify both --host and --project", EXIT_USAGE)
    if not has_hosts and not has_project:
        if default_all_hosts:
            hosts = list(VALID_HOSTS)
            has_hosts = True
        else:
            raise RulesCtlError(
                "Specify either --host <agy,claude,codex> or --project <PATH>",
                EXIT_USAGE,
            )

    targets: list[tuple[str, Path, Path]] = []
    scope: str | None = None
    if has_hosts:
        scope = "global"
        for host in hosts:
            targets.append((host, host_rule_path(user_home, host), user_home))
    if has_project:
        assert project_arg is not None
        _reject_reparse_in_supplied_path(project_arg, "--project")
        try:
            proj_dir = Path(project_arg).expanduser().resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            raise RulesCtlError("Invalid --project path", EXIT_USAGE) from exc
        if require_project_dir_exists and not proj_dir.is_dir():
            raise RulesCtlError("Project directory does not exist", EXIT_USAGE)
        scope = "project" if not has_hosts else None
        targets.extend(project_rule_paths(proj_dir, project_file))
    return scope, targets


def _emit(
    as_json: bool, command: str, ok: bool, results: Any, errors: list[str] | None = None
) -> None:
    safe_errors = [_redact_error_text(e) for e in (errors or [])]
    if as_json:
        safe_results = _redact_json_value(results)
        envelope = {
            "schema_version": 1,
            "command": command,
            "ok": ok,
            "results": safe_results,
            "errors": safe_errors,
        }
        _safe_print(json.dumps(envelope, indent=2, ensure_ascii=True))
        return
    if safe_errors:
        for err in safe_errors:
            _safe_print(f"ERROR: {err}", file=sys.stderr)


def cmd_list(args: argparse.Namespace, presets: dict[str, Preset]) -> int:
    selected = [p for p in presets.values() if args.scope is None or p.scope == args.scope]
    rows = [
        {
            "id": p.preset_id,
            "scope": p.scope,
            "title": p.title,
            "token_estimate": p.token_estimate,
            "canary": p.canary,
            "summary": p.summary,
            "characteristics": list(p.characteristics),
        }
        for p in selected
    ]
    if args.json:
        _emit(True, "list", True, rows)
        return EXIT_OK

    for row in rows:
        _safe_print(
            f"- {row['id']} [{row['scope']}] (~{row['token_estimate']} tokens) - {row['title']}"
        )
        _safe_print(f"  Summary: {row['summary']}")
        for item in row["characteristics"]:
            _safe_print(f"  * {item}")
        _safe_print(f"  Canary: {row['canary']}")
    return EXIT_OK


def cmd_show(args: argparse.Namespace, presets: dict[str, Preset]) -> int:
    preset = presets.get(args.id)
    if preset is None:
        raise RulesCtlError("Unknown preset id", EXIT_USAGE)
    payload = {
        "id": preset.preset_id,
        "scope": preset.scope,
        "title": preset.title,
        "token_estimate": preset.token_estimate,
        "canary": preset.canary,
        "sha256": preset.sha256,
        "summary": preset.summary,
        "characteristics": list(preset.characteristics),
        "body": preset.body,
    }
    if args.json:
        _emit(True, "show", True, payload)
        return EXIT_OK

    _safe_print(f"# {preset.title} ({preset.preset_id})")
    _safe_print(
        f"Scope: {preset.scope} | Token estimate: ~{preset.token_estimate} | Canary: {preset.canary}"
    )
    _safe_print(f"Summary: {preset.summary}")
    _safe_print()
    _safe_print(preset.body)
    return EXIT_OK


def cmd_status(args: argparse.Namespace, _presets: dict[str, Preset]) -> int:
    user_home = resolve_user_home(args.user_home)
    store = LedgerStore(user_home)
    ledger = store.load()
    _, targets = resolve_targets(
        user_home=user_home,
        host_args=args.host,
        project_arg=args.project,
        project_file=args.project_file,
        allow_both=True,
        default_all_hosts=True,
    )

    rows: list[dict[str, Any]] = []
    any_tampered = False
    for label, path, anchor in targets:
        _check_directory_chain_no_reparse(
            anchor, path, include_leaf_as_dir=False, check_writable=False
        )
        key = _canonical_key(path)
        if path.is_dir():
            raise RulesCtlError(f"Target path is a directory, not a file: {path}", EXIT_ERROR)
        exists = path.is_file()
        size = path.stat().st_size if exists else 0
        if exists:
            try:
                text = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise RulesCtlError(f"Target file is not valid UTF-8: {path}", EXIT_ERROR) from exc
            insp = inspect_managed_block(text)
        else:
            insp = BlockInspection(state="absent", has_external_content=False)

        if insp.state == "tampered":
            any_tampered = True

        history = ledger.get("backup_history", {}).get(key, [])
        baseline = ledger.get("targets", {}).get(key)
        rows.append(
            {
                "target": label,
                "path": _format_path(path),
                "exists": exists,
                "size": size,
                "state": insp.state,
                "preset_id": insp.preset_id,
                "sha_valid": insp.state == "installed",
                "has_external_content": insp.has_external_content,
                "reason": insp.reason,
                "baseline_tracked": baseline is not None,
                "backup_count": len(history),
                "latest_backup": history[-1]["backup_path"] if history else None,
            }
        )

    exit_code = EXIT_TAMPERED if any_tampered else EXIT_OK
    errors = [f"{r['target']}: {r['reason']}" for r in rows if r["state"] == "tampered"]
    if args.json:
        _emit(True, "status", not any_tampered, rows, errors)
        return exit_code

    for r in rows:
        preset_desc = _redact_error_text(r["preset_id"]) if r["preset_id"] else "-"
        extra = f" ({_redact_error_text(r['reason'])})" if r["reason"] else ""
        _safe_print(
            f"[{r['target']}] state={r['state']} preset={preset_desc} "
            f"external={r['has_external_content']} backups={r['backup_count']} path={_redact_error_text(r['path'])}{extra}"
        )
    return exit_code


def _extract_remove_params(
    baseline: dict[str, Any] | None,
) -> tuple[str, int, int, str | None, str | None]:
    if not baseline:
        return "", 0, 1, None, None
    prefix_sep = str(baseline.get("insert_prefix_sep", ""))
    if "insert_prefix_eols" in baseline:
        prefix_eols = int(baseline["insert_prefix_eols"])
    else:
        prefix_eols = prefix_sep.count("\n")
    if "insert_suffix_eols" in baseline:
        suffix_eols = int(baseline["insert_suffix_eols"])
    else:
        suffix_sep = str(baseline.get("insert_suffix_sep", "\n"))
        suffix_eols = suffix_sep.count("\n") if suffix_sep else 0
    orig_raw_sha = baseline.get("orig_prefix_sha256")
    orig_lf_sha = baseline.get("orig_prefix_lf_sha256")
    return (
        prefix_sep,
        prefix_eols,
        suffix_eols,
        orig_raw_sha if isinstance(orig_raw_sha, str) else None,
        orig_lf_sha if isinstance(orig_lf_sha, str) else None,
    )


def _preflight_apply_targets(
    targets: list[tuple[str, Path, Path]], preset: Preset, ledger: dict[str, Any]
) -> tuple[
    list[
        tuple[
            str,
            Path,
            bool,
            bytes,
            str | None,
            str,
            str,
            BlockInspection,
            str,
            str,
            int,
            int,
            str | None,
            str | None,
        ]
    ],
    list[RulesCtlError],
]:
    plan = []
    errors: list[RulesCtlError] = []
    for label, path, anchor in targets:
        try:
            exists, raw_bytes, preflight_sha = _preflight_target_path(
                anchor, path, check_writable=False
            )
            try:
                existing_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RulesCtlError(
                    f"Target file is not valid UTF-8: {path}", EXIT_ERROR
                ) from exc
            key = _canonical_key(path)
            baseline = ledger.get("targets", {}).get(key)
            if baseline is not None:
                _validate_managed_baseline_semantics(key, baseline, require_entry_sha=True)
            (
                new_text,
                prior_insp,
                action,
                prefix_sep,
                suffix_sep,
                prefix_eols,
                suffix_eols,
                orig_prefix_sha,
                orig_prefix_lf_sha,
            ) = apply_block_to_text(existing_text, preset)
            if action != "unchanged":
                if exists:
                    lint_secrets(existing_text, path)
                _check_directory_chain_no_reparse(
                    anchor, path, include_leaf_as_dir=False, check_writable=True
                )
                if exists:
                    _check_file_writable(path, probe_delete_lock=True)
            plan.append(
                (
                    label,
                    path,
                    exists,
                    raw_bytes,
                    preflight_sha,
                    new_text,
                    action,
                    prior_insp,
                    prefix_sep,
                    suffix_sep,
                    prefix_eols,
                    suffix_eols,
                    orig_prefix_sha,
                    orig_prefix_lf_sha,
                )
            )
        except RulesCtlError as exc:
            errors.append(exc)
    return plan, errors


def cmd_apply(args: argparse.Namespace, presets: dict[str, Preset]) -> int:
    preset = presets.get(args.id)
    if preset is None:
        raise RulesCtlError("Unknown preset id", EXIT_USAGE)

    user_home = resolve_user_home(args.user_home)
    scope, targets = resolve_targets(
        user_home=user_home,
        host_args=args.host,
        project_arg=args.project,
        project_file=args.project_file,
        allow_both=False,
        default_all_hosts=False,
        require_project_dir_exists=True,
    )
    if scope != preset.scope:
        raise RulesCtlError(
            f"Preset scope ({preset.scope}) does not match target scope ({scope})",
            EXIT_USAGE,
        )

    store = LedgerStore(user_home)

    store.preflight_storage(
        require_writable=True,
        check_ledger_delete_lock=(args.dry_run or not store.lock_path.exists()),
    )
    pre_ledger = store.load(defer_target_validation=True)
    pre_plan, pre_errors = _preflight_apply_targets(targets, preset, pre_ledger)
    if pre_errors:
        code = _pick_error_code(pre_errors)
        _emit(args.json, "apply", False, None, [e.message for e in pre_errors])
        return code
    if args.dry_run:
        dry_results = [
            {
                "target": label,
                "path": _format_path(path),
                "preset_id": preset.preset_id,
                "action": f"dry-run:{action}",
                "backup_path": None,
            }
            for (label, path, _ex, _rb, _sha, _nt, action, *_rest) in pre_plan
        ]
        if args.json:
            _emit(True, "apply", True, dry_results)
        else:
            for r in dry_results:
                _safe_print(
                    f"[{r['target']}] {r['action']} preset={r['preset_id']} path={_redact_error_text(r['path'])}"
                )
        return EXIT_OK

    with store.lock():
        store.preflight_storage(require_writable=True, check_ledger_delete_lock=True)
        ledger, ledger_existed, ledger_sha = store.load_with_snapshot(
            defer_target_validation=True
        )
        plan, preflight_errors = _preflight_apply_targets(targets, preset, ledger)
        if preflight_errors:
            code = _pick_error_code(preflight_errors)
            _emit(args.json, "apply", False, None, [e.message for e in preflight_errors])
            return code

        working_ledger = copy.deepcopy(ledger)
        committed_targets: list[tuple[Path, bool, bytes, bytes | None]] = []
        created_backups: list[Path] = []
        results: list[dict[str, Any]] = []
        ledger_dirty = False
        try:
            for (
                label,
                path,
                existed,
                orig_bytes,
                preflight_sha,
                new_text,
                action,
                prior_insp,
                prefix_sep,
                suffix_sep,
                prefix_eols,
                suffix_eols,
                orig_prefix_sha,
                orig_prefix_lf_sha,
            ) in plan:
                key = _canonical_key(path)
                backup_path: str | None = None
                if action != "unchanged":
                    _verify_disk_unchanged(path, existed, preflight_sha)
                    existing_baseline = working_ledger["targets"].get(key)
                    if existed:
                        # R7-W01: Snapshot matches actual on-disk bytes/block even after cross-home switch.
                        snap_override = _select_backup_baseline_snapshot(
                            path, orig_bytes, prior_insp, existing_baseline
                        )
                        backup_path = store.create_backup(
                            path,
                            f"apply:{preset.preset_id}",
                            working_ledger,
                            raw_bytes=orig_bytes,
                            override_baseline_snapshot=snap_override,
                        )
                        if backup_path is not None:
                            created_backups.append(Path(backup_path))
                    new_bytes = new_text.encode("utf-8")
                    _commit_write_bytes(path, new_bytes, existed, preflight_sha)
                    committed_targets.append((path, existed, orig_bytes, new_bytes))
                    now = _utc_now()
                    if prior_insp.state == "absent":
                        rec = {
                            "path": _format_path(path.resolve()),
                            "existed_before": existed,
                            "existed_empty": existed and (len(orig_bytes) == 0),
                            "insert_prefix_sep": prefix_sep,
                            "insert_suffix_sep": suffix_sep,
                            "insert_prefix_eols": prefix_eols,
                            "insert_suffix_eols": suffix_eols,
                            "orig_prefix_sha256": orig_prefix_sha,
                            "orig_prefix_lf_sha256": orig_prefix_lf_sha,
                            "preset_id": preset.preset_id,
                            "sha256": preset.sha256,
                            "created_at": now,
                            "updated_at": now,
                        }
                    elif _effective_active_baseline(existing_baseline, prior_insp) is not None:
                        assert isinstance(existing_baseline, dict)
                        rec = copy.deepcopy(existing_baseline)
                        rec["preset_id"] = preset.preset_id
                        rec["sha256"] = preset.sha256
                        rec["updated_at"] = now
                    else:
                        rec = {
                            "path": _format_path(path.resolve()),
                            "existed_before": True,
                            "existed_empty": False,
                            "insert_prefix_sep": "",
                            "insert_suffix_sep": "\n",
                            "insert_prefix_eols": 0,
                            "insert_suffix_eols": 1,
                            "orig_prefix_sha256": None,
                            "orig_prefix_lf_sha256": None,
                            "preset_id": preset.preset_id,
                            "sha256": preset.sha256,
                            "created_at": now,
                            "updated_at": now,
                        }
                    working_ledger["targets"][key] = _stamp_target_baseline(rec)
                    ledger_dirty = True
                results.append(
                    {
                        "target": label,
                        "path": _format_path(path),
                        "preset_id": preset.preset_id,
                        "action": action,
                        "backup_path": backup_path,
                    }
                )
            if ledger_dirty:
                store.save(
                    working_ledger,
                    expected_exists=ledger_existed,
                    expected_sha256=ledger_sha,
                )
        except BaseException as exc:
            _raise_with_rollback(exc, committed_targets, created_backups)

    if args.json:
        _emit(True, "apply", True, results)
        return EXIT_OK

    for r in results:
        _safe_print(
            f"[{r['target']}] {r['action']} preset={r['preset_id']} path={_redact_error_text(r['path'])}"
        )
    return EXIT_OK


def _preflight_remove_targets(
    targets: list[tuple[str, Path, Path]], ledger: dict[str, Any]
) -> tuple[
    list[tuple[str, Path, bool, bytes, str | None, str, BlockInspection]],
    list[RulesCtlError],
]:
    plan = []
    errors: list[RulesCtlError] = []
    for label, path, anchor in targets:
        try:
            exists, raw_bytes, preflight_sha = _preflight_target_path(
                anchor, path, check_writable=False
            )
            if not exists:
                plan.append((label, path, False, b"", None, "", BlockInspection(state="absent")))
                continue
            try:
                existing_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RulesCtlError(
                    f"Target file is not valid UTF-8: {path}", EXIT_ERROR
                ) from exc
            key = _canonical_key(path)
            baseline = ledger.get("targets", {}).get(key)
            # R7-W02: Validate active ledger baseline integrity & separator bounds BEFORE trimming!
            if baseline is not None:
                _validate_managed_baseline_semantics(key, baseline, require_entry_sha=True)
            pre_insp = inspect_managed_block(existing_text)
            if pre_insp.state == "tampered":
                raise RulesCtlError(
                    f"Refusing to remove tampered managed block: {pre_insp.reason}",
                    EXIT_TAMPERED,
                )
            # D-14 (R8-W01): Never apply stale local baseline when on-disk block was replaced by another home!
            effective_baseline = _effective_active_baseline(baseline, pre_insp)
            prefix_sep, prefix_eols, suffix_eols, orig_raw_sha, orig_lf_sha = (
                _extract_remove_params(effective_baseline)
            )
            remaining_text, insp = remove_block_from_text(
                existing_text,
                insert_prefix_sep=prefix_sep,
                insert_prefix_eols=prefix_eols,
                insert_suffix_eols=suffix_eols,
                orig_prefix_sha256=orig_raw_sha,
                orig_prefix_lf_sha256=orig_lf_sha,
            )
            if insp.state != "absent":
                lint_secrets(existing_text, path)
                _check_directory_chain_no_reparse(
                    anchor, path, include_leaf_as_dir=False, check_writable=True
                )
                _check_file_writable(path, probe_delete_lock=True)
            plan.append((label, path, True, raw_bytes, preflight_sha, remaining_text, insp))
        except RulesCtlError as exc:
            errors.append(exc)
    return plan, errors


def _classify_remove_action(
    existed: bool, remaining_text: str, insp: BlockInspection, baseline: dict[str, Any] | None
) -> str:
    if not existed or insp.state == "absent":
        return "absent"
    if remaining_text == "":
        if baseline is not None and baseline.get("existed_before") is False:
            return "deleted_new_file"
        if baseline is not None and baseline.get("existed_empty") is True:
            return "restored_empty"
        return "cleared_to_empty"
    return "removed_block_preserved_external"


def cmd_remove(args: argparse.Namespace, _presets: dict[str, Preset]) -> int:
    user_home = resolve_user_home(args.user_home)
    _, targets = resolve_targets(
        user_home=user_home,
        host_args=args.host,
        project_arg=args.project,
        project_file=args.project_file,
        allow_both=False,
        default_all_hosts=False,
        require_project_dir_exists=False,
    )
    store = LedgerStore(user_home)

    store.preflight_storage(
        require_writable=True,
        check_ledger_delete_lock=(args.dry_run or not store.lock_path.exists()),
    )
    # Defer target semantic validation so tampered active baseline exits 4 (R7-W02)!
    pre_ledger = store.load(defer_target_validation=True)
    pre_plan, pre_errors = _preflight_remove_targets(targets, pre_ledger)
    if pre_errors:
        code = _pick_error_code(pre_errors)
        _emit(args.json, "remove", False, None, [e.message for e in pre_errors])
        return code
    if args.dry_run:
        dry_results = []
        for label, path, existed, _ob, _sha, rem_text, insp in pre_plan:
            baseline = pre_ledger.get("targets", {}).get(_canonical_key(path))
            effective_baseline = _effective_active_baseline(baseline, insp)
            action = _classify_remove_action(existed, rem_text, insp, effective_baseline)
            dry_results.append(
                {
                    "target": label,
                    "path": _format_path(path),
                    "removed_preset": insp.preset_id,
                    "action": f"dry-run:{action}",
                    "backup_path": None,
                }
            )
        if args.json:
            _emit(True, "remove", True, dry_results)
        else:
            for r in dry_results:
                _safe_print(
                    f"[{r['target']}] {r['action']} path={_redact_error_text(r['path'])}"
                )
        return EXIT_OK

    with store.lock():
        store.preflight_storage(require_writable=True, check_ledger_delete_lock=True)
        ledger, ledger_existed, ledger_sha = store.load_with_snapshot(
            defer_target_validation=True
        )
        plan, preflight_errors = _preflight_remove_targets(targets, ledger)
        if preflight_errors:
            code = _pick_error_code(preflight_errors)
            _emit(args.json, "remove", False, None, [e.message for e in preflight_errors])
            return code

        working_ledger = copy.deepcopy(ledger)
        committed_targets: list[tuple[Path, bool, bytes, bytes | None]] = []
        created_backups: list[Path] = []
        results: list[dict[str, Any]] = []
        ledger_dirty = False
        try:
            for label, path, existed, orig_bytes, preflight_sha, remaining_text, insp in plan:
                key = _canonical_key(path)
                baseline = working_ledger.get("targets", {}).get(key)
                effective_baseline = _effective_active_baseline(baseline, insp)
                backup_path: str | None = None
                action = _classify_remove_action(existed, remaining_text, insp, effective_baseline)

                if action == "absent":
                    if key in working_ledger["targets"]:
                        del working_ledger["targets"][key]
                        ledger_dirty = True
                else:
                    _verify_disk_unchanged(path, True, preflight_sha)
                    # R7-W01: Ensure backup snapshot always matches actual on-disk managed block!
                    rm_snap_override = _select_backup_baseline_snapshot(
                        path, orig_bytes, insp, baseline
                    )
                    backup_path = store.create_backup(
                        path,
                        "remove",
                        working_ledger,
                        raw_bytes=orig_bytes,
                        override_baseline_snapshot=rm_snap_override,
                    )
                    if backup_path is not None:
                        created_backups.append(Path(backup_path))
                    if action == "deleted_new_file":
                        _commit_unlink(path, preflight_sha)
                        committed_targets.append((path, True, orig_bytes, None))
                    else:
                        rem_bytes = remaining_text.encode("utf-8")
                        _commit_write_bytes(path, rem_bytes, True, preflight_sha)
                        committed_targets.append((path, True, orig_bytes, rem_bytes))
                    if key in working_ledger["targets"]:
                        del working_ledger["targets"][key]
                    ledger_dirty = True

                results.append(
                    {
                        "target": label,
                        "path": _format_path(path),
                        "removed_preset": insp.preset_id,
                        "action": action,
                        "backup_path": backup_path,
                    }
                )
            if ledger_dirty:
                store.save(
                    working_ledger,
                    expected_exists=ledger_existed,
                    expected_sha256=ledger_sha,
                )
        except BaseException as exc:
            _raise_with_rollback(exc, committed_targets, created_backups)

    if args.json:
        _emit(True, "remove", True, results)
        return EXIT_OK

    for r in results:
        _safe_print(f"[{r['target']}] {r['action']} path={_redact_error_text(r['path'])}")
    return EXIT_OK


def _preflight_restore_targets(
    targets: list[tuple[str, Path, Path]],
    ledger: dict[str, Any],
    backups_root: Path,
    backup_arg: str | None,
) -> tuple[
    list[tuple[str, Path, bool, bytes, str | None, Path, bytes, dict[str, Any], BlockInspection]],
    list[RulesCtlError],
]:
    if backup_arg is not None:
        if not backup_arg.strip():
            return [], [RulesCtlError("--backup must not be empty", EXIT_USAGE)]
        if "\x00" in backup_arg:
            return [], [RulesCtlError("Invalid --backup path: contains NUL byte", EXIT_USAGE)]
        try:
            _reject_reparse_in_supplied_path(backup_arg, "--backup")
        except RulesCtlError as exc:
            return [], [exc]

    plan = []
    errors: list[RulesCtlError] = []
    for label, path, anchor in targets:
        try:
            existed, current_bytes, current_sha = _preflight_target_path(
                anchor, path, check_writable=False
            )
            current_text: str | None = None
            if existed:
                try:
                    current_text = current_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise RulesCtlError(
                        f"Target file is not valid UTF-8: {path}", EXIT_ERROR
                    ) from exc
                current_insp = inspect_managed_block(current_text)
                if current_insp.state == "tampered":
                    raise RulesCtlError(
                        f"Refusing to restore over tampered managed block at {path}: {current_insp.reason}",
                        EXIT_TAMPERED,
                    )

            key = _canonical_key(path)
            # R8-W03: Validate active target ledger baseline BEFORE --dry-run or any pre-restore backup/write!
            active_baseline = ledger.get("targets", {}).get(key)
            if active_baseline is not None:
                _validate_managed_baseline_semantics(key, active_baseline, require_entry_sha=True)
            history = ledger.get("backup_history", {}).get(key, [])
            if backup_arg is not None:
                try:
                    backup_path = Path(backup_arg).expanduser().resolve()
                except (OSError, ValueError, RuntimeError) as exc:
                    raise RulesCtlError("Invalid --backup path", EXIT_USAGE) from exc
                if not backup_path.is_relative_to(backups_root):
                    raise RulesCtlError(
                        "Backup path must reside inside backups directory",
                        EXIT_USAGE,
                    )
                wanted_key = _canonical_key(backup_path)
                matched = []
                for e in history:
                    try:
                        ep = _canonical_key(Path(str(e.get("backup_path", ""))))
                    except (OSError, ValueError, RuntimeError):
                        continue
                    if ep == wanted_key:
                        matched.append(e)
                if not matched:
                    raise RulesCtlError(
                        f"Backup path is not recorded in ledger for {label}",
                        EXIT_USAGE,
                    )
                entry = matched[-1]
            else:
                if not history:
                    raise RulesCtlError(
                        f"No recorded backups found for {label} ({path})", EXIT_ERROR
                    )
                entry = history[-1]
                raw_bp = str(entry.get("backup_path", ""))
                if "\x00" in raw_bp:
                    raise RulesCtlError("Corrupt ledger backup_path contains NUL byte", EXIT_ERROR)
                # R7-W07: Check raw ledger-recorded backup path for symlinks/junctions BEFORE .resolve().
                _reject_reparse_in_supplied_path(raw_bp, "backup path")
                try:
                    backup_path = Path(raw_bp).resolve()
                except (OSError, ValueError, RuntimeError) as exc:
                    raise RulesCtlError(
                        "Invalid recorded backup path in ledger", EXIT_ERROR
                    ) from exc
                if not backup_path.is_relative_to(backups_root):
                    raise RulesCtlError(
                        "Recorded backup path escapes backups directory",
                        EXIT_ERROR,
                    )

            # R7-W07: Ancestor-junction check inside backups_root + hard-link/symlink check on backup file itself.
            _check_directory_chain_no_reparse(
                backups_root, backup_path, include_leaf_as_dir=False, check_writable=False
            )
            backup_exists = _check_not_symlink_or_hardlink(backup_path)
            if not backup_exists:
                raise RulesCtlError(f"Backup file does not exist: {backup_path}", EXIT_ERROR)

            try:
                backup_bytes = backup_path.read_bytes()
            except (OSError, ValueError) as exc:
                raise RulesCtlError(
                    f"Failed to read backup file {backup_path}: {exc}", EXIT_ERROR
                ) from exc

            expected_backup_sha = entry.get("sha256")
            actual_backup_sha = _sha256_bytes(backup_bytes)
            if not isinstance(expected_backup_sha, str) or actual_backup_sha != expected_backup_sha:
                raise RulesCtlError(
                    f"Backup file integrity verification failed (SHA-256 mismatch): {backup_path}",
                    EXIT_TAMPERED,
                )

            try:
                backup_text: str | None = backup_bytes.decode("utf-8")
            except UnicodeDecodeError:
                backup_text = None
                backup_insp = BlockInspection(
                    state="absent", has_external_content=bool(backup_bytes)
                )
            else:
                backup_insp = inspect_managed_block(backup_text)

            _validate_restore_baseline_consistency(
                key, entry, backup_bytes, backup_text, backup_insp
            )

            if existed and current_bytes != backup_bytes and current_text is not None:
                lint_secrets(current_text, path)

            _check_directory_chain_no_reparse(
                anchor, path, include_leaf_as_dir=False, check_writable=True
            )
            if existed:
                _check_file_writable(path, probe_delete_lock=True)

            plan.append(
                (
                    label,
                    path,
                    existed,
                    current_bytes,
                    current_sha,
                    backup_path,
                    backup_bytes,
                    entry,
                    backup_insp,
                )
            )
        except RulesCtlError as exc:
            errors.append(exc)
    return plan, errors


def cmd_restore(args: argparse.Namespace, _presets: dict[str, Preset]) -> int:
    user_home = resolve_user_home(args.user_home)
    _, targets = resolve_targets(
        user_home=user_home,
        host_args=args.host,
        project_arg=args.project,
        project_file=args.project_file,
        allow_both=False,
        default_all_hosts=False,
        require_project_dir_exists=False,
    )
    if args.backup is not None:
        if not args.backup.strip():
            raise RulesCtlError("--backup must not be empty", EXIT_USAGE)
        if len(targets) != 1:
            raise RulesCtlError("--backup can only be used with a single target", EXIT_USAGE)

    store = LedgerStore(user_home)

    store.preflight_storage(
        require_writable=True,
        check_ledger_delete_lock=(args.dry_run or not store.lock_path.exists()),
    )
    backups_root = store.backups_dir.resolve()
    pre_ledger = store.load(defer_snapshot_validation=True, defer_target_validation=True)
    pre_plan, pre_errors = _preflight_restore_targets(
        targets, pre_ledger, backups_root, args.backup
    )
    if pre_errors:
        code = _pick_error_code(pre_errors)
        _emit(args.json, "restore", False, None, [e.message for e in pre_errors])
        return code
    if args.dry_run:
        dry_results = [
            {
                "target": label,
                "path": _format_path(path),
                "backup_path": _format_path(backup_path),
                "pre_restore_backup": None,
                "bytes": len(backup_bytes),
                "action": "dry-run:restored",
            }
            for (label, path, _ex, _cb, _cs, backup_path, backup_bytes, _e, _bi) in pre_plan
        ]
        if args.json:
            _emit(True, "restore", True, dry_results)
        else:
            for r in dry_results:
                _safe_print(
                    f"[{r['target']}] {r['action']} ({r['bytes']} bytes) from {_redact_error_text(r['backup_path'])}"
                )
        return EXIT_OK

    with store.lock():
        store.preflight_storage(require_writable=True, check_ledger_delete_lock=True)
        ledger, ledger_existed, ledger_sha = store.load_with_snapshot(
            defer_snapshot_validation=True,
            defer_target_validation=True,
        )
        plan, preflight_errors = _preflight_restore_targets(
            targets, ledger, backups_root, args.backup
        )
        if preflight_errors:
            code = _pick_error_code(preflight_errors)
            _emit(args.json, "restore", False, None, [e.message for e in preflight_errors])
            return code

        working_ledger = copy.deepcopy(ledger)
        committed_targets: list[tuple[Path, bool, bytes, bytes | None]] = []
        created_backups: list[Path] = []
        results: list[dict[str, Any]] = []
        ledger_dirty = False
        try:
            for (
                label,
                path,
                existed,
                current_bytes,
                current_sha,
                backup_path,
                backup_bytes,
                entry,
                backup_insp,
            ) in plan:
                key = _canonical_key(path)
                safety_backup_path: str | None = None
                _verify_disk_unchanged(path, existed, current_sha)
                if existed and current_bytes != backup_bytes:
                    cur_insp = inspect_managed_block(current_bytes.decode("utf-8"))
                    pre_res_snap = _select_backup_baseline_snapshot(
                        path, current_bytes, cur_insp, working_ledger["targets"].get(key)
                    )
                    safety_backup_path = store.create_backup(
                        path,
                        "pre-restore",
                        working_ledger,
                        raw_bytes=current_bytes,
                        override_baseline_snapshot=pre_res_snap,
                    )
                    if safety_backup_path is not None:
                        created_backups.append(Path(safety_backup_path))
                    ledger_dirty = True
                _commit_write_bytes(path, backup_bytes, existed, current_sha)
                committed_targets.append((path, existed, current_bytes, backup_bytes))

                baseline_snap = entry.get("baseline_snapshot")
                if backup_insp.state == "installed" and isinstance(baseline_snap, dict):
                    restored_baseline = copy.deepcopy(baseline_snap)
                    restored_baseline["updated_at"] = _utc_now()
                    working_ledger["targets"][key] = _stamp_target_baseline(restored_baseline)
                    ledger_dirty = True
                else:
                    if key in working_ledger["targets"]:
                        del working_ledger["targets"][key]
                        ledger_dirty = True

                results.append(
                    {
                        "target": label,
                        "path": _format_path(path),
                        "backup_path": _format_path(backup_path),
                        "pre_restore_backup": safety_backup_path,
                        "bytes": len(backup_bytes),
                        "action": "restored",
                    }
                )
            if ledger_dirty:
                store.save(
                    working_ledger,
                    expected_exists=ledger_existed,
                    expected_sha256=ledger_sha,
                )
        except BaseException as exc:
            _raise_with_rollback(exc, committed_targets, created_backups)

    if args.json:
        _emit(True, "restore", True, results)
        return EXIT_OK

    for r in results:
        _safe_print(
            f"[{r['target']}] {r['action']} ({r['bytes']} bytes) from {_redact_error_text(r['backup_path'])}"
        )
    return EXIT_OK


def _add_common_options(parser: argparse.ArgumentParser, suppress_defaults: bool) -> None:
    default_home = argparse.SUPPRESS if suppress_defaults else None
    default_json = argparse.SUPPRESS if suppress_defaults else False
    parser.add_argument(
        "--user-home",
        dest="user_home",
        default=default_home,
        help="Override user home directory (for sandbox/testing)",
    )
    parser.add_argument(
        "--json",
        dest="json",
        action="store_true",
        default=default_json,
        help="Emit machine-readable JSON envelope",
    )


def build_parser(*, json_mode: bool = False) -> _StructuredArgumentParser:
    parser = _StructuredArgumentParser(
        prog="rulesctl.py",
        description="Manage curated global and project rule presets with tamper-checked managed blocks.",
        json_mode=json_mode,
        cmd_name="help",
    )
    _add_common_options(parser, suppress_defaults=False)

    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser(
        "list", help="List available rule presets", json_mode=json_mode, cmd_name="list"
    )
    p_list.add_argument("--scope", choices=VALID_SCOPES, default=None, help="Filter by scope")
    _add_common_options(p_list, suppress_defaults=True)

    p_show = sub.add_parser(
        "show",
        help="Display metadata and full markdown body for a preset",
        json_mode=json_mode,
        cmd_name="show",
    )
    p_show.add_argument("id", help="Preset identifier")
    _add_common_options(p_show, suppress_defaults=True)

    p_apply = sub.add_parser(
        "apply",
        help="Apply or switch a preset on target host(s) or project",
        json_mode=json_mode,
        cmd_name="apply",
    )
    p_apply.add_argument("id", help="Preset identifier")
    p_apply.add_argument("--host", action="append", help="Comma-separated hosts: agy,claude,codex")
    p_apply.add_argument("--project", default=None, help="Project directory path")
    p_apply.add_argument(
        "--project-file",
        choices=PROJECT_FILE_CHOICES,
        default="AGENTS.md",
        help="Project rule file(s) to target (default: AGENTS.md)",
    )
    p_apply.add_argument("--dry-run", action="store_true", help="Preview without writing files")
    _add_common_options(p_apply, suppress_defaults=True)

    p_status = sub.add_parser(
        "status",
        help="Inspect current managed block status and integrity",
        json_mode=json_mode,
        cmd_name="status",
    )
    p_status.add_argument("--host", action="append", help="Comma-separated hosts: agy,claude,codex")
    p_status.add_argument("--project", default=None, help="Project directory path")
    p_status.add_argument(
        "--project-file",
        choices=PROJECT_FILE_CHOICES,
        default="AGENTS.md",
        help="Project rule file(s) to inspect (default: AGENTS.md)",
    )
    _add_common_options(p_status, suppress_defaults=True)

    p_remove = sub.add_parser(
        "remove",
        help="Surgically remove managed block from target(s)",
        json_mode=json_mode,
        cmd_name="remove",
    )
    p_remove.add_argument("--host", action="append", help="Comma-separated hosts: agy,claude,codex")
    p_remove.add_argument("--project", default=None, help="Project directory path")
    p_remove.add_argument(
        "--project-file",
        choices=PROJECT_FILE_CHOICES,
        default="AGENTS.md",
        help="Project rule file(s) to target (default: AGENTS.md)",
    )
    p_remove.add_argument("--dry-run", action="store_true", help="Preview without writing files")
    _add_common_options(p_remove, suppress_defaults=True)

    p_restore = sub.add_parser(
        "restore",
        help="Restore target file from a verified pre-mutation backup",
        json_mode=json_mode,
        cmd_name="restore",
    )
    p_restore.add_argument(
        "--host", action="append", help="Comma-separated hosts: agy,claude,codex"
    )
    p_restore.add_argument("--project", default=None, help="Project directory path")
    p_restore.add_argument(
        "--project-file",
        choices=PROJECT_FILE_CHOICES,
        default="AGENTS.md",
        help="Project rule file(s) to restore (default: AGENTS.md)",
    )
    p_restore.add_argument(
        "--backup", default=None, help="Explicit backup file path inside backups/"
    )
    p_restore.add_argument("--dry-run", action="store_true", help="Preview without writing files")
    _add_common_options(p_restore, suppress_defaults=True)

    return parser


def _scan_argv_context(raw_argv: list[str]) -> tuple[bool, str]:
    """Detect --json and subcommand name safely even when a preceding option is missing its value."""
    wants_json = False
    command = "unknown"
    idx = 0
    while idx < len(raw_argv):
        tok = raw_argv[idx]
        if tok == "--":
            break
        if tok == "--json":
            wants_json = True
            idx += 1
            continue
        if tok in VALUE_FLAGS:
            if idx + 1 < len(raw_argv):
                nxt = raw_argv[idx + 1]
                if nxt not in KNOWN_FLAGS and not nxt.startswith("-"):
                    idx += 2
                    continue
            idx += 1
            continue
        if any(tok.startswith(flag + "=") for flag in VALUE_FLAGS):
            idx += 1
            continue
        if not tok.startswith("-") and command == "unknown" and tok in SUBCOMMANDS:
            command = tok
        idx += 1
    return wants_json, command


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    wants_json_hint, command_hint = _scan_argv_context(raw_argv)
    parser = build_parser(json_mode=wants_json_hint)

    try:
        args = parser.parse_args(raw_argv)
    except _HelpRequested as exc:
        _emit(True, exc.command, True, {"help": exc.help_text}, [])
        return EXIT_OK
    except _ArgParseError as exc:
        _emit(wants_json_hint, command_hint, False, None, [exc.message])
        return EXIT_USAGE
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE
        if code != 0 and wants_json_hint:
            _emit(True, command_hint, False, None, [f"Argument parsing aborted (code {code})"])
        return code

    command = getattr(args, "command", command_hint)
    as_json = bool(getattr(args, "json", False))

    try:
        presets = load_presets()
        handlers = {
            "list": cmd_list,
            "show": cmd_show,
            "apply": cmd_apply,
            "status": cmd_status,
            "remove": cmd_remove,
            "restore": cmd_restore,
        }
        return handlers[command](args, presets)
    except RulesCtlError as exc:
        _emit(as_json, command, False, None, [exc.message, *exc.extra_errors])
        return exc.exit_code
    except (OSError, ValueError, RuntimeError, RecursionError) as exc:
        _emit(as_json, command, False, None, [f"Runtime or I/O error: {exc}"])
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
