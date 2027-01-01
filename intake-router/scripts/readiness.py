#!/usr/bin/env python3
"""Read-only store onboarding pre-flight auditor for intake-router (pure stdlib).

Runs ``shub check`` and ``shub catalog`` from ``--hub-dir`` for everything the store
decides, and adds onboarding advice (tier, Git state, line endings) without mutating target repos, git locks, bytecode, or host configs.

Non-Goals:
- Advisory pre-flight tool for ``trust = "own"`` local repos, NOT an adversarial security sandbox.
- No defense against hostile Python obfuscation or esoteric shell/``env -S`` tricks.
- No offline ``stdlib_fallback`` re-implementation of ``skill-hub`` validators (``--hub-dir`` mandatory).
- No AST control-flow or exception-propagation simulation beyond lightweight top-level import listing.
- Real security and runtime enforcement is performed by ``skill-hub`` (``shub install`` / ``shub doctor``) in an isolated sandbox.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse, ast, hashlib, json, os, re, stat, subprocess, tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NON_GOALS: tuple[str, ...] = (
    "Advisory pre-flight tool for trust = 'own' local repos, NOT an adversarial security sandbox.",
    "No defense against hostile Python obfuscation or esoteric shell/'env -S' tricks.",
    "No offline stdlib_fallback re-implementation of skill-hub validators (--hub-dir is mandatory).",
    "No AST control-flow or exception-propagation simulation beyond lightweight top-level import listing.",
    "Real security and runtime enforcement is performed by skill-hub (shub install / shub doctor) in an isolated sandbox.",
)
_CONTAM_DIRS = frozenset({
    ".venv", ".work", ".local", "node_modules", ".pytest_cache",
    ".ruff_cache", ".browser-tools", "credentials", "sessions",
})
_TEST_PARTS = frozenset({"tests", "fixtures"})
_SCRIPT_EXTS = frozenset({".py", ".pyw", ".sh", ".ps1", ".js"})
_PRESENCE_FILES = ("SKILL.md", "scripts/run.py", "requirements.lock", "skill-runtime.toml", "pyproject.toml", ".gitattributes")
_T2_REQUIRED = ("skill-runtime.toml", "requirements.lock", "scripts/run.py")
_GIT_ENV_STRIP = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
})
_STORE_CODES = {
    "files": "tree_check_failed", "skill": "skill_md_invalid", "runtime": "runtime_manifest_invalid",
    "manifest": "bundle_manifest_invalid",
}
_PEP723_RE = re.compile(r"(?m)^# /// (?P<kind>[A-Za-z0-9-]+)\r?\n(?P<body>(?:^#(?: .*)?\r?\n)+)^# ///[ \t]*$")
_SECRET_RE = re.compile(r"(?i)\bBearer[ \t]+\S+|(?:ghp|github_pat)_[A-Za-z0-9_-]+|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]+|AIza[A-Za-z0-9_-]+")


@dataclass
class _Scan:
    clean_files: list[str] = field(default_factory=list)
    contaminated: list[str] = field(default_factory=list)
    symlinks: list[str] = field(default_factory=list)
    crlf_files: list[str] = field(default_factory=list)
    bom_files: list[str] = field(default_factory=list)
    read_errors: list[tuple[str, str]] = field(default_factory=list)
    local_stems: set[str] = field(default_factory=set)


def _redact(text: str) -> str:
    return _SECRET_RE.sub("[REDACTED]", text)


def _add(items: list[dict[str, Any]], code: str, msg: str, path: str | None = None) -> None:
    items.append({"code": code, "path": _redact(path) if path is not None else None, "message": _redact(msg)})


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def _indirect(st: os.stat_result) -> bool:
    """Symlink, or a Windows junction or other reparse point."""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _matches_rel(rel: str, targets: set[str]) -> bool:
    return any(rel == t or rel.startswith(t + "/") for t in targets)


class HubUnavailable(Exception):
    pass


def _hub_source(raw: str | None) -> Path:
    if not raw or not raw.strip():
        raise HubUnavailable("--hub-dir is required")
    try:
        hub_dir = Path(raw).resolve(strict=True)
    except OSError:
        raise HubUnavailable(f"Invalid --hub-dir: {raw}") from None
    if not (hub_dir / "src" / "skill_hub" / "__init__.py").is_file():
        raise HubUnavailable(f"Missing skill_hub package at {hub_dir / 'src' / 'skill_hub'}")
    return hub_dir


def _shub(hub_dir: Path, *args: str) -> dict[str, Any]:
    """Run a read-only store command from the given checkout and return its JSON envelope."""
    env = {**os.environ, "PYTHONPATH": str(hub_dir / "src"), "PYTHONUTF8": "1"}
    try:
        proc = subprocess.run([sys.executable, "-B", "-m", "skill_hub", *args, "--json"], capture_output=True,
                              stdin=subprocess.DEVNULL, env=env, timeout=120, check=False)
        return json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise HubUnavailable(f"Cannot run skill_hub: {type(exc).__name__}") from None


def _scan_tree(target_dir: Path) -> _Scan:
    scan = _Scan()

    def visit(folder: Path) -> None:
        try:
            entries = sorted(folder.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            scan.read_errors.append((folder.relative_to(target_dir).as_posix() if folder != target_dir else ".", type(exc).__name__))
            return
        for item in entries:
            low = item.name.casefold()
            if low in (".git", "__pycache__"):
                continue
            rel, st = item.relative_to(target_dir).as_posix(), _lstat(item)
            if st is None:
                continue
            if low.startswith(".env") or (low in _CONTAM_DIRS and (stat.S_ISDIR(st.st_mode) or _indirect(st))):
                scan.contaminated.append(rel)
                continue
            if _indirect(st):
                scan.symlinks.append(rel)
            elif stat.S_ISDIR(st.st_mode):
                visit(item)
                if any(f.startswith(rel + "/") and f.endswith((".py", ".pyw")) for f in scan.clean_files):
                    scan.local_stems.add(item.name)
            elif stat.S_ISREG(st.st_mode):
                scan.clean_files.append(rel)
                if item.suffix in (".py", ".pyw"):
                    scan.local_stems.add(item.stem)
                try:
                    raw = item.read_bytes()
                except OSError as exc:
                    scan.read_errors.append((rel, type(exc).__name__))
                    continue
                if b"\x00" not in raw:
                    if raw.startswith(b"\xef\xbb\xbf"):
                        scan.bom_files.append(rel)
                    if b"\r\n" in raw:
                        scan.crlf_files.append(rel)

    visit(target_dir)
    for lst in (scan.contaminated, scan.clean_files, scan.crlf_files, scan.bom_files):
        lst.sort()
    return scan


def _check_links(target_dir: Path, scan: _Scan, blockers: list[dict[str, Any]]) -> None:
    boundary = target_dir.resolve(strict=True)
    for rel in scan.symlinks:
        try:
            resolved = (target_dir / rel).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved.is_relative_to(boundary) and _matches_rel(resolved.relative_to(boundary).as_posix(), set(scan.contaminated)):
            _add(blockers, "symlink_to_contaminated", "Symlink points to excluded or contaminated path", path=rel)


def _check_store_rules(hub_dir: Path, target_dir: Path, trust: str | None, blockers: list[dict[str, Any]]) -> None:
    """The store decides whether the folder can be installed. Nothing is re-implemented here."""
    answer = _shub(hub_dir, "check", str(target_dir), "--trust", trust or "own")
    for error in answer["errors"]:
        check, path = error.get("check"), error.get("path")
        if check is None and error["message"].startswith("Invalid arguments"):
            raise HubUnavailable("This skill-hub has no `check` command; update it first")
        code = _STORE_CODES.get(check, "store_check_failed")
        if check == "runtime" and path != "skill-runtime.toml":
            code = "runtime_lock_invalid"
        _add(blockers, code, error["message"], path=path)


def _inspect_catalog(
    hub_dir: Path, skill_name: str, target_dir: Path, skills_dir: Path | None, warnings: list[dict[str, Any]],
) -> dict[str, Any]:
    out = dict.fromkeys(("capability_id", "trust", "type", "ref", "commit", "runtime", "manifest", "platforms"), None)
    out["registered"] = False
    catalog_path = hub_dir / "catalog.toml"
    if not catalog_path.is_file():
        return out
    answer = _shub(hub_dir, "catalog", "--catalog", str(catalog_path))
    for error in answer["errors"]:
        _add(warnings, "catalog_invalid", error["message"], path="catalog.toml")
    rel_sub = target_dir.relative_to(skills_dir).as_posix() if skills_dir and target_dir.is_relative_to(skills_dir) else None
    for item in answer["results"]:
        src = item.get("source", {})
        sub = re.sub(r"^(?:\./)+", "", src.get("subpath", "").replace("\\", "/")).rstrip("/")
        if item["name"] == skill_name or src.get("skill_name") == skill_name or (rel_sub and sub == rel_sub):
            return {
                "registered": True, "capability_id": item["name"], "trust": item.get("trust"), "type": item.get("type"),
                "ref": src.get("ref"), "commit": src.get("commit"), "runtime": src.get("runtime"),
                "manifest": src.get("manifest"), "platforms": item.get("platforms"),
            }
    return out


def _safe_file(target_dir: Path, rel: str, scan: _Scan) -> bool:
    p, st = target_dir / rel, _lstat(target_dir / rel)
    if st is None:
        return False
    if not _indirect(st):
        return stat.S_ISREG(st.st_mode)
    try:
        res, bnd = p.resolve(strict=True), target_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return res.is_relative_to(bnd) and res.is_file() and not _matches_rel(res.relative_to(bnd).as_posix(), set(scan.contaminated))


def _bundle_has_skills(target_dir: Path) -> bool:
    try:
        return bool(tomllib.loads((target_dir / "skill-bundle.toml").read_text(encoding="utf-8")).get("skills"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return False


def _is_prod(rel: str) -> bool:
    return not any(p.casefold() in _TEST_PARTS for p in Path(rel).parts)


def _has_pep723_deps(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for m in _PEP723_RE.finditer(text):
        if m.group("kind") != "script":
            continue
        body = "\n".join(ln[2:] if ln.startswith("# ") else ln[1:] for ln in m.group("body").splitlines())
        try:
            deps = tomllib.loads(body).get("dependencies")
        except tomllib.TOMLDecodeError:
            continue
        if isinstance(deps, list) and any(isinstance(d, str) and d.strip() for d in deps):
            return True
    return False


def _detect_tier(target_dir: Path, scan: _Scan) -> tuple[str, str]:
    clean = set(scan.clean_files)
    if "skill-bundle.toml" in clean:
        return "T3", "Found skill-bundle.toml (MCP/bundle manifest)"
    t2 = [m for m in ("skill-runtime.toml", "requirements.lock") if m in clean]
    if "pyproject.toml" in clean:
        try:
            deps = tomllib.loads((target_dir / "pyproject.toml").read_text(encoding="utf-8")).get("project", {}).get("dependencies")
            if isinstance(deps, list) and any(isinstance(d, str) and d.strip() for d in deps):
                t2.append("pyproject.toml [project].dependencies")
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            pass
    reqs = [f for f in scan.clean_files if _is_prod(f) and Path(f).name.startswith("requirements") and f.endswith(".txt")]
    if reqs:
        t2.append(reqs[0])
    if any(_has_pep723_deps(target_dir / f) for f in scan.clean_files if _is_prod(f) and f.endswith((".py", ".pyw"))):
        t2.append("PEP 723 inline script dependencies")
    if t2:
        return "T2", "Found " + ", ".join(t2)
    scripts = [f for f in scan.clean_files if _is_prod(f) and (f.startswith("scripts/") or Path(f).suffix.lower() in _SCRIPT_EXTS)]
    if scripts:
        return "T1", f"Found {len(scripts)} production script(s) without T2 dependency manifests"
    return "T0", "Doc-only skill (no production scripts or dependency manifests)"


def _parse_imports(path: Path) -> tuple[set[str], bool]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return set(), False
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module.split(".")[0] if node.level == 0 and node.module else "." * node.level + (node.module or ""))
    return mods, True


def _analyze_python_imports(
    target_dir: Path, scan: _Scan, tier: str,
    blockers: list[dict[str, Any]], warnings: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    stdlib = sys.stdlib_module_names | {"__future__"}
    third_party: set[str] = set()
    for rel in scan.clean_files:
        if _is_prod(rel) and rel.endswith((".py", ".pyw")):
            mods, ok = _parse_imports(target_dir / rel)
            if not ok:
                _add(warnings, "python_syntax_error", "Unable to parse Python AST", path=rel)
            else:
                third_party.update(m for m in mods if not m.startswith(".") and m not in stdlib and m not in scan.local_stems)
    advisory = sorted(third_party)
    if tier == "T1" and advisory:
        _add(warnings, "advisory_third_party_imports",
             f"T1 scripts import non-stdlib modules ({', '.join(advisory)}); review at Gate A if T2 is needed")
    launcher_non_stdlib: list[str] = []
    if "scripts/run.py" in set(scan.clean_files):
        mods, ok = _parse_imports(target_dir / "scripts/run.py")
        if not ok and tier == "T2":
            _add(blockers, "t2_launcher_syntax_error", "scripts/run.py has invalid syntax", path="scripts/run.py")
        elif ok:
            launcher_non_stdlib = sorted(m for m in mods if m not in stdlib)
            if tier == "T2" and launcher_non_stdlib:
                _add(blockers, "t2_launcher_not_pure_stdlib",
                     f"T2 scripts/run.py imports non-stdlib module(s): {', '.join(launcher_non_stdlib)}", path="scripts/run.py")
    return advisory, launcher_non_stdlib


def _check_missing_and_residue(
    target_dir: Path, scan: _Scan, tier: str,
    blockers: list[dict[str, Any]], warnings: list[dict[str, Any]],
) -> tuple[list[str], dict[str, bool]]:
    present = {rel: _safe_file(target_dir, rel, scan) for rel in _PRESENCE_FILES}
    missing: list[str] = []
    if not present["SKILL.md"] and not (tier == "T3" and _bundle_has_skills(target_dir)):
        missing.append("SKILL.md")
        _add(blockers, "missing_skill_md", "Missing required SKILL.md", path="SKILL.md")
    if tier == "T2":
        for req in _T2_REQUIRED:
            if not present[req]:
                missing.append(req)
                _add(blockers, "missing_t2_file", f"T2 skill requires {req}", path=req)
    for rel in scan.clean_files:
        if Path(rel).name == "uv.lock":
            is_blk = tier == "T2" and rel == "uv.lock"
            _add(blockers if is_blk else warnings, "uv_lock_present",
                 "Remove uv.lock and use hash-pinned requirements.lock" if is_blk else "Leftover uv.lock present", path=rel)
    for items, code, label in (
        (scan.crlf_files, "crlf_line_endings", "text file(s) use CRLF line endings"),
        (scan.bom_files, "utf8_bom", "text file(s) contain a UTF-8 BOM"),
        (scan.contaminated, "contaminated_entries_present", "local dev/credential entry(s) reported metadata-only"),
    ):
        if items:
            _add(warnings, code, f"{len(items)} {label}")
    for rel, err in scan.read_errors:
        _add(warnings, "unreadable_entry", f"Could not inspect entry ({err})", path=rel)
    return missing, present


def _git_cmd(cwd: Path, args: list[str]) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    cmd = ["git", "-c", "core.quotepath=false", "--no-optional-locks", "-C", str(cwd), *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=20, check=False)
        return proc.returncode, proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""


def _strip_prefix(raw: str, prefix: str) -> str | None:
    norm = re.sub(r"^(?:\./)+", "", raw.replace("\\", "/"))
    if not prefix or prefix == ".":
        return norm or None
    return norm[len(prefix) + 1 :] if norm.startswith(prefix + "/") else None


def _parse_porcelain_z(st_out: str, rel_target: str, redact: Any) -> tuple[list[str], list[str]]:
    dirty, untracked = set(), set()
    tokens, idx = st_out.split("\0"), 0
    while idx < len(tokens):
        entry, idx = tokens[idx], idx + 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:].rstrip("/")
        if "R" in code or "C" in code:
            idx += 1
        rel = _strip_prefix(path, rel_target)
        if rel:
            (untracked if code == "??" else dirty).add(redact(rel))
    return sorted(dirty), sorted(untracked)


def _collect_git_and_baseline(target_dir: Path, blockers: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, str]]:
    non_git = {"is_git_repo": False, "state": "non_git", "dirty_files": [], "untracked_files": []}
    rc, out = _git_cmd(target_dir, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not out.strip():
        return non_git, {}
    top, resolved = Path(out.strip()).resolve(), target_dir.resolve()
    try:
        rel_target = resolved.relative_to(top).as_posix() if resolved != top else "."
    except ValueError:
        return non_git, {}
    rc_st, st_out = _git_cmd(top, ["status", "--porcelain=v1", "-z", "-uall", "--", rel_target])
    dirty, untracked = _parse_porcelain_z(st_out, rel_target, _redact) if rc_st == 0 else ([], [])
    baseline: dict[str, str] = {}
    rc_ls, ls_out = _git_cmd(top, ["ls-files", "-z", "--", rel_target])
    tracked_rels = [rel for raw_path in sorted(p for p in (ls_out.split("\0") if rc_ls == 0 else ()) if p) if (rel := _strip_prefix(raw_path, rel_target))]
    state = "dirty" if (dirty or (untracked and tracked_rels)) else ("untracked" if untracked else "clean")
    for rel in tracked_rels:
        if any(p.casefold() in _CONTAM_DIRS or p.casefold().startswith(".env") for p in Path(rel).parts):
            _add(blockers, "tracked_contaminated_file", "Tracked file is in a contaminated or .env path", path=rel)
            continue
        fp, st = target_dir / rel, _lstat(target_dir / rel)
        if st is not None and not _indirect(st) and stat.S_ISREG(st.st_mode):
            try:
                baseline[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()
            except OSError:
                pass
    return {"is_git_repo": True, "state": state, "dirty_files": dirty, "untracked_files": untracked}, baseline


def audit_target(target_dir: Path, hub_dir: Path, skills_dir: Path | None = None) -> dict[str, Any]:
    target = target_dir.resolve(strict=True)
    skill_name, blockers, warnings = target.name, [], []
    scan = _scan_tree(target)
    catalog = _inspect_catalog(hub_dir, skill_name, target, skills_dir, warnings)
    _check_links(target, scan, blockers)
    _check_store_rules(hub_dir, target, catalog["trust"], blockers)
    tier, tier_reason = _detect_tier(target, scan)
    advisory_imports, launcher_non_stdlib = _analyze_python_imports(target, scan, tier, blockers, warnings)
    missing_files, present_files = _check_missing_and_residue(target, scan, tier, blockers, warnings)
    git_info, baseline = _collect_git_and_baseline(target, blockers)
    return {
        "ok": True, "ready": len(blockers) == 0, "validator": "skill_hub",
        "target": _redact(str(target)), "skill_name": _redact(skill_name),
        "tier": tier, "tier_advisory": True, "tier_reason": _redact(tier_reason),
        "blockers": blockers, "warnings": warnings, "missing_files": missing_files,
        "present_files": present_files,
        "crlf_files": [_redact(p) for p in scan.crlf_files],
        "bom_files": [_redact(p) for p in scan.bom_files],
        "advisory_third_party_imports": advisory_imports, "launcher_non_stdlib": launcher_non_stdlib,
        "contaminated_entries": [_redact(p) for p in scan.contaminated],
        "catalog": catalog, "git": git_info, "sha256_baseline": baseline, "non_goals": list(NON_GOALS),
    }


def _format_markdown(report: dict[str, Any]) -> str:
    cat = "registered" if report["catalog"]["registered"] else "unregistered"
    lines = [
        f"## Store Readiness: `{report['skill_name']}` ({'READY' if report['ready'] else 'BLOCKED'})",
        f"- **Advisory Tier**: `{report['tier']}` ({report['tier_reason']})",
        f"- **Validator**: `{report['validator']}` | **Git**: `{report['git']['state']}` | **Catalog**: `{cat}`",
        f"- **Blockers**: {len(report['blockers'])} | **Warnings**: {len(report['warnings'])} | **Tracked SHA-256**: {len(report['sha256_baseline'])}",
    ]
    for label, key in (("Blockers", "blockers"), ("Warnings", "warnings")):
        if report[key]:
            lines.append(f"\n### {label}")
            for item in report[key]:
                loc = f" (`{item['path']}`)" if item.get("path") else ""
                lines.append(f"- **{item['code']}**{loc}: {item['message']}")
    return "\n".join(lines)


class _QuietParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _emit_error(error: str, detail: str) -> int:
    print(json.dumps({"ok": False, "ready": False, "error": error, "detail": _SECRET_RE.sub("[REDACTED]", detail)}, indent=2, ensure_ascii=True))
    return 2


def _resolve_dir(raw: str, label: str) -> tuple[Path | None, str | None]:
    try:
        resolved = Path(raw).resolve(strict=True)
    except OSError:
        return None, f"{label} not found: {raw}"
    return (resolved, None) if resolved.is_dir() else (None, f"{label} is not a directory: {raw}")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass
    parser = _QuietParser(description="Read-only store onboarding pre-flight auditor for intake-router.")
    parser.add_argument("target_dir", help="Target local skill or project directory")
    parser.add_argument("--hub-dir", default=None, help="Required path to local skill-hub repository")
    parser.add_argument("--skills-dir", default=None, help="Optional path to parent skills repository")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output")
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except ValueError as exc:
        return _emit_error("invalid_args", str(exc))
    try:
        hub_dir = _hub_source(args.hub_dir)
    except HubUnavailable as exc:
        return _emit_error("skill_hub_unavailable", str(exc))
    target_dir, err = _resolve_dir(args.target_dir, "Target directory")
    if target_dir is None:
        return _emit_error("invalid_target", err or "Invalid target")
    skills_dir: Path | None = None
    if args.skills_dir:
        skills_dir, s_err = _resolve_dir(args.skills_dir, "--skills-dir")
        if skills_dir is None:
            return _emit_error("invalid_args", s_err or "Invalid --skills-dir")
    try:
        report = audit_target(target_dir, hub_dir, skills_dir=skills_dir)
    except HubUnavailable as exc:
        return _emit_error("skill_hub_unavailable", str(exc))
    print(json.dumps(report, indent=2, ensure_ascii=True) if args.json else _format_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
