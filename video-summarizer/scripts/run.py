"""Pure-stdlib isolated launcher for video-summarizer.

Safe to invoke with ``python3 -I -B scripts/run.py ...`` from any working directory.
Never falls back to system Python, never mutates skill-hub revisions, and never runs uv.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import subprocess
import sys
import tempfile
import tomllib

SKILL_NAME = "video-summarizer"
_EXPECTED_RECEIPT_SCHEMA = 1
_EXPECTED_LEDGER_SCHEMA = 1
_EXPECTED_RUNTIME_KIND = "python-uv"
_RECOGNIZED_HOSTS = frozenset({"agy", "claude", "codex"})
_TEMP_ENV_VARS = ("TMPDIR", "TEMP", "TMP")
_EXPECTED_VENV_REL = ".runtime/venv"
_EXPECTED_PYTHON_REL = (
    f"{_EXPECTED_VENV_REL}/Scripts/python.exe"
    if os.name == "nt"
    else f"{_EXPECTED_VENV_REL}/bin/python"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RESERVED_WIN_RE = re.compile(r"(?i)^(?:con|nul|prn|aux|com[1-9]|lpt[1-9])(?:\..*)?$")
_FETCH_VALUE_OPTIONS = (
    "--cookies",
    "--cookies-from-browser",
    "--proxy",
    "--site",
    "--lang",
    "--audio-bitrate",
)
_STRIPPED_ENV_VARS = frozenset(
    {
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "VIRTUAL_ENV",
    }
)
_HUB_RECOVERY_HINT = (
    f"run 'shub doctor --unit {SKILL_NAME}', "
    f"'shub update {SKILL_NAME}' (installed unit), or "
    f"'shub install {SKILL_NAME} --dev <path> --build' (dev install)"
)


def _configure_stderr() -> None:
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


@dataclass(frozen=True)
class _HubLayout:
    is_hub: bool
    rev_root: Path | None = None
    revisions_root: Path | None = None
    hub_root: Path | None = None
    installed_root: Path | None = None
    unit: str | None = None
    rev_id: str | None = None
    error: str | None = None


def _norm_name(name: str) -> str:
    return name.casefold() if os.name == "nt" else name


def _name_eq(actual: str, expected: str) -> bool:
    return _norm_name(actual) == _norm_name(expected)


def _hub_layout(skill_dir: Path) -> _HubLayout:
    skill_root = skill_dir.resolve(strict=False)
    if (
        not _name_eq(skill_root.name, "skill")
        or len(skill_root.parents) < 2
        or not _name_eq(skill_root.parents[1].name, "revisions")
    ):
        return _HubLayout(is_hub=False)

    rev_root = skill_root.parents[0]
    revisions_root = skill_root.parents[1]
    rev_id = rev_root.name

    if len(skill_root.parents) >= 5 and _name_eq(skill_root.parents[3].name, "installed"):
        unit_root = skill_root.parents[2]
        installed_root = skill_root.parents[3]
        hub_root = skill_root.parents[4]
        return _HubLayout(
            is_hub=True,
            rev_root=rev_root,
            revisions_root=revisions_root,
            hub_root=hub_root,
            installed_root=installed_root,
            unit=unit_root.name,
            rev_id=rev_id,
        )

    layout_err: str | None = None
    if len(skill_root.parents) >= 3 and _name_eq(skill_root.parents[2].name, "installed"):
        layout_err = "incomplete managed hub layout: missing unit directory under installed/"
    elif len(skill_root.parents) >= 5 and _name_eq(skill_root.parents[4].name, "installed"):
        layout_err = "incomplete managed hub layout: unexpected directory nesting under installed/"
    else:
        for depth in (2, 3, 4):
            if (
                len(skill_root.parents) > depth
                and _lstat_or_none(skill_root.parents[depth] / "state.json") is not None
            ):
                layout_err = (
                    "incomplete managed hub layout: sibling state.json found without "
                    "installed/<unit>/revisions/<rev>/skill structure"
                )
                break

    return _HubLayout(
        is_hub=True,
        rev_root=rev_root,
        revisions_root=revisions_root,
        rev_id=rev_id,
        error=layout_err,
    )


def _is_hub_revision(skill_dir: Path) -> bool:
    return _hub_layout(skill_dir).is_hub


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except (OSError, ValueError):
        return None


def _is_redirected(st: os.stat_result | None) -> bool:
    if st is None:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if reparse_flag and (getattr(st, "st_file_attributes", 0) & reparse_flag):
        return True
    return False


def _is_plain_dir(path: Path) -> bool:
    st = _lstat_or_none(path)
    return st is not None and not _is_redirected(st) and stat.S_ISDIR(st.st_mode)


def _is_plain_nonempty_file(path: Path) -> bool:
    st = _lstat_or_none(path)
    return (
        st is not None
        and not _is_redirected(st)
        and stat.S_ISREG(st.st_mode)
        and st.st_size > 0
    )


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _is_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _canonical_receipt_digest(data: dict[str, object]) -> str:
    payload = {k: v for k, v in data.items() if k != "receipt_sha256"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(canonical)


def _resolve_plain_file(
    root: Path,
    rel_path: object,
    *,
    allow_empty: bool = False,
) -> tuple[Path | None, str | None]:
    if not isinstance(rel_path, str) or not rel_path:
        return None, "receipt relative path must be a non-empty string"

    win = PureWindowsPath(rel_path)
    if (
        win.anchor
        or not win.parts
        or ".." in win.parts
        or ":" in rel_path
        or any(ord(c) < 32 for c in rel_path)
        or any(part in (".", "..") or part.rstrip(" .") != part for part in win.parts)
        or any(_RESERVED_WIN_RE.fullmatch(part) for part in win.parts)
    ):
        return None, f"unsafe relative path in receipt.json: {rel_path!r}"

    current = root
    st: os.stat_result | None = None
    for part in win.parts:
        current = current / part
        st = _lstat_or_none(current)
        if st is None or _is_redirected(st):
            return None, f"receipt.json target is missing or redirected: {rel_path!r}"

    if st is None or not stat.S_ISREG(st.st_mode) or (not allow_empty and st.st_size <= 0):
        return None, f"receipt.json target is not a valid regular file: {rel_path!r}"

    try:
        if not _normalize_path_for_compare(current.resolve(strict=True)).is_relative_to(
            _normalize_path_for_compare(root.resolve(strict=True))
        ):
            return None, f"receipt.json target escapes managed root: {rel_path!r}"
    except (OSError, ValueError):
        return None, f"cannot resolve receipt.json target: {rel_path!r}"

    return current, None


def _validate_pyvenv_cfg(cfg_path: Path) -> tuple[bytes | None, str | None]:
    if not _is_plain_nonempty_file(cfg_path):
        return None, "venv/pyvenv.cfg is missing, empty, or redirected"

    try:
        raw = cfg_path.read_bytes()
    except OSError:
        return None, "venv/pyvenv.cfg is unreadable"

    if not raw.strip():
        return None, "venv/pyvenv.cfg is empty"

    for line in raw.splitlines():
        key, _, value = line.partition(b"=")
        if (
            key.strip().lower() == b"include-system-site-packages"
            and value.strip().lower() == b"true"
        ):
            return None, "venv/pyvenv.cfg enables include-system-site-packages"

    return raw, None


def _validate_venv(venv_dir: Path) -> tuple[Path | None, bytes | None, str | None]:
    if not _is_plain_dir(venv_dir):
        return None, None, "isolated venv directory is missing or redirected"

    cfg_raw, cfg_err = _validate_pyvenv_cfg(venv_dir / "pyvenv.cfg")
    if cfg_raw is None:
        return None, None, cfg_err

    runtime_py = _venv_python(venv_dir)
    if not _is_plain_dir(runtime_py.parent):
        return None, None, "venv interpreter directory is missing or redirected"

    if os.name == "nt":
        if not _is_plain_nonempty_file(runtime_py):
            return None, None, "venv interpreter is missing, empty, or redirected"
    else:
        try:
            resolved_py = runtime_py.resolve(strict=True)
            py_st = resolved_py.stat()
        except OSError:
            return None, None, "venv interpreter is missing or broken"
        if not stat.S_ISREG(py_st.st_mode) or py_st.st_size <= 0:
            return None, None, "venv interpreter is invalid or empty"
        if not os.access(runtime_py, os.X_OK):
            return None, None, "venv interpreter is not executable"

    return runtime_py, cfg_raw, None


def _verify_hub_ledger_receipt_digest(
    layout: _HubLayout,
    skill_root: Path,
    receipt_raw: bytes,
) -> str | None:
    """When inside a real skill-hub home, cross-check receipt.json SHA-256 against state.json."""
    if layout.error is not None:
        return layout.error
    if layout.hub_root is None or layout.unit is None or layout.rev_id is None:
        return None

    ledger_path = layout.hub_root / "state.json"
    if not _is_plain_nonempty_file(ledger_path):
        return "hub state.json is missing, empty, or redirected"

    try:
        ledger = json.loads(ledger_path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError, ValueError):
        return "hub state.json is unreadable or malformed JSON"
    if not isinstance(ledger, dict):
        return "hub state.json must be a JSON object"

    ledger_schema = ledger.get("schema_version")
    if type(ledger_schema) is not int or ledger_schema != _EXPECTED_LEDGER_SCHEMA:
        return f"hub state.json schema_version must be {_EXPECTED_LEDGER_SCHEMA}"

    hub_home_raw = ledger.get("hub_home")
    if not isinstance(hub_home_raw, str) or not hub_home_raw or "\x00" in hub_home_raw:
        return "hub state.json hub_home is missing or invalid"
    try:
        hub_home_path = Path(hub_home_raw)
        if not hub_home_path.is_absolute():
            return "hub state.json hub_home must be an absolute path"
        if _normalize_path_for_compare(hub_home_path) != _normalize_path_for_compare(layout.hub_root):
            return "hub state.json hub_home does not match hub root"
    except (OSError, ValueError):
        return "hub state.json hub_home is unreadable or invalid"

    units = ledger.get("units")
    if not isinstance(units, dict):
        return "hub state.json is missing units mapping"

    record = units.get(layout.unit)
    if not isinstance(record, dict):
        return f"hub state.json has no record for unit {layout.unit!r}"

    hosts = record.get("hosts")
    if not isinstance(hosts, dict):
        return f"hub state.json has invalid hosts mapping for unit {layout.unit!r}"

    actual_digest = _sha256_bytes(receipt_raw)
    resolved_skill = _normalize_path_for_compare(skill_root)
    matched = False
    for host, binding in hosts.items():
        if host not in _RECOGNIZED_HOSTS:
            continue
        if not isinstance(binding, dict) or binding.get("rev_id") != layout.rev_id:
            continue
        install_dir = binding.get("install_dir")
        if not isinstance(install_dir, str) or not install_dir:
            continue
        if "\x00" in install_dir:
            return "hub state.json install_dir is unreadable or invalid"
        try:
            install_path = Path(install_dir)
            if not install_path.is_absolute():
                continue
            if _normalize_path_for_compare(install_path) != resolved_skill:
                continue
        except (OSError, ValueError):
            return "hub state.json install_dir is unreadable or invalid"
        matched = True
        spec = binding.get("spec_snapshot")
        if not isinstance(spec, dict):
            return "hub state.json binding is missing spec_snapshot"
        expected_digest = spec.get("runtime_receipt_sha256")
        if not _is_sha256_hex(expected_digest) or expected_digest != actual_digest:
            return "receipt.json SHA-256 does not match hub state.json runtime_receipt_sha256"

    if not matched:
        return f"revision {layout.rev_id!r} is not registered in hub state.json"
    return None


def _validate_hub_runtime(skill_dir: Path, layout: _HubLayout) -> tuple[Path | None, str | None]:
    if layout.error is not None:
        return None, layout.error

    skill_root = skill_dir.resolve(strict=False)
    rev_root = layout.rev_root if layout.rev_root is not None else skill_root.parent
    runtime_dir = rev_root / ".runtime"

    if _lstat_or_none(skill_root / ".venv") is not None or _lstat_or_none(skill_root / ".runtime") is not None:
        return None, "managed skill directory must not contain .venv or .runtime"

    if not _is_plain_dir(runtime_dir):
        return None, "isolated runtime directory is missing or redirected"

    try:
        rev_entries = {_norm_name(p.name) for p in rev_root.iterdir()}
        runtime_entries = {_norm_name(p.name) for p in runtime_dir.iterdir()}
    except OSError:
        return None, "revision or runtime directory is unreadable"

    if rev_entries != {"skill", ".runtime"}:
        return None, "revision directory contains unexpected entries"
    if runtime_entries != {"venv", "receipt.json"}:
        return None, "runtime directory contains unexpected entries"

    receipt_path = runtime_dir / "receipt.json"
    if not _is_plain_nonempty_file(receipt_path):
        return None, "receipt.json is missing, empty, or redirected"

    try:
        receipt_raw = receipt_path.read_bytes()
        data = json.loads(receipt_raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError, ValueError):
        return None, "receipt.json is unreadable or malformed JSON"

    if not isinstance(data, dict):
        return None, "receipt.json must be a JSON object"

    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version != _EXPECTED_RECEIPT_SCHEMA:
        return None, f"receipt.json schema_version must be {_EXPECTED_RECEIPT_SCHEMA}"

    if data.get("kind") != _EXPECTED_RUNTIME_KIND:
        return None, f"receipt.json kind must be '{_EXPECTED_RUNTIME_KIND}'"

    if data.get("platform") != sys.platform:
        return (
            None,
            f"receipt.json platform mismatch "
            f"(got {data.get('platform')!r}, expected {sys.platform!r})",
        )

    if data.get("venv_rel") != _EXPECTED_VENV_REL:
        return None, f"receipt.json venv_rel must be {_EXPECTED_VENV_REL!r}"

    if data.get("python_rel") != _EXPECTED_PYTHON_REL:
        return None, f"receipt.json python_rel must be {_EXPECTED_PYTHON_REL!r}"

    if "receipt_sha256" in data:
        embedded_digest = data.get("receipt_sha256")
        try:
            expected_embedded = _canonical_receipt_digest(data)
        except (RecursionError, TypeError, ValueError):
            return None, "receipt.json receipt_sha256 digest mismatch"
        if not _is_sha256_hex(embedded_digest) or embedded_digest != expected_embedded:
            return None, "receipt.json receipt_sha256 digest mismatch"

    ledger_err = _verify_hub_ledger_receipt_digest(layout, skill_root, receipt_raw)
    if ledger_err is not None:
        return None, ledger_err

    manifest_file, manifest_err = _resolve_plain_file(skill_root, data.get("manifest_path"))
    if manifest_file is None:
        return None, manifest_err
    expected_manifest_sha = data.get("manifest_sha256")
    if not _is_sha256_hex(expected_manifest_sha):
        return None, "receipt.json manifest_sha256 is missing or invalid"
    try:
        manifest_raw = manifest_file.read_bytes()
    except OSError:
        return None, "runtime manifest is unreadable"
    if _sha256_bytes(manifest_raw) != expected_manifest_sha:
        return None, "runtime manifest SHA-256 mismatch"

    try:
        manifest_data = tomllib.loads(manifest_raw.decode("utf-8"))
    except (UnicodeError, RecursionError, ValueError):
        return None, "runtime manifest is malformed TOML"
    if (
        type(manifest_data.get("schema_version")) is not int
        or manifest_data.get("schema_version") != _EXPECTED_RECEIPT_SCHEMA
        or manifest_data.get("kind") != _EXPECTED_RUNTIME_KIND
        or manifest_data.get("lock") != data.get("lock_path")
    ):
        return None, "runtime manifest does not match receipt.json"
    if data.get("python_spec") != manifest_data.get("python"):
        return None, "receipt.json python_spec does not match runtime manifest"
    if data.get("verified_imports") != manifest_data.get("verify_imports", []):
        return None, "receipt.json verified_imports does not match runtime manifest"

    lock_file, lock_err = _resolve_plain_file(skill_root, data.get("lock_path"))
    if lock_file is None:
        return None, lock_err
    expected_lock_sha = data.get("lock_sha256")
    if not _is_sha256_hex(expected_lock_sha):
        return None, "receipt.json lock_sha256 is missing or invalid"
    try:
        lock_raw = lock_file.read_bytes()
    except OSError:
        return None, "runtime lockfile is unreadable"
    if _sha256_bytes(lock_raw) != expected_lock_sha:
        return None, "runtime lockfile SHA-256 mismatch"

    venv_dir = runtime_dir / "venv"
    runtime_py, cfg_raw, venv_err = _validate_venv(venv_dir)
    if runtime_py is None or cfg_raw is None:
        return None, venv_err

    verified_files = data.get("verified_files")
    if not isinstance(verified_files, dict):
        return None, "receipt.json verified_files must be a mapping"
    if bool(verified_files) != bool(manifest_data.get("verify_imports", [])):
        return None, "receipt.json verified_files does not match verify_imports"
    venv_prefix = f"{_EXPECTED_VENV_REL}/"
    for rel_file, expected_file_sha in verified_files.items():
        if not isinstance(rel_file, str) or not rel_file.startswith(venv_prefix):
            return None, f"receipt.json verified_files path must be under {_EXPECTED_VENV_REL}/: {rel_file!r}"
        if not _is_sha256_hex(expected_file_sha):
            return None, f"receipt.json verified_files digest invalid for {rel_file!r}"
        sub_rel = rel_file.removeprefix(venv_prefix)
        target_file, file_err = _resolve_plain_file(venv_dir, sub_rel, allow_empty=True)
        if target_file is None:
            return None, file_err
        if target_file.relative_to(rev_root).as_posix() != rel_file:
            return None, f"receipt.json verified_files path is not canonical: {rel_file!r}"
        try:
            actual_file_sha = _sha256_bytes(target_file.read_bytes())
        except OSError:
            return None, f"receipt.json verified_files target unreadable: {rel_file!r}"
        if actual_file_sha != expected_file_sha:
            return None, f"receipt.json verified_files SHA-256 mismatch for {rel_file!r}"

    expected_cfg_sha = data.get("pyvenv_cfg_sha256")
    if not _is_sha256_hex(expected_cfg_sha) or _sha256_bytes(cfg_raw) != expected_cfg_sha:
        return None, "venv/pyvenv.cfg SHA-256 mismatch"

    expected_py_sha = data.get("python_sha256")
    if not _is_sha256_hex(expected_py_sha):
        return None, "receipt.json python_sha256 is missing or invalid"

    if os.name != "nt":
        try:
            hash_target = runtime_py.resolve(strict=True)
        except OSError:
            return None, "venv interpreter cannot be resolved"
        expected_realpath = data.get("python_realpath")
        if not isinstance(expected_realpath, str) or expected_realpath != str(hash_target):
            return None, "venv interpreter python_realpath mismatch"
    else:
        hash_target = runtime_py

    try:
        actual_py_sha = _sha256_bytes(hash_target.read_bytes())
    except OSError:
        return None, "venv interpreter is unreadable"
    if actual_py_sha != expected_py_sha:
        return None, "venv interpreter SHA-256 mismatch"

    return runtime_py, None


def _is_out_dir_option(flag: str) -> bool:
    return flag.startswith("--o") and "--out-dir".startswith(flag)


def _is_cookies_option(flag: str) -> bool:
    return flag == "--cookies"


def _is_other_value_option(flag: str) -> bool:
    if not flag.startswith("--") or len(flag) <= 2:
        return False
    if flag in _FETCH_VALUE_OPTIONS:
        return True
    matches = [opt for opt in _FETCH_VALUE_OPTIONS if opt.startswith(flag)]
    return len(matches) == 1


def _env_var_value(env: dict[str, str], name: str) -> str | None:
    target = name.upper()
    for key, val in env.items():
        if key.upper() == target:
            return val
    return None


def _strip_win_extended_prefix(raw: str) -> str:
    if os.name != "nt":
        return raw
    slash_norm = raw.replace("/", "\\")
    upper = slash_norm.upper()
    if upper.startswith("\\\\?\\UNC\\"):
        return "\\\\" + slash_norm[8:]
    if upper.startswith("\\\\?\\"):
        stripped = slash_norm[4:]
        if len(stripped) == 2 and stripped[0].isalpha() and stripped[1] == ":":
            return stripped + "\\"
        return stripped
    if (
        upper.startswith("\\\\.\\")
        and len(slash_norm) >= 6
        and slash_norm[4].isalpha()
        and slash_norm[5] == ":"
    ):
        stripped = slash_norm[4:]
        if len(stripped) == 2:
            return stripped + "\\"
        return stripped
    return raw


def _normalize_path_for_compare(path: Path) -> Path:
    if os.name != "nt":
        return path.resolve(strict=False)
    stripped = _strip_win_extended_prefix(str(path))
    resolved = Path(stripped).resolve(strict=False)
    clean = _strip_win_extended_prefix(str(resolved))
    return Path(os.path.normcase(os.path.normpath(clean)))


class _SilentFetchOptionParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise argparse.ArgumentError(None, message)


def _build_fetch_option_parser() -> _SilentFetchOptionParser:
    parser = _SilentFetchOptionParser(add_help=True, exit_on_error=False)
    parser.add_argument("url")
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--force-audio", action="store_true")
    parser.add_argument("--cookies", default=None)
    parser.add_argument("--cookies-from-browser", default=None)
    parser.add_argument("--proxy", default=None)
    parser.add_argument("--site", default=None)
    parser.add_argument("--lang", default="zh-Hans,zh-CN,zh,en")
    parser.add_argument("--no-compress", action="store_true")
    parser.add_argument("--audio-bitrate", default="24k")
    return parser


_FETCH_OPTION_PARSER = _build_fetch_option_parser()


def _looks_like_option_flag(val: str) -> bool:
    if not val or val == "-":
        return False
    if val == "--":
        return True
    try:
        return _FETCH_OPTION_PARSER._parse_optional(val) is not None
    except argparse.ArgumentError:
        return True


def _is_cross_version_ambiguous_dash_eq(val: str) -> bool:
    """True for '-=...' tokens with spaces that Python 3.11 treats as values while 3.12+ sees as flags."""
    return val.startswith("-=") and " " in val


def _hub_protected_roots(skill_dir: Path, layout: _HubLayout) -> tuple[Path, ...]:
    skill_root = _normalize_path_for_compare(skill_dir)
    roots: list[Path] = [skill_root]
    if layout.rev_root is not None:
        roots.append(_normalize_path_for_compare(layout.rev_root))
    if layout.installed_root is not None:
        roots.append(_normalize_path_for_compare(layout.installed_root))
    elif layout.revisions_root is not None:
        roots.append(_normalize_path_for_compare(layout.revisions_root))
    return tuple(roots)


def _path_is_protected(path: Path, protected_roots: tuple[Path, ...]) -> bool:
    if not protected_roots:
        return False
    norm_path = _normalize_path_for_compare(path)
    return any(
        norm_path == norm_root or norm_path.is_relative_to(norm_root)
        for norm_root in (_normalize_path_for_compare(root) for root in protected_roots)
    )


def _expand_path_value(raw_value: str) -> str:
    return os.path.expanduser(os.path.expandvars(raw_value))


def _resolve_candidate_path(raw_value: str, cwd: Path) -> Path | None:
    try:
        expanded = _expand_path_value(raw_value)
        if not expanded or "\x00" in expanded:
            return None
        stripped = _strip_win_extended_prefix(expanded)
        candidate = Path(stripped)
        abs_path = candidate if candidate.is_absolute() else (cwd / candidate)
        return abs_path.resolve(strict=False)
    except (OSError, ValueError):
        return None


def _platform_default_temp_candidates() -> list[str]:
    candidates: list[str] = []
    if os.name == "nt":
        user_temp = os.path.expanduser(r"~\AppData\Local\Temp")
        if user_temp and not user_temp.startswith("~"):
            candidates.append(user_temp)
        sys_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR")
        if sys_root:
            candidates.append(os.path.join(sys_root, "Temp"))
        sys_drive = os.environ.get("SYSTEMDRIVE") or (
            os.path.splitdrive(sys_root)[0] if sys_root else ""
        )
        if sys_drive:
            drive_root = sys_drive.rstrip("\\/") + os.sep
            candidates.extend([os.path.join(drive_root, "temp"), os.path.join(drive_root, "tmp")])
        candidates.extend([os.sep + "temp", os.sep + "tmp"])
    else:
        candidates.extend(["/tmp", "/var/tmp", "/usr/tmp"])
    home_dir = os.path.expanduser("~")
    if home_dir and not home_dir.startswith("~"):
        candidates.append(home_dir)
    return candidates


def _is_writable_existing_dir(path: Path) -> bool:
    try:
        if not path.is_dir():
            return False
        with tempfile.TemporaryFile(dir=str(path)):
            return True
    except (OSError, ValueError):
        return False


def _resolve_safe_temp_dir(
    protected_roots: tuple[Path, ...],
    env: dict[str, str],
    cwd: Path,
    *,
    fail_on_poisoned_env: bool,
) -> tuple[Path | None, str | None]:
    env_candidates: list[Path] = []
    # Check candidate env vars purely as paths with ZERO filesystem probes first.
    for var in _TEMP_ENV_VARS:
        raw = _env_var_value(env, var)
        if not raw:
            continue
        resolved = _resolve_candidate_path(raw, cwd)
        if resolved is None:
            if fail_on_poisoned_env:
                return None, f"Refusing to write default temp output: unable to resolve {var}"
            continue
        if _path_is_protected(resolved, protected_roots):
            if fail_on_poisoned_env:
                return (
                    None,
                    f"Refusing to write default temp output inside immutable "
                    f"skill-hub revision tree ({var}): {resolved}",
                )
            continue
        env_candidates.append(resolved)

    ordered: list[Path] = []
    seen: set[Path] = set()
    for cand in env_candidates:
        if cand not in seen:
            seen.add(cand)
            ordered.append(cand)

    for raw_default in _platform_default_temp_candidates():
        resolved = _resolve_candidate_path(raw_default, cwd)
        if resolved is None or _path_is_protected(resolved, protected_roots):
            continue
        if resolved not in seen:
            seen.add(resolved)
            ordered.append(resolved)

    for cand in ordered:
        if _is_writable_existing_dir(cand):
            return cand, None

    if fail_on_poisoned_env:
        return (
            None,
            "Refusing to write default temp output: no writable temp directory "
            "outside immutable skill-hub revision tree",
        )
    return None, None


def _rewrite_hub_args(
    args: list[str],
    protected_roots: tuple[Path, ...],
    cwd: Path,
    *,
    enforce_protected: bool = True,
) -> tuple[list[str], list[str], str | None]:
    rewritten: list[str] = []
    out_dir_values: list[str] = []
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--":
            rewritten.extend(args[idx:])
            break
        if token.startswith("--") and "=" in token:
            flag, val = token.split("=", 1)
            if _is_out_dir_option(flag):
                out_dir_values.append(val)
                if val:
                    resolved = _resolve_candidate_path(val, cwd)
                    if enforce_protected and (
                        resolved is None or _path_is_protected(resolved, protected_roots)
                    ):
                        return (
                            [],
                            [],
                            f"Refusing to write output inside immutable skill-hub revision tree: {val}",
                        )
                    if resolved is not None:
                        rewritten.append(f"{flag}={resolved}")
                    else:
                        rewritten.append(token)
                else:
                    rewritten.append(token)
            elif _is_cookies_option(flag):
                if val:
                    resolved = _resolve_candidate_path(val, cwd)
                    if enforce_protected and (
                        resolved is None or _path_is_protected(resolved, protected_roots)
                    ):
                        return (
                            [],
                            [],
                            f"Refusing to use cookies path inside immutable skill-hub revision tree: {val}",
                        )
                    if resolved is not None:
                        rewritten.append(f"{flag}={resolved}")
                    else:
                        rewritten.append(token)
                else:
                    rewritten.append(token)
            else:
                rewritten.append(token)
            idx += 1
            continue
        if _is_out_dir_option(token):
            if idx + 1 < len(args) and (
                not _looks_like_option_flag(args[idx + 1])
                or _is_cross_version_ambiguous_dash_eq(args[idx + 1])
            ):
                val = args[idx + 1]
                is_ambiguous_dash_eq = _is_cross_version_ambiguous_dash_eq(val)
                out_dir_values.append(val)
                if val:
                    resolved = _resolve_candidate_path(val, cwd)
                    if enforce_protected and (
                        resolved is None or _path_is_protected(resolved, protected_roots)
                    ):
                        return (
                            [],
                            [],
                            f"Refusing to write output inside immutable skill-hub revision tree: {val}",
                        )
                    canonical = str(resolved) if resolved is not None else val
                    if is_ambiguous_dash_eq:
                        rewritten.append(f"{token}={canonical}")
                    else:
                        rewritten.extend([token, canonical])
                else:
                    rewritten.extend([token, val])
                idx += 2
            else:
                rewritten.append(token)
                idx += 1
            continue
        if _is_cookies_option(token):
            if idx + 1 < len(args) and (
                not _looks_like_option_flag(args[idx + 1])
                or _is_cross_version_ambiguous_dash_eq(args[idx + 1])
            ):
                val = args[idx + 1]
                is_ambiguous_dash_eq = _is_cross_version_ambiguous_dash_eq(val)
                if val:
                    resolved = _resolve_candidate_path(val, cwd)
                    if enforce_protected and (
                        resolved is None or _path_is_protected(resolved, protected_roots)
                    ):
                        return (
                            [],
                            [],
                            f"Refusing to use cookies path inside immutable skill-hub revision tree: {val}",
                        )
                    canonical = str(resolved) if resolved is not None else val
                    if is_ambiguous_dash_eq:
                        rewritten.append(f"{token}={canonical}")
                    else:
                        rewritten.extend([token, canonical])
                else:
                    rewritten.extend([token, val])
                idx += 2
            else:
                rewritten.append(token)
                idx += 1
            continue
        if _is_other_value_option(token):
            rewritten.append(token)
            if idx + 1 < len(args) and not _looks_like_option_flag(args[idx + 1]):
                rewritten.append(args[idx + 1])
                idx += 2
            else:
                idx += 1
            continue
        rewritten.append(token)
        idx += 1
    return rewritten, out_dir_values, None


def _validate_hub_out_dir(
    skill_dir: Path,
    args: list[str],
    layout: _HubLayout,
    env: dict[str, str] | None = None,
) -> tuple[list[str], Path | None, Path | None, bool, str | None]:
    protected_roots = _hub_protected_roots(skill_dir, layout)
    cwd = Path.cwd()
    source_env = dict(os.environ) if env is None else env

    rewritten_args, out_dir_args, arg_err = _rewrite_hub_args(args, protected_roots, cwd)
    if arg_err is not None:
        return [], None, None, False, arg_err

    approved_tmp: Path | None = None
    needs_default_tmp = not out_dir_args or not out_dir_args[-1]
    if needs_default_tmp:
        approved_tmp, tmp_err = _resolve_safe_temp_dir(
            protected_roots,
            source_env,
            cwd,
            fail_on_poisoned_env=True,
        )
        if tmp_err is not None:
            return [], None, None, False, tmp_err
    else:
        # Even with an explicit external --out-dir, sanitize poisoned TMP/TEMP/TMPDIR for child safety.
        has_poisoned_env = any(
            (val := _env_var_value(source_env, var))
            and (
                (resolved := _resolve_candidate_path(val, cwd)) is None
                or _path_is_protected(resolved, protected_roots)
            )
            for var in _TEMP_ENV_VARS
        )
        if has_poisoned_env:
            approved_tmp, _ = _resolve_safe_temp_dir(
                protected_roots,
                source_env,
                cwd,
                fail_on_poisoned_env=False,
            )
            if approved_tmp is None:
                return (
                    [],
                    None,
                    None,
                    False,
                    "Refusing to run with poisoned temp environment and no writable temp "
                    "directory outside immutable skill-hub revision tree",
                )

    approved_cache: Path | None = None
    strip_cache_home = False
    xdg_cache_raw = _env_var_value(source_env, "XDG_CACHE_HOME")
    if xdg_cache_raw:
        resolved_cache = _resolve_candidate_path(xdg_cache_raw, cwd)
        if resolved_cache is None or _path_is_protected(resolved_cache, protected_roots):
            if approved_tmp is not None:
                approved_cache = approved_tmp
            else:
                safe_cache, _ = _resolve_safe_temp_dir(
                    protected_roots,
                    source_env,
                    cwd,
                    fail_on_poisoned_env=False,
                )
                if safe_cache is not None:
                    approved_cache = safe_cache
                else:
                    strip_cache_home = True

    return rewritten_args, approved_tmp, approved_cache, strip_cache_home, None


def _fail(message: str, *, code: int = 2) -> int:
    _configure_stderr()
    payload = {"error": message, "skill": SKILL_NAME}
    print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
    return code


def resolve_venv_python(skill_dir: Path) -> tuple[Path | None, str | None]:
    """Resolve the isolated runtime Python executable without system-Python fallback."""
    layout = _hub_layout(skill_dir)
    if layout.is_hub:
        runtime_py, err = _validate_hub_runtime(skill_dir, layout)
        if runtime_py is not None:
            return runtime_py, None
        return (
            None,
            f"Isolated runtime invalid for {SKILL_NAME} ({err}); {_HUB_RECOVERY_HINT}",
        )

    # Non-hub local checkout: resolve ONLY skill_dir/.venv (never trust sibling ../.runtime).
    local_py, _, local_err = _validate_venv(skill_dir / ".venv")
    if local_py is not None:
        return local_py, None

    return (
        None,
        f"Isolated runtime missing or incomplete for {SKILL_NAME} ({local_err}); "
        f"create a local .venv from requirements.lock "
        f"(uv venv --no-project --no-config --python \">=3.11\" .venv && "
        f"uv pip install --no-config --python .venv --require-hashes --only-binary :all: "
        f"--no-deps -r requirements.lock) or install via "
        f"'shub install {SKILL_NAME} --dev <path> --build'",
    )


def build_child_env(
    base_env: dict[str, str] | None = None,
    *,
    temp_dir: Path | None = None,
    cache_dir: Path | None = None,
    strip_cache_home: bool = False,
) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    stripped = set(_STRIPPED_ENV_VARS)
    if temp_dir is not None:
        stripped.update(_TEMP_ENV_VARS)
    if cache_dir is not None or strip_cache_home:
        stripped.add("XDG_CACHE_HOME")
    env = {
        key: value
        for key, value in source.items()
        if key.upper() not in stripped
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if temp_dir is not None:
        temp_str = str(temp_dir)
        for var in _TEMP_ENV_VARS:
            env[var] = temp_str
    if cache_dir is not None:
        env["XDG_CACHE_HOME"] = str(cache_dir)
    return env


def main(argv: list[str] | None = None) -> int:
    skill_dir = Path(__file__).resolve().parents[1]
    fetch_script = skill_dir / "scripts" / "fetch.py"
    if not fetch_script.is_file():
        return _fail(
            f"Entrypoint missing for {SKILL_NAME}: scripts/fetch.py not found",
            code=2,
        )

    layout = _hub_layout(skill_dir)
    venv_py, err = resolve_venv_python(skill_dir)
    if venv_py is None:
        return _fail(err or f"Isolated runtime missing for {SKILL_NAME}", code=2)

    args = list(sys.argv[1:] if argv is None else argv)
    approved_tmp: Path | None = None
    approved_cache: Path | None = None
    strip_cache_home = False
    if layout.is_hub:
        args, approved_tmp, approved_cache, strip_cache_home, out_dir_err = _validate_hub_out_dir(
            skill_dir, args, layout
        )
        if out_dir_err is not None:
            return _fail(out_dir_err, code=2)
    else:
        args, _, _ = _rewrite_hub_args(args, (), Path.cwd(), enforce_protected=False)

    cmd = [str(venv_py), "-I", "-B", str(fetch_script), *args]
    env = build_child_env(
        temp_dir=approved_tmp,
        cache_dir=approved_cache,
        strip_cache_home=strip_cache_home,
    )
    try:
        proc = subprocess.run(cmd, env=env, check=False)
    except OSError as exc:
        return _fail(
            f"Failed to launch isolated runtime for {SKILL_NAME}: {exc}",
            code=2,
        )
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
