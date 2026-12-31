"""Pure-stdlib fail-closed isolated launcher for ms-relay.

Safe to invoke with ``python3 -I -B scripts/run.py ...`` from any working directory.
Never falls back to system Python, never mutates skill-hub revisions, and never runs uv.
"""
from __future__ import annotations

import hashlib, json, os, re, stat, subprocess, sys, tomllib
from pathlib import Path, PureWindowsPath

SKILL_NAME, _EXIT_GUARDRAIL, _SCHEMA, _KIND = "ms-relay", 8, 1, "python-uv"
_HOSTS = frozenset({"agy", "claude", "codex"})
_COMMANDS = frozenset({"doctor", "push", "replicate", "pull", "status", "ls", "clean", "recipe"})
_VENV_REL = ".runtime/venv"
_PY_REL = f"{_VENV_REL}/Scripts/python.exe" if os.name == "nt" else f"{_VENV_REL}/bin/python"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RESERVED_WIN_RE = re.compile(r"(?i)^(?:con|nul|prn|aux|com[1-9]|lpt[1-9])(?:\..*)?$")
_STRIPPED_ENV = frozenset({"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "VIRTUAL_ENV"})
_REPARSE_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_EXT_WIN_RE = re.compile(r"(?i)^\\\\(?:\?\\|\.\\(?=[a-z]:))")


class _RuntimeError(Exception):
    pass

def _req(cond: object, msg: str) -> None:
    if not cond: raise _RuntimeError(msg)

def _name(s: str) -> str: return s.casefold() if os.name == "nt" else s
def _sha256(raw: bytes) -> str: return hashlib.sha256(raw).hexdigest()
def _is_sha256(val: object) -> bool: return isinstance(val, str) and bool(_SHA256_RE.fullmatch(val))

def _lstat(path: Path) -> os.stat_result | None:
    try: return path.lstat()
    except (OSError, ValueError): return None

def _is_plain(path: Path, *, is_dir: bool = False, allow_empty: bool = False) -> bool:
    st = _lstat(path)
    if st is None or stat.S_ISLNK(st.st_mode) or bool(_REPARSE_FLAG and (getattr(st, "st_file_attributes", 0) & _REPARSE_FLAG)):
        return False
    return stat.S_ISDIR(st.st_mode) if is_dir else (stat.S_ISREG(st.st_mode) and (allow_empty or st.st_size > 0))

def _norm_path(path: Path) -> Path:
    if os.name != "nt": return path.resolve(strict=False)
    def _strip(raw: str) -> str:
        s = raw.replace("/", "\\")
        if s.upper().startswith("\\\\?\\UNC\\"): return "\\\\" + s[8:]
        t = _EXT_WIN_RE.sub("", s, count=1) if s.upper().startswith(("\\\\?\\", "\\\\.\\")) else s
        return t + "\\" if len(t) == 2 and t[0].isalpha() and t[1] == ":" else t
    return Path(os.path.normcase(os.path.normpath(_strip(str(Path(_strip(str(path))).resolve(strict=False))))))

def _read_bytes(path: Path, msg: str) -> bytes:
    try: return path.read_bytes()
    except OSError as exc: raise _RuntimeError(msg) from exc

def _read_json(path: Path, msg: str) -> tuple[bytes, dict]:
    _req(_is_plain(path), f"{msg}: missing, empty, or redirected")
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise _RuntimeError(f"{msg}: unreadable or malformed") from exc
    _req(isinstance(data, dict), f"{msg}: expected JSON object")
    return raw, data

def _resolve_plain_file(root: Path, rel: object, *, allow_empty: bool = False) -> Path:
    _req(isinstance(rel, str) and rel, "relative path must be a non-empty string")
    win = PureWindowsPath(rel)
    _req(not win.anchor and win.parts and ":" not in rel and not any(ord(c) < 32 for c in rel)
         and not any(p in (".", "..") or p.rstrip(" .") != p or _RESERVED_WIN_RE.fullmatch(p) for p in win.parts),
         f"unsafe relative path: {rel!r}")
    cur = root
    for i, part in enumerate(win.parts):
        cur = cur / part
        _req(_is_plain(cur, is_dir=(i < len(win.parts) - 1), allow_empty=allow_empty), f"target invalid or redirected: {rel!r}")
    try:
        _req(_norm_path(cur.resolve(strict=True)).is_relative_to(_norm_path(root.resolve(strict=True))), f"target escapes root: {rel!r}")
    except (OSError, ValueError) as exc:
        raise _RuntimeError(f"cannot resolve target: {rel!r}") from exc
    return cur

def _hub_layout(skill_dir: Path) -> tuple[bool, Path | None, Path | None, str | None, str | None, str | None]:
    sr = skill_dir.resolve(strict=False)
    if _name(sr.name) != "skill" or len(sr.parents) < 2 or _name(sr.parents[1].name) != "revisions":
        return False, None, None, None, None, None
    rev_root, rev_id = sr.parents[0], sr.parents[0].name
    if len(sr.parents) >= 5 and _name(sr.parents[3].name) == "installed":
        return True, rev_root, sr.parents[4], sr.parents[2].name, rev_id, None
    err = None
    if (len(sr.parents) >= 3 and _name(sr.parents[2].name) == "installed") or (len(sr.parents) >= 5 and _name(sr.parents[4].name) == "installed"):
        err = "incomplete managed hub layout under installed/"
    elif any(len(sr.parents) > d and _lstat(sr.parents[d] / "state.json") is not None for d in (2, 3, 4)):
        err = "incomplete managed hub layout: sibling state.json without installed/<unit>/revisions/<rev>/skill"
    return True, rev_root, None, None, rev_id, err

def _validate_venv(venv_dir: Path) -> tuple[Path, bytes]:
    _req(_is_plain(venv_dir, is_dir=True) and _is_plain(venv_dir / "pyvenv.cfg"), "venv or pyvenv.cfg missing or redirected")
    cfg_raw = _read_bytes(venv_dir / "pyvenv.cfg", "venv/pyvenv.cfg unreadable")
    _req(cfg_raw.strip(), "venv/pyvenv.cfg is empty")
    for line in cfg_raw.splitlines():
        k, _, v = line.partition(b"=")
        _req(not (k.strip().lower() == b"include-system-site-packages" and v.strip().lower() == b"true"), "pyvenv.cfg enables system site-packages")
    py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    _req(_is_plain(py.parent, is_dir=True), "venv interpreter dir missing or redirected")
    if os.name == "nt":
        _req(_is_plain(py), "venv interpreter missing, empty, or redirected")
    else:
        try: st = py.resolve(strict=True).stat()
        except OSError as exc: raise _RuntimeError("venv interpreter missing or broken") from exc
        _req(stat.S_ISREG(st.st_mode) and st.st_size > 0 and os.access(py, os.X_OK), "venv interpreter invalid or not executable")
    return py, cfg_raw

def _verify_hub_state(hub_root: Path, unit: str, rev_id: str, skill_root: Path, receipt_raw: bytes) -> None:
    _, ledger = _read_json(hub_root / "state.json", "hub state.json")
    hub_home = ledger.get("hub_home")
    try:
        _req(type(ledger.get("schema_version")) is int and ledger["schema_version"] == _SCHEMA
             and isinstance(hub_home, str) and hub_home and "\x00" not in hub_home
             and Path(hub_home).is_absolute() and _norm_path(Path(hub_home)) == _norm_path(hub_root), "hub state.json metadata mismatch")
    except (OSError, ValueError) as exc:
        raise _RuntimeError("hub state.json hub_home invalid") from exc
    units = ledger.get("units")
    hosts = units[unit].get("hosts") if isinstance(units, dict) and isinstance(units.get(unit), dict) else None
    _req(isinstance(hosts, dict), f"hub state.json missing record for unit {unit!r}")
    actual, target, matched = _sha256(receipt_raw), _norm_path(skill_root), False
    for host, binding in hosts.items():
        inst = binding.get("install_dir") if host in _HOSTS and isinstance(binding, dict) and binding.get("rev_id") == rev_id else None
        if not isinstance(inst, str) or not inst or "\x00" in inst: continue
        try:
            if not Path(inst).is_absolute() or _norm_path(Path(inst)) != target: continue
        except (OSError, ValueError) as exc:
            raise _RuntimeError("hub state.json install_dir invalid") from exc
        matched = True
        exp = binding.get("spec_snapshot", {}).get("runtime_receipt_sha256") if isinstance(binding.get("spec_snapshot"), dict) else None
        _req(_is_sha256(exp) and exp == actual, "receipt.json SHA-256 does not match hub state.json")
    _req(matched, f"revision {rev_id!r} is not registered in hub state.json")

def _validate_hub_runtime(skill_dir: Path, layout: tuple) -> Path:
    _, rev_root, hub_root, unit, rev_id, layout_err = layout
    _req(layout_err is None and rev_root is not None, layout_err or "invalid hub layout")
    skill_root, rt_dir = skill_dir.resolve(strict=False), rev_root / ".runtime"
    _req(_lstat(skill_root / ".venv") is None and _lstat(skill_root / ".runtime") is None and _is_plain(rt_dir, is_dir=True), "invalid runtime layout")
    try:
        _req({_name(p.name) for p in rev_root.iterdir()} == {"skill", ".runtime"}
             and {_name(p.name) for p in rt_dir.iterdir()} == {"venv", "receipt.json"}, "unexpected entries in revision or runtime dir")
    except OSError as exc:
        raise _RuntimeError("revision or runtime directory unreadable") from exc
    receipt_raw, data = _read_json(rt_dir / "receipt.json", "receipt.json")
    _req(type(data.get("schema_version")) is int and data["schema_version"] == _SCHEMA and data.get("kind") == _KIND
         and data.get("platform") == sys.platform and data.get("venv_rel") == _VENV_REL and data.get("python_rel") == _PY_REL,
         "receipt.json metadata mismatch")
    if "receipt_sha256" in data:
        try:
            canon = json.dumps({k: v for k, v in data.items() if k != "receipt_sha256"}, sort_keys=True, separators=(",", ":")).encode("utf-8")
        except (RecursionError, TypeError, ValueError) as exc:
            raise _RuntimeError("receipt.json uncanonicalizable") from exc
        _req(_is_sha256(data.get("receipt_sha256")) and data["receipt_sha256"] == _sha256(canon), "receipt.json receipt_sha256 mismatch")
    if hub_root is not None and unit is not None and rev_id is not None:
        _verify_hub_state(hub_root, unit, rev_id, skill_root, receipt_raw)
    mf_raw = _read_bytes(_resolve_plain_file(skill_root, data.get("manifest_path")), "runtime manifest unreadable")
    lf_raw = _read_bytes(_resolve_plain_file(skill_root, data.get("lock_path")), "runtime lockfile unreadable")
    try: mf_data = tomllib.loads(mf_raw.decode("utf-8"))
    except (UnicodeError, RecursionError, ValueError) as exc: raise _RuntimeError("runtime manifest malformed") from exc
    _req(_is_sha256(data.get("manifest_sha256")) and _sha256(mf_raw) == data["manifest_sha256"]
         and _is_sha256(data.get("lock_sha256")) and _sha256(lf_raw) == data["lock_sha256"]
         and type(mf_data.get("schema_version")) is int and mf_data["schema_version"] == _SCHEMA
         and mf_data.get("kind") == _KIND and mf_data.get("lock") == data.get("lock_path")
         and mf_data.get("python") == data.get("python_spec") and mf_data.get("verify_imports", []) == data.get("verified_imports"),
         "runtime manifest or lockfile mismatch")
    venv_dir = rt_dir / "venv"
    py, cfg_raw = _validate_venv(venv_dir)
    _req(_is_sha256(data.get("pyvenv_cfg_sha256")) and _sha256(cfg_raw) == data["pyvenv_cfg_sha256"], "venv/pyvenv.cfg SHA-256 mismatch")
    try: hash_target = py if os.name == "nt" else py.resolve(strict=True)
    except OSError as exc: raise _RuntimeError("venv interpreter unresolvable") from exc
    _req(os.name == "nt" or data.get("python_realpath") == str(hash_target), "venv interpreter python_realpath mismatch")
    _req(_is_sha256(data.get("python_sha256")) and _sha256(_read_bytes(hash_target, "venv interpreter unreadable")) == data["python_sha256"], "venv interpreter SHA-256 mismatch")
    vfiles = data.get("verified_files")
    _req(isinstance(vfiles, dict) and bool(vfiles) == bool(mf_data.get("verify_imports", [])), "receipt.json verified_files invalid")
    for rel_file, exp_sha in vfiles.items():
        _req(isinstance(rel_file, str) and rel_file.startswith(f"{_VENV_REL}/") and _is_sha256(exp_sha), f"verified_files invalid: {rel_file!r}")
        target = _resolve_plain_file(venv_dir, rel_file.removeprefix(f"{_VENV_REL}/"), allow_empty=True)
        _req(target.relative_to(rev_root).as_posix() == rel_file and _sha256(_read_bytes(target, f"verified_files unreadable: {rel_file!r}")) == exp_sha,
             f"verified_files mismatch: {rel_file!r}")
    return py

def resolve_venv_python(skill_dir: Path) -> tuple[Path | None, str | None]:
    try:
        layout = _hub_layout(skill_dir)
        return (_validate_hub_runtime(skill_dir, layout) if layout[0] else _validate_venv(skill_dir / ".venv")[0]), None
    except _RuntimeError as exc:
        return None, str(exc)

def build_child_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    src = os.environ if base_env is None else base_env
    return {**{k: v for k, v in src.items() if k.upper() not in _STRIPPED_ENV}, "PYTHONDONTWRITEBYTECODE": "1"}

def _fail(message: str, args: list[str]) -> int:
    if hasattr(sys.stderr, "reconfigure"): sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    print(f"GUARDRAIL {message}", file=sys.stderr)
    if "--json" in args:
        cmd = next((a for a in args if a in _COMMANDS), "")
        print(json.dumps({"ok": False, "cmd": cmd, "error": {"class": "GUARDRAIL", "message": message, "retryable": False}}, separators=(",", ":")))
    return _EXIT_GUARDRAIL

def main(argv: list[str] | None = None) -> int:
    args, skill_dir = list(sys.argv[1:] if argv is None else argv), Path(__file__).resolve().parents[1]
    try:
        entry = _resolve_plain_file(skill_dir, "scripts/_entry.py")
        venv_py, err = resolve_venv_python(skill_dir)
        _req(venv_py is not None, err or "missing runtime")
        return int(subprocess.run([str(venv_py), "-I", "-B", str(entry), *args], env=build_child_env(), check=False).returncode)
    except (_RuntimeError, OSError) as exc:
        return _fail(f"Isolated runtime invalid for {SKILL_NAME}: {exc}", args)

if __name__ == "__main__":
    raise SystemExit(main())
