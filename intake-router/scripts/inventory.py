#!/usr/bin/env python3
"""Read-only inventory snapshot for intake-router (pure Python 3.11+ stdlib).

Collects ground-truth local inventory across a skills repo, a skill-hub repo,
rules-manager presets, and an optional mcp-tools directory without mutating any
files, git locks, or host configurations.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import posixpath
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

SCHEMA_VERSION = 1
MAX_SKILL_BYTES = 262_144
MAX_TOML_BYTES = 1_048_576
MAX_TEXT_LEN = 500
MAX_TAG_LEN = 64
MIN_SAFE_INT = -(2**63)
MAX_SAFE_INT = 2**63 - 1
GIT_TIMEOUT_SECONDS = 30

_BLOCK_SCALAR_RE = re.compile(r"^[|>](?:[+-]?[1-9]?|[1-9][+-])?(?:\s+#.*)?$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SCP_GIT_RE = re.compile(r"^(?:[^@/\s]+@)?([A-Za-z0-9._-]{2,}):(.+)$")
_EMBEDDED_URL_RE = re.compile(r"(?i)\b(?:https?|ssh|git|file)://[^\s'\"<>]+")
_COOKIE_HEADER_RE = re.compile(r"(?i)\b((?:set-)?cookie)\s*([:=])\s*([^\r\n]+)")
_SENSITIVE_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_.-]*(?:key|token|secret|password|passwd|pwd|cookie|session|auth|credential))\s*([:=])\s*(['\"]?)([^\s'\";,]{4,})\3"
)
_SECRET_TOKEN_PATTERNS = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{8,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
)
_GIT_ENV_STRIP = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
)


class InventoryError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


class _InventoryArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise InventoryError("invalid_args", message, exit_code=2)


def _redact_secret_literals(text: str) -> str:
    cleaned = _COOKIE_HEADER_RE.sub(r"\1\2[REDACTED]", text)
    cleaned = _SENSITIVE_ASSIGN_RE.sub(r"\1\2[REDACTED]", cleaned)
    for pat in _SECRET_TOKEN_PATTERNS:
        cleaned = pat.sub("[REDACTED]", cleaned)
    return cleaned


def _sanitize_url(value: str | None) -> str | None:
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    if "://" in raw:
        try:
            parts = urlsplit(raw)
            _ = parts.port
        except ValueError:
            return "[REDACTED_URL]"
        netloc = parts.netloc
        if "@" in netloc:
            netloc = netloc.rsplit("@", 1)[1]
        safe_path = _redact_secret_literals(unquote(parts.path))
        return urlunsplit((parts.scheme, netloc, safe_path, "", ""))
    if "@" in raw and ":" in raw and not _WIN_DRIVE_RE.match(raw):
        host_part, rest = raw.split(":", 1)
        if "@" in host_part:
            host_part = host_part.rsplit("@", 1)[1]
        return f"{host_part}:{_redact_secret_literals(rest)}"
    return _redact_secret_literals(raw)


def _sanitize_text(value: str | None, *, max_len: int = MAX_TEXT_LEN) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    cleaned = _EMBEDDED_URL_RE.sub(lambda m: _sanitize_url(m.group(0)) or "[REDACTED_URL]", value)
    cleaned = _redact_secret_literals(cleaned)
    if len(cleaned) > max_len:
        return cleaned[:max_len], True
    return cleaned, False


def _normalize_local_path_identity(raw_path: str) -> str | None:
    norm = raw_path.replace("\\", "/")
    if os.name == "nt" and norm.startswith("/") and len(norm) >= 3 and norm[2] == ":":
        norm = norm[1:]
    if _WIN_DRIVE_RE.match(norm):
        drive = norm[0].lower()
        rest = posixpath.normpath(norm[2:])
        if not rest.startswith("/"):
            rest = "/" + rest
        rest = rest.rstrip("/")
        return _redact_secret_literals(f"file://{drive}:{rest.lower()}")
    norm_posix = posixpath.normpath(norm).rstrip("/")
    if not norm_posix or norm_posix == ".":
        return None
    if os.name == "nt":
        norm_posix = norm_posix.lower()
    return _redact_secret_literals(f"file://{norm_posix}")


def _normalize_repo_identity(url: str | None) -> str | None:
    """Pure lexical repo-identity normalizer (zero filesystem resolution on untrusted URLs)."""
    if not url or not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw:
        return None
    if _WIN_DRIVE_RE.match(raw) or raw.startswith("/"):
        return _normalize_local_path_identity(raw)
    if "://" in raw:
        try:
            parts = urlsplit(raw)
            port_val = parts.port
        except ValueError:
            return None
        scheme = parts.scheme.lower()
        if scheme == "file":
            decoded = unquote(parts.path)
            ident = _normalize_local_path_identity(decoded)
            return _redact_secret_literals(ident) if ident else None
        host = (parts.hostname or "").lower()
        port = f":{port_val}" if port_val else ""
        path = unquote(parts.path).strip("/").replace("\\", "/")
        if path.lower().endswith(".git"):
            path = path[:-4]
        if not host or not path:
            return None
        return _redact_secret_literals(f"{host}{port}/{path.lower()}")
    m = _SCP_GIT_RE.match(raw)
    if m:
        host = m.group(1).lower()
        path = m.group(2).strip("/").replace("\\", "/")
        if path.lower().endswith(".git"):
            path = path[:-4]
        if host and path:
            return _redact_secret_literals(f"{host}/{path.lower()}")
    return None


def _normalize_subpath(raw: str | None) -> tuple[str | None, bool]:
    """Return (normalized_repo_relative_posix_path, valid)."""
    if raw is None:
        return None, True
    if not isinstance(raw, str):
        return None, False
    val = raw.strip().replace("\\", "/")
    if not val:
        return None, False
    if val.startswith("/") or re.match(r"^[A-Za-z]:", val):
        return None, False
    while val.startswith("./"):
        val = val[2:]
    val = val.rstrip("/")
    if not val or val == ".":
        return None, False
    parts = val.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None, False
    return "/".join(parts), True


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            if is_junction():
                return True
        except OSError:
            return True
    return False


def _resolve_within(root: Path, candidate: Path) -> tuple[Path | None, bool, str | None]:
    """Resolve candidate and verify it stays strictly within root without symlink/junction escape."""
    if _is_link_or_junction(candidate):
        return None, True, "symlink_or_junction"
    try:
        root_res = root.resolve(strict=True)
        cand_res = candidate.resolve(strict=True)
        if not cand_res.is_relative_to(root_res):
            return None, True, "escapes_root"
    except FileNotFoundError:
        return None, False, "not_found"
    except (OSError, ValueError) as exc:
        return None, False, str(exc)
    return cand_res, False, None


def _git_run(repo: Path, args: list[str]) -> tuple[int, str, str]:
    cmd = [
        "git",
        "-c",
        "core.quotepath=false",
        "--no-optional-locks",
        "-C",
        str(repo),
        *args,
    ]
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def _strip_repo_prefix(rel_path: str, prefix: str) -> str | None:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not prefix:
        return norm
    if norm == prefix:
        return ""
    if norm.startswith(prefix + "/"):
        return norm[len(prefix) + 1 :]
    return None


def _git_repo_state(repo: Path) -> dict[str, Any]:
    rc_top, top_out, top_err = _git_run(repo, ["rev-parse", "--show-toplevel"])
    if rc_top != 0 or not top_out.strip():
        is_not_repo = "not a git repository" in top_err.lower()
        err_msg = None
        if not is_not_repo:
            s_err, _ = _sanitize_text(top_err.strip() or f"git rev-parse failed (exit {rc_top})", max_len=240)
            err_msg = s_err
        return {
            "is_git": False,
            "incomplete": not is_not_repo,
            "head": None,
            "dirty": None,
            "prefix": "",
            "remote_identities": set(),
            "tracked_files": set(),
            "tracked_roots": set(),
            "dirty_files": set(),
            "dirty_roots": set(),
            "untracked_files": set(),
            "untracked_roots": set(),
            "deleted_files": set(),
            "dirty_entries": [],
            "warnings": [],
            "error": err_msg,
        }

    warnings: list[str] = []
    errors: list[str] = []
    if top_err.strip():
        warnings.extend(line.strip() for line in top_err.splitlines() if line.strip())

    try:
        top_path = Path(top_out.strip()).resolve()
        repo_resolved = repo.resolve()
        rel_to_top = repo_resolved.relative_to(top_path).as_posix()
    except (OSError, ValueError):
        rel_to_top = ""
    prefix = "" if rel_to_top in ("", ".") else rel_to_top.strip("/")

    rc_head, head_out, _ = _git_run(repo, ["rev-parse", "--short", "HEAD"])
    head = head_out.strip() if rc_head == 0 and head_out.strip() else None

    remote_identities: set[str] = set()
    rc_rem, rem_out, _ = _git_run(repo, ["config", "--get-regexp", r"^remote\..*\.url$"])
    if rc_rem == 0 and rem_out:
        for line in rem_out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                ident = _normalize_repo_identity(parts[1])
                if ident:
                    remote_identities.add(ident)

    rc_ls, ls_out, ls_err = _git_run(repo, ["ls-files", "-z", "--", "."])
    if ls_err.strip():
        warnings.extend(line.strip() for line in ls_err.splitlines() if line.strip())
    tracked_files: set[str] = set()
    tracked_roots: set[str] = set()
    if rc_ls != 0:
        errors.append(f"git ls-files failed (exit {rc_ls})")
    elif ls_out:
        for rel in ls_out.split("\0"):
            if not rel:
                continue
            norm = rel.replace("\\", "/")
            while norm.startswith("./"):
                norm = norm[2:]
            if not norm:
                continue
            tracked_files.add(norm)
            tracked_roots.add(norm.split("/", 1)[0])

    rc_st, st_out, st_err = _git_run(repo, ["status", "--porcelain=v1", "-z", "-uall", "--", "."])
    if st_err.strip():
        warnings.extend(line.strip() for line in st_err.splitlines() if line.strip())
    dirty_files: set[str] = set()
    dirty_roots: set[str] = set()
    untracked_files: set[str] = set()
    untracked_roots: set[str] = set()
    deleted_files: set[str] = set()
    dirty_entries: list[str] = []

    if rc_st != 0:
        errors.append(f"git status failed (exit {rc_st})")
    elif st_out:
        parts = st_out.split("\0")
        idx = 0
        while idx < len(parts):
            entry = parts[idx]
            idx += 1
            if not entry or len(entry) < 4:
                continue
            status = entry[:2]
            raw_path = entry[3:].rstrip("/")
            orig_path: str | None = None
            if status[0] in ("R", "C") or status[1] in ("R", "C"):
                if idx < len(parts):
                    orig_path = parts[idx].rstrip("/")
                    idx += 1

            paths_to_record: list[tuple[str, bool]] = [(raw_path, False)]
            if orig_path and (status[0] == "R" or status[1] == "R"):
                paths_to_record.append((orig_path, True))

            for candidate_raw, is_rename_src in paths_to_record:
                rel_path = _strip_repo_prefix(candidate_raw, prefix)
                if not rel_path:
                    continue
                root = rel_path.split("/", 1)[0]
                dirty_entries.append(rel_path)
                dirty_files.add(rel_path)
                dirty_roots.add(root)
                if status == "??" and not is_rename_src:
                    untracked_files.add(rel_path)
                    untracked_roots.add(root)
                if ("D" in status and not is_rename_src) or is_rename_src:
                    deleted_files.add(rel_path)

    incomplete = bool(errors or warnings)
    sanitized_warnings: list[str] = []
    for w in warnings:
        s, _ = _sanitize_text(w, max_len=240)
        if s:
            sanitized_warnings.append(s)

    if errors:
        dirty_val: bool | None = None
    elif dirty_entries:
        dirty_val = True
    elif incomplete:
        dirty_val = None
    else:
        dirty_val = False

    err_joined, _ = _sanitize_text("; ".join(errors), max_len=240) if errors else (None, False)
    return {
        "is_git": True,
        "incomplete": incomplete,
        "head": head,
        "dirty": dirty_val,
        "prefix": prefix,
        "remote_identities": remote_identities,
        "tracked_files": tracked_files,
        "tracked_roots": tracked_roots,
        "dirty_files": dirty_files,
        "dirty_roots": dirty_roots,
        "untracked_files": untracked_files,
        "untracked_roots": untracked_roots,
        "deleted_files": deleted_files,
        "dirty_entries": sorted(set(dirty_entries)),
        "warnings": sorted(set(sanitized_warnings)),
        "error": err_joined,
    }


def _strip_unquoted_yaml_comment(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        return ""
    if stripped[0] == '"':
        escaped = False
        for idx in range(1, len(stripped)):
            ch = stripped[idx]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                return stripped[: idx + 1]
        return stripped
    if stripped[0] == "'":
        idx = 1
        while idx < len(stripped):
            if stripped[idx] == "'":
                if idx + 1 < len(stripped) and stripped[idx + 1] == "'":
                    idx += 2
                    continue
                return stripped[: idx + 1]
            idx += 1
        return stripped
    # Unquoted scalar: strip comment beginning with whitespace + # or leading #
    for idx, ch in enumerate(stripped):
        if ch == "#" and (idx == 0 or stripped[idx - 1].isspace()):
            return stripped[:idx].rstrip()
    return stripped


def _unquote_yaml_scalar(value: str) -> str:
    val = _strip_unquoted_yaml_comment(value).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        inner = val[1:-1]
        if val[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        else:
            inner = inner.replace("''", "'")
        return inner
    return val


def _parse_skill_md(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_SKILL_BYTES + 1)
    except OSError as exc:
        err_clean, _ = _sanitize_text(str(exc), max_len=240)
        return {
            "frontmatter_name": None,
            "description": None,
            "description_truncated": False,
            "line_count": 0,
            "sha256": None,
            "has_bom": False,
            "has_crlf": False,
            "utf8_error": False,
            "binary_error": False,
            "file_truncated": False,
            "frontmatter_error": False,
            "read_error": err_clean,
        }

    file_truncated = len(raw) > MAX_SKILL_BYTES
    if file_truncated:
        raw = raw[:MAX_SKILL_BYTES]

    sha256 = None if file_truncated else hashlib.sha256(raw).hexdigest()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    body_bytes = raw[3:] if has_bom else raw
    has_crlf = b"\r\n" in body_bytes

    if b"\x00" in body_bytes:
        return {
            "frontmatter_name": None,
            "description": None,
            "description_truncated": False,
            "line_count": 0,
            "sha256": sha256,
            "has_bom": has_bom,
            "has_crlf": has_crlf,
            "utf8_error": False,
            "binary_error": True,
            "file_truncated": file_truncated,
            "frontmatter_error": True,
            "read_error": None,
        }

    try:
        text = body_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "frontmatter_name": None,
            "description": None,
            "description_truncated": False,
            "line_count": 0,
            "sha256": sha256,
            "has_bom": has_bom,
            "has_crlf": has_crlf,
            "utf8_error": True,
            "binary_error": False,
            "file_truncated": file_truncated,
            "frontmatter_error": True,
            "read_error": None,
        }

    lines = text.splitlines()
    fm: dict[str, str] = {}
    fm_error = False
    if lines and lines[0].rstrip() == "---":
        end_idx = None
        for i in range(1, len(lines)):
            if lines[i].rstrip() in ("---", "..."):
                end_idx = i
                break
        if end_idx is None:
            fm_error = True
        else:
            fm_lines = lines[1:end_idx]
            i = 0
            while i < len(fm_lines):
                line = fm_lines[i]
                if not line.strip() or line.lstrip().startswith("#"):
                    i += 1
                    continue
                if line[0].isspace():
                    fm_error = True
                    i += 1
                    continue
                if ":" in line:
                    key, rest = line.split(":", 1)
                    key = key.strip()
                    val = rest.strip()
                    if _BLOCK_SCALAR_RE.match(val):
                        is_literal = val.startswith("|")
                        block: list[str] = []
                        i += 1
                        while i < len(fm_lines) and (
                            not fm_lines[i].strip() or fm_lines[i][0].isspace()
                        ):
                            block.append(fm_lines[i])
                            i += 1
                        indents = [len(b) - len(b.lstrip(" ")) for b in block if b.strip()]
                        min_indent = min(indents) if indents else 0
                        dedented = [
                            (b[min_indent:] if len(b) >= min_indent else "") if b.strip() else ""
                            for b in block
                        ]
                        while dedented and dedented[-1] == "":
                            dedented.pop()
                        if is_literal:
                            fm[key] = "\n".join(dedented).strip()
                        else:
                            fm[key] = " ".join(part.strip() for part in dedented if part.strip()).strip()
                        continue

                    acc = [val]
                    i += 1
                    while i < len(fm_lines) and fm_lines[i].strip() and fm_lines[i][0].isspace():
                        acc.append(fm_lines[i].strip())
                        i += 1
                    combined = " ".join(part for part in acc if part).strip()
                    fm[key] = _unquote_yaml_scalar(combined)
                    continue
                fm_error = True
                i += 1

    raw_name = fm.get("name") or None
    raw_desc = fm.get("description") or None
    clean_name, _ = _sanitize_text(raw_name, max_len=128)
    clean_desc, desc_truncated = _sanitize_text(raw_desc, max_len=MAX_TEXT_LEN)

    return {
        "frontmatter_name": clean_name,
        "description": clean_desc,
        "description_truncated": desc_truncated,
        "line_count": len(lines),
        "sha256": sha256,
        "has_bom": has_bom,
        "has_crlf": has_crlf,
        "utf8_error": False,
        "binary_error": False,
        "file_truncated": file_truncated,
        "frontmatter_error": fm_error,
        "read_error": None,
    }


def _load_toml(path: Path, label: str) -> tuple[dict[str, Any], str]:
    try:
        if not path.is_file():
            raise InventoryError("missing_file", f"{label} not found: {path}")
        with path.open("rb") as fh:
            raw = fh.read(MAX_TOML_BYTES + 1)
    except InventoryError:
        raise
    except OSError as exc:
        raise InventoryError("read_error", f"Failed to read {label}: {exc}") from exc

    if len(raw) > MAX_TOML_BYTES:
        raise InventoryError("file_too_large", f"{label} exceeds {MAX_TOML_BYTES} bytes: {path}")

    sha256 = hashlib.sha256(raw).hexdigest()
    body = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
    try:
        data = tomllib.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError, ValueError) as exc:
        raise InventoryError("invalid_toml", f"Invalid TOML in {label} ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise InventoryError("invalid_toml", f"Expected TOML table in {label}: {path}")
    return data, sha256


def _expect_opt_str(value: Any, field: str, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InventoryError("invalid_toml", f"{label}: '{field}' must be a string")
    return value


def _expect_opt_bool(value: Any, field: str, label: str, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise InventoryError("invalid_toml", f"{label}: '{field}' must be a boolean")
    return value


def _expect_opt_int(value: Any, field: str, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise InventoryError("invalid_toml", f"{label}: '{field}' must be an integer")
    if value < MIN_SAFE_INT or value > MAX_SAFE_INT:
        raise InventoryError("invalid_toml", f"{label}: '{field}' integer out of supported 64-bit range")
    return value


def _expect_str_list(value: Any, field: str, label: str, *, max_item_len: int = MAX_TAG_LEN) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise InventoryError("invalid_toml", f"{label}: '{field}' must be a list of strings")
    sanitized: list[str] = []
    for item in value:
        s, _ = _sanitize_text(item, max_len=max_item_len)
        sanitized.append(s or "")
    return sanitized


def _scan_hub(hub_dir: Path) -> dict[str, Any]:
    catalog_path = hub_dir / "catalog.toml"
    res_catalog, escaped, res_err = _resolve_within(hub_dir, catalog_path)
    if escaped:
        raise InventoryError("invalid_path", f"catalog.toml escapes hub root or is a link: {catalog_path}")
    if res_catalog is None:
        if res_err == "not_found":
            raise InventoryError("missing_file", f"catalog.toml not found: {catalog_path}")
        raise InventoryError("read_error", f"Cannot access catalog.toml ({catalog_path}): {res_err}")

    data, catalog_sha256 = _load_toml(res_catalog, "catalog.toml")
    git_state = _git_repo_state(hub_dir)

    schema_version = _expect_opt_int(data.get("schema_version"), "schema_version", "catalog.toml")
    defaults = data.get("defaults")
    if defaults is None:
        defaults = {}
    if not isinstance(defaults, dict):
        raise InventoryError("invalid_toml", f"[defaults] must be a table in {res_catalog}")
    default_hosts = _expect_str_list(defaults.get("hosts"), "defaults.hosts", "catalog.toml")

    raw_caps = data.get("capabilities")
    if raw_caps is None:
        raw_caps = {}
    if not isinstance(raw_caps, dict):
        raise InventoryError("invalid_toml", f"[capabilities] must be a table in {res_catalog}")

    capabilities: list[dict[str, Any]] = []
    for cap_id in sorted(raw_caps.keys()):
        entry = raw_caps[cap_id]
        if not isinstance(entry, dict):
            raise InventoryError("invalid_toml", f"capabilities.{cap_id} must be a table")
        ctx = f"catalog.toml[capabilities.{cap_id}]"
        src = entry.get("source")
        if src is None:
            src = {}
        if not isinstance(src, dict):
            raise InventoryError("invalid_toml", f"{ctx}.source must be a table")

        raw_subpath = _expect_opt_str(src.get("subpath"), "source.subpath", ctx)
        norm_subpath, subpath_valid = _normalize_subpath(raw_subpath)
        raw_url = _expect_opt_str(src.get("url"), "source.url", ctx)
        desc, desc_trunc = _sanitize_text(_expect_opt_str(entry.get("description"), "description", ctx))
        cap_name, _ = _sanitize_text(cap_id, max_len=128)
        raw_skill_name = _expect_opt_str(src.get("skill_name"), "source.skill_name", ctx)
        clean_skill_name, _ = _sanitize_text(raw_skill_name, max_len=128)

        cap_type, _ = _sanitize_text(_expect_opt_str(entry.get("type"), "type", ctx), max_len=64)
        cap_trust, _ = _sanitize_text(_expect_opt_str(entry.get("trust"), "trust", ctx), max_len=64)
        src_kind, _ = _sanitize_text(_expect_opt_str(src.get("kind"), "source.kind", ctx), max_len=64)
        src_ref, _ = _sanitize_text(_expect_opt_str(src.get("ref"), "source.ref", ctx), max_len=128)
        src_commit, _ = _sanitize_text(_expect_opt_str(src.get("commit"), "source.commit", ctx), max_len=128)
        src_manifest, _ = _sanitize_text(_expect_opt_str(src.get("manifest"), "source.manifest", ctx), max_len=240)
        clean_subpath, _ = _sanitize_text(norm_subpath, max_len=240) if subpath_valid else (None, False)

        capabilities.append(
            {
                "id": cap_name or cap_id,
                "type": cap_type,
                "trust": cap_trust,
                "description": desc,
                "description_truncated": desc_trunc,
                "tags": _expect_str_list(entry.get("tags"), "tags", ctx),
                "default_bootstrap": _expect_opt_bool(
                    entry.get("default_bootstrap"), "default_bootstrap", ctx, default=False
                ),
                "source_kind": src_kind,
                "source_url": _sanitize_url(raw_url),
                "source_repo_identity": _normalize_repo_identity(raw_url),
                "source_ref": src_ref,
                "source_commit": src_commit,
                "source_subpath": clean_subpath,
                "source_subpath_valid": subpath_valid,
                "source_skill_name": clean_skill_name,
                "source_manifest": src_manifest,
            }
        )

    return {
        "dir": str(hub_dir),
        "catalog_path": str(res_catalog),
        "catalog_sha256": catalog_sha256,
        "schema_version": schema_version,
        "default_hosts": default_hosts,
        "git_head": git_state["head"],
        "git_dirty": git_state["dirty"],
        "git_incomplete": git_state["incomplete"],
        "git_warnings": git_state["warnings"],
        "git_error": git_state["error"],
        "capabilities": capabilities,
    }


def _scan_presets(skills_dir: Path) -> dict[str, Any] | None:
    presets_path = skills_dir / "rules-manager" / "presets" / "presets.toml"
    res_presets, escaped, res_err = _resolve_within(skills_dir, presets_path)
    if res_err == "not_found" and not escaped:
        return None
    if escaped or res_presets is None:
        err_clean, _ = _sanitize_text(res_err or "escaped_root", max_len=240)
        return {
            "path": str(presets_path),
            "presets_sha256": None,
            "schema_version": None,
            "incomplete": True,
            "error": err_clean,
            "global_count": 0,
            "project_count": 0,
            "items": [],
        }

    try:
        if not res_presets.is_file():
            return None
    except OSError as exc:
        err_clean, _ = _sanitize_text(str(exc), max_len=240)
        return {
            "path": str(res_presets),
            "presets_sha256": None,
            "schema_version": None,
            "incomplete": True,
            "error": err_clean,
            "global_count": 0,
            "project_count": 0,
            "items": [],
        }

    data, presets_sha256 = _load_toml(res_presets, "presets.toml")
    schema_version = _expect_opt_int(data.get("schema_version"), "schema_version", "presets.toml")
    raw_presets = data.get("presets")
    if raw_presets is None:
        raw_presets = {}
    if not isinstance(raw_presets, dict):
        raise InventoryError("invalid_toml", f"[presets] must be a table in {res_presets}")

    items: list[dict[str, Any]] = []
    global_count = 0
    project_count = 0
    incomplete = False
    presets_dir = res_presets.parent
    for preset_id in sorted(raw_presets.keys()):
        entry = raw_presets[preset_id]
        if not isinstance(entry, dict):
            raise InventoryError("invalid_toml", f"presets.{preset_id} must be a table")
        ctx = f"presets.toml[presets.{preset_id}]"
        scope = _expect_opt_str(entry.get("scope"), "scope", ctx)
        if scope == "global":
            global_count += 1
        elif scope == "project":
            project_count += 1
        rel_file = _expect_opt_str(entry.get("file"), "file", ctx)
        file_exists: bool | None = False
        file_escaped = False
        file_error: str | None = None
        if rel_file:
            norm_rel, rel_valid = _normalize_subpath(rel_file)
            if not rel_valid or norm_rel is None:
                file_escaped = True
            else:
                target = presets_dir / norm_rel
                res_target, esc, t_err = _resolve_within(presets_dir, target)
                if esc:
                    file_escaped = True
                    incomplete = True
                elif res_target is None:
                    if t_err != "not_found":
                        file_exists = None
                        file_error, _ = _sanitize_text(t_err, max_len=240)
                        incomplete = True
                else:
                    try:
                        file_exists = res_target.is_file()
                    except OSError as exc:
                        file_exists = None
                        file_error, _ = _sanitize_text(str(exc), max_len=240)
                        incomplete = True

        title, _ = _sanitize_text(_expect_opt_str(entry.get("title"), "title", ctx), max_len=128)
        summary, summary_trunc = _sanitize_text(_expect_opt_str(entry.get("summary"), "summary", ctx))
        canary, _ = _sanitize_text(_expect_opt_str(entry.get("canary"), "canary", ctx), max_len=128)
        clean_preset_id, _ = _sanitize_text(preset_id, max_len=128)
        clean_scope, _ = _sanitize_text(scope, max_len=64)
        clean_rel_file, _ = _sanitize_text(rel_file, max_len=240)
        items.append(
            {
                "id": clean_preset_id or preset_id,
                "scope": clean_scope,
                "title": title,
                "file": clean_rel_file,
                "file_exists": file_exists,
                "file_escaped": file_escaped,
                "file_error": file_error,
                "token_estimate": _expect_opt_int(entry.get("token_estimate"), "token_estimate", ctx),
                "canary": canary,
                "summary": summary,
                "summary_truncated": summary_trunc,
            }
        )

    return {
        "path": str(res_presets),
        "presets_sha256": presets_sha256,
        "schema_version": schema_version,
        "incomplete": incomplete,
        "error": None,
        "global_count": global_count,
        "project_count": project_count,
        "items": items,
    }


def _match_catalog_ids(
    repo_rel_path: str,
    frontmatter_name: str | None,
    remote_identities: set[str],
    capabilities: list[dict[str, Any]] | None,
) -> tuple[bool | None, list[str], bool]:
    """Return (in_catalog, matched_ids, skill_name_mismatch).

    Matches only when repo identity, normalized subpath, AND effective skill name
    (source.skill_name or capability id) all match.
    """
    if capabilities is None or not remote_identities:
        return None, [], False

    matched: list[str] = []
    mismatch = False
    path_matched_any = False
    for cap in capabilities:
        if cap.get("type") != "skill":
            continue
        if not cap.get("source_subpath_valid"):
            continue
        repo_id = cap.get("source_repo_identity")
        subpath = cap.get("source_subpath")
        if not repo_id or repo_id not in remote_identities:
            continue
        if subpath is None or subpath != repo_rel_path:
            continue
        path_matched_any = True
        expected_name = cap.get("source_skill_name") or cap.get("id")
        if not frontmatter_name:
            mismatch = True
            continue
        if expected_name != frontmatter_name:
            mismatch = True
            continue
        matched.append(cap["id"])
    matched_sorted = sorted(set(matched))
    if path_matched_any and not frontmatter_name:
        return None, [], True
    return bool(matched_sorted), matched_sorted, mismatch


def _probe_is_dir(path: Path) -> tuple[bool | None, str | None]:
    try:
        return path.is_dir(), None
    except OSError as exc:
        s, _ = _sanitize_text(str(exc), max_len=240)
        return None, (s or type(exc).__name__)


def _scan_skills(skills_dir: Path, capabilities: list[dict[str, Any]] | None) -> dict[str, Any]:
    git_state = _git_repo_state(skills_dir)
    skill_items: list[dict[str, Any]] = []
    non_skill_subdirs: list[str] = []
    skipped_entries: list[dict[str, str]] = []
    skill_dir_names: set[str] = set()
    incomplete = bool(git_state["incomplete"])

    try:
        entries = sorted(skills_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        raise InventoryError("read_error", f"Failed to list skills dir {skills_dir}: {exc}") from exc

    prefix = git_state["prefix"]
    remote_identities = git_state["remote_identities"]

    for child in entries:
        if child.name.startswith("."):
            continue

        resolved_child, escaped, err = _resolve_within(skills_dir, child)
        if escaped or resolved_child is None:
            incomplete = True
            reason, _ = _sanitize_text(err or "escaped_root", max_len=240)
            skipped_entries.append({"name": child.name, "reason": reason or "unreadable"})
            continue

        is_dir_val, dir_err = _probe_is_dir(resolved_child)
        if dir_err is not None:
            incomplete = True
            skipped_entries.append({"name": child.name, "reason": dir_err})
            continue
        if not is_dir_val:
            continue

        skill_md = resolved_child / "SKILL.md"
        res_skill_md, md_escaped, md_err = _resolve_within(resolved_child, skill_md)
        if md_err == "not_found" and not md_escaped:
            non_skill_subdirs.append(child.name)
            continue
        if md_escaped or res_skill_md is None:
            incomplete = True
            reason, _ = _sanitize_text(md_err or "escaped_root", max_len=240)
            skipped_entries.append({"name": f"{child.name}/SKILL.md", "reason": reason or "unreadable"})
            continue

        try:
            if not res_skill_md.is_file():
                non_skill_subdirs.append(child.name)
                continue
        except OSError as exc:
            incomplete = True
            reason, _ = _sanitize_text(str(exc), max_len=240)
            skipped_entries.append({"name": f"{child.name}/SKILL.md", "reason": reason or "unreadable"})
            continue

        skill_dir_names.add(child.name)
        meta = _parse_skill_md(res_skill_md)
        if meta["read_error"] is not None:
            incomplete = True

        skill_md_rel = f"{child.name}/SKILL.md"
        if not git_state["is_git"] or git_state["error"] is not None:
            item_git_state = "unknown"
        elif skill_md_rel in git_state["tracked_files"]:
            if child.name in git_state["dirty_roots"]:
                item_git_state = "tracked_modified"
            elif git_state["incomplete"]:
                item_git_state = "tracked_unverified"
            else:
                item_git_state = "tracked_clean"
        elif skill_md_rel in git_state["untracked_files"]:
            item_git_state = "untracked"
        elif git_state["incomplete"]:
            item_git_state = "unknown"
        else:
            item_git_state = "ignored_or_untracked"

        repo_rel_path = f"{prefix}/{child.name}" if prefix else child.name
        in_catalog, catalog_ids, name_mismatch = _match_catalog_ids(
            repo_rel_path,
            meta["frontmatter_name"],
            remote_identities,
            capabilities,
        )

        has_scripts, e1 = _probe_is_dir(resolved_child / "scripts")
        has_refs, e2 = _probe_is_dir(resolved_child / "references")
        has_tests, e3 = _probe_is_dir(resolved_child / "tests")
        if e1 is not None or e2 is not None or e3 is not None:
            incomplete = True

        skill_items.append(
            {
                "dir_name": child.name,
                "repo_rel_path": repo_rel_path,
                "path": str(resolved_child),
                "frontmatter_name": meta["frontmatter_name"],
                "description": meta["description"],
                "description_truncated": meta["description_truncated"],
                "line_count": meta["line_count"],
                "skill_md_sha256": meta["sha256"],
                "has_bom": meta["has_bom"],
                "has_crlf": meta["has_crlf"],
                "utf8_error": meta["utf8_error"],
                "binary_error": meta["binary_error"],
                "file_truncated": meta["file_truncated"],
                "frontmatter_error": meta["frontmatter_error"],
                "read_error": meta["read_error"],
                "has_scripts": has_scripts,
                "has_references": has_refs,
                "has_tests": has_tests,
                "git_state": item_git_state,
                "in_catalog": in_catalog,
                "catalog_ids": catalog_ids,
                "skill_name_mismatch": name_mismatch,
            }
        )

    deleted_skill_dirs = sorted(
        rel.split("/", 1)[0]
        for rel in git_state["deleted_files"]
        if rel.endswith("/SKILL.md") and rel.count("/") == 1 and rel.split("/", 1)[0] not in skill_dir_names
    )
    deleted_set = set(deleted_skill_dirs)
    dirty_outside_skills = sorted(
        root
        for root in git_state["dirty_roots"]
        if root not in skill_dir_names and root not in deleted_set
    )

    unregistered: list[str] | None
    if capabilities is None or not remote_identities:
        unregistered = None
    else:
        unregistered = [item["dir_name"] for item in skill_items if item["in_catalog"] is False]

    return {
        "dir": str(skills_dir),
        "git_head": git_state["head"],
        "git_dirty": git_state["dirty"],
        "git_incomplete": git_state["incomplete"],
        "git_warnings": git_state["warnings"],
        "git_error": git_state["error"],
        "remote_identities": sorted(remote_identities),
        "catalog_match_verified": bool(capabilities is not None and remote_identities),
        "incomplete": incomplete,
        "skipped_entries": skipped_entries,
        "deleted_skill_dirs": deleted_skill_dirs,
        "dirty_outside_skills": dirty_outside_skills,
        "count": len(skill_items),
        "items": skill_items,
        "unregistered_local_skills": unregistered,
        "non_skill_subdirs": sorted(non_skill_subdirs),
    }


def _scan_mcp_dir(mcp_dir: Path) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    incomplete = False
    try:
        entries = sorted(mcp_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        raise InventoryError("read_error", f"Failed to list mcp dir {mcp_dir}: {exc}") from exc

    for child in entries:
        if child.name.startswith("."):
            continue
        res_child, escaped, err = _resolve_within(mcp_dir, child)
        if escaped or res_child is None:
            incomplete = True
            reason, _ = _sanitize_text(err or "escaped_root", max_len=240)
            skipped.append({"name": child.name, "reason": reason or "unreadable"})
            continue
        is_dir_val, dir_err = _probe_is_dir(res_child)
        if dir_err is not None:
            incomplete = True
            skipped.append({"name": child.name, "reason": dir_err})
            continue
        if not is_dir_val:
            continue
        try:
            has_manifest: bool | None = (res_child / "skill-bundle.toml").is_file()
            has_readme: bool | None = (res_child / "README.md").is_file()
        except OSError:
            has_manifest = None
            has_readme = None
            incomplete = True
        items.append(
            {
                "name": child.name,
                "path": str(res_child),
                "has_bundle_manifest": has_manifest,
                "has_readme": has_readme,
            }
        )
    return {
        "dir": str(mcp_dir),
        "count": len(items),
        "incomplete": incomplete,
        "skipped_entries": skipped,
        "items": items,
    }


def _validate_dir(raw: str | None, flag: str) -> Path | None:
    if raw is None:
        return None
    try:
        path = Path(raw).expanduser().resolve()
        exists = path.exists()
        is_dir = path.is_dir() if exists else False
    except (OSError, ValueError) as exc:
        raise InventoryError("invalid_path", f"{flag} cannot be resolved ({raw}): {exc}") from exc
    if not exists:
        raise InventoryError("missing_path", f"{flag} does not exist: {path}")
    if not is_dir:
        raise InventoryError("not_a_directory", f"{flag} is not a directory: {path}")
    return path


def _reject_nonfinite(obj: Any) -> None:
    if isinstance(obj, float) and not math.isfinite(obj):
        raise InventoryError("invalid_toml", "Non-finite numeric value encountered in metadata")
    if isinstance(obj, dict):
        for v in obj.values():
            _reject_nonfinite(v)
    elif isinstance(obj, list):
        for v in obj:
            _reject_nonfinite(v)


def build_inventory(
    skills_dir: Path | None,
    hub_dir: Path | None,
    mcp_dir: Path | None,
) -> dict[str, Any]:
    if skills_dir is None and hub_dir is None and mcp_dir is None:
        raise InventoryError(
            "invalid_args",
            "Provide at least one of --skills-dir, --hub-dir, or --mcp-dir.",
        )

    hub = _scan_hub(hub_dir) if hub_dir is not None else None
    capabilities = hub["capabilities"] if hub is not None else None
    skills = _scan_skills(skills_dir, capabilities) if skills_dir is not None else None
    presets = _scan_presets(skills_dir) if skills_dir is not None else None
    mcp = _scan_mcp_dir(mcp_dir) if mcp_dir is not None else None

    payload = {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "hub": hub,
        "skills": skills,
        "rules_presets": presets,
        "mcp_tools": mcp,
    }
    _reject_nonfinite(payload)
    return payload


def _format_text(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    hub = payload.get("hub")
    if hub:
        caps = hub["capabilities"]
        lines.append(
            f"Hub: {hub['dir']} (head={hub['git_head']}, dirty={hub['git_dirty']}, "
            f"capabilities={len(caps)})"
        )
        for cap in caps:
            lines.append(
                f"  - {cap['id']} [{cap['type']}/{cap['trust']}] "
                f"bootstrap={cap['default_bootstrap']} subpath={cap['source_subpath']}"
            )
    skills = payload.get("skills")
    if skills:
        lines.append(
            f"Skills: {skills['dir']} (head={skills['git_head']}, dirty={skills['git_dirty']}, "
            f"count={skills['count']}, incomplete={skills['incomplete']})"
        )
        for item in skills["items"]:
            lines.append(
                f"  - {item['dir_name']} (name={item['frontmatter_name']}, "
                f"lines={item['line_count']}, git={item['git_state']}, "
                f"in_catalog={item['in_catalog']})"
            )
        if skills["deleted_skill_dirs"]:
            lines.append(f"  [!] Deleted skill dirs: {', '.join(skills['deleted_skill_dirs'])}")
        if skills["dirty_outside_skills"]:
            lines.append(
                f"  [!] Dirty entries outside skill dirs: {', '.join(skills['dirty_outside_skills'])}"
            )
        if skills["git_warnings"]:
            lines.append(f"  [!] Git warnings: {len(skills['git_warnings'])}")
    presets = payload.get("rules_presets")
    if presets:
        lines.append(
            f"Rules presets: global={presets['global_count']}, project={presets['project_count']}"
        )
        for p in presets["items"]:
            lines.append(
                f"  - {p['id']} [{p['scope']}] ~{p['token_estimate']} tok "
                f"(file_exists={p['file_exists']})"
            )
    mcp = payload.get("mcp_tools")
    if mcp:
        lines.append(f"MCP tools: {mcp['dir']} (count={mcp['count']})")
        for m in mcp["items"]:
            lines.append(f"  - {m['name']} (manifest={m['has_bundle_manifest']})")
    return "\n".join(lines)


def _emit_json(obj: dict[str, Any]) -> None:
    text = json.dumps(obj, indent=2, ensure_ascii=True, allow_nan=False)
    print(text)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv

    parser = _InventoryArgumentParser(
        description="Read-only ground-truth inventory for intake-router."
    )
    parser.add_argument("--skills-dir", help="Path to local skills repository")
    parser.add_argument("--hub-dir", help="Path to local skill-hub repository")
    parser.add_argument("--mcp-dir", help="Optional path to local mcp-tools directory")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output")

    try:
        args = parser.parse_args(raw_argv)
        want_json = bool(args.json)
        skills_dir = _validate_dir(args.skills_dir, "--skills-dir")
        hub_dir = _validate_dir(args.hub_dir, "--hub-dir")
        mcp_dir = _validate_dir(args.mcp_dir, "--mcp-dir")
        payload = build_inventory(skills_dir, hub_dir, mcp_dir)
        if want_json:
            _emit_json(payload)
        else:
            text = _format_text(payload)
            try:
                print(text)
            except UnicodeEncodeError:
                enc = sys.stdout.encoding or "utf-8"
                print(text.encode(enc, errors="replace").decode(enc))
        return 0
    except InventoryError as exc:
        msg, _ = _sanitize_text(exc.message, max_len=400)
        if want_json:
            _emit_json(
                {
                    "ok": False,
                    "schema_version": SCHEMA_VERSION,
                    "error": {"code": exc.code, "message": msg or exc.code},
                }
            )
        else:
            print(f"error[{exc.code}]: {msg or exc.code}", file=sys.stderr)
        return exc.exit_code
    except Exception as exc:  # pragma: no cover - defensive envelope
        msg, _ = _sanitize_text(str(exc), max_len=400)
        if want_json:
            _emit_json(
                {
                    "ok": False,
                    "schema_version": SCHEMA_VERSION,
                    "error": {"code": "internal_error", "message": msg or "internal_error"},
                }
            )
        else:
            print(f"error[internal_error]: {msg or 'internal_error'}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
