#!/usr/bin/env python3
"""Read-only store onboarding pre-flight auditor for intake-router (pure stdlib).

Delegates authoritative validation to ``skill_hub`` (``--hub-dir`` mandatory)
without mutating target repos, git locks, bytecode, or host configs.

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

import argparse, ast, hashlib, importlib, json, os, re, stat, subprocess, tomllib
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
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
_PEP723_RE = re.compile(r"(?m)^# /// (?P<kind>[A-Za-z0-9-]+)\r?\n(?P<body>(?:^#(?: .*)?\r?\n)+)^# ///[ \t]*$")
_PRELOAD_SECRET_RE = re.compile(r"(?i)\bBearer[ \t]+\S+|(?:ghp|github_pat)_[A-Za-z0-9_-]+|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]+|AIza[A-Za-z0-9_-]+")


@dataclass
class _Scan:
    clean_files: list[str] = field(default_factory=list)
    contaminated: list[str] = field(default_factory=list)
    skip_rels: set[str] = field(default_factory=set)
    symlinks: list[str] = field(default_factory=list)
    crlf_files: list[str] = field(default_factory=list)
    bom_files: list[str] = field(default_factory=list)
    read_errors: list[tuple[str, str]] = field(default_factory=list)
    local_stems: set[str] = field(default_factory=set)


def _add(items: list[dict[str, Any]], hub: Any, code: str, msg: str, path: str | None = None) -> None:
    items.append({"code": code, "path": hub.security.redact(path) if path is not None else None, "message": hub.security.redact(msg)})


def _matches_rel(rel: str, targets: set[str]) -> bool:
    return any(rel == t or rel.startswith(t + "/") for t in targets)


def _load_skill_hub(hub_dir_raw: str | None) -> tuple[Any | None, Path | None, str | None]:
    if not hub_dir_raw or not hub_dir_raw.strip():
        return None, None, "--hub-dir is required"
    try:
        hub_dir = Path(hub_dir_raw).resolve(strict=True)
    except OSError:
        return None, None, f"Invalid --hub-dir: {_PRELOAD_SECRET_RE.sub('[REDACTED]', hub_dir_raw)}"
    pkg_dir = hub_dir / "src" / "skill_hub"
    if not hub_dir.is_dir() or not (pkg_dir / "__init__.py").is_file():
        return None, None, f"Missing skill_hub package at {_PRELOAD_SECRET_RE.sub('[REDACTED]', str(pkg_dir))}"
    existing = sys.modules.get("skill_hub")
    origin = getattr(existing, "__file__", None) if existing is not None else None
    if existing is not None and (not origin or not Path(origin).resolve().is_relative_to(pkg_dir.resolve())):
        for k in [m for m in sys.modules if m == "skill_hub" or m.startswith("skill_hub.")]:
            sys.modules.pop(k, None)
    src_str = str(hub_dir / "src")
    if sys.path[:1] != [src_str]:
        sys.path.insert(0, src_str)
    try:
        root_mod = importlib.import_module("skill_hub")
        if not Path(root_mod.__file__).resolve().is_relative_to(pkg_dir.resolve()):
            return None, None, "Resolved skill_hub outside --hub-dir"
        names = ("builder", "config", "fs_ops", "models", "paths", "runtime", "security")
        return SimpleNamespace(**{n: importlib.import_module(f"skill_hub.{n}") for n in names}), hub_dir, None
    except Exception as exc:
        return None, None, f"Failed to import skill_hub: {type(exc).__name__}"


def _scan_tree(hub: Any, target_dir: Path) -> _Scan:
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
            rel, st = item.relative_to(target_dir).as_posix(), hub.fs_ops.info(item)
            if st is None:
                continue
            if low.startswith(".env") or (low in _CONTAM_DIRS and (stat.S_ISDIR(st.st_mode) or hub.fs_ops.indirect(st))):
                scan.contaminated.append(rel)
                if not (low.startswith(".env") and hub.builder.dev_ignored(item.name)):
                    scan.skip_rels.add(rel)
                continue
            if hub.fs_ops.indirect(st):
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


def _walk_clean_subtrees(
    hub: Any, target_dir: Path, boundary: Path, folder: Path,
    skip_rels: set[str], ancestors: set[Path], blockers: list[dict[str, Any]],
) -> None:
    try:
        entries = sorted(folder.iterdir(), key=lambda p: p.name)
    except OSError:
        _add(blockers, hub, "tree_check_failed", "Cannot safely inspect source tree",
             path=folder.relative_to(target_dir).as_posix() if folder != target_dir else None)
        return
    for item in entries:
        rel = item.relative_to(target_dir).as_posix()
        if hub.builder.dev_ignored(item.name) or rel in skip_rels:
            continue
        st = hub.fs_ops.info(item)
        try:
            hub.models.require(st is not None, 5, "Cannot safely inspect source tree")
            if hub.fs_ops.indirect(st):
                tgt = item.resolve(strict=True)
                hub.models.require(tgt.is_relative_to(boundary) and tgt.is_file(), 5, "Unsafe source link")
                trel = tgt.relative_to(boundary).as_posix()
                hub.models.require(
                    not any(hub.builder.dev_ignored(p) for p in tgt.relative_to(boundary).parts)
                    and not _matches_rel(trel, skip_rels), 5, "Link to excluded development file",
                )
            if not hub.fs_ops.indirect(st) and stat.S_ISDIR(st.st_mode):
                hub.security.lint_text(rel, document=True)
                if item in ancestors:
                    _walk_clean_subtrees(hub, target_dir, boundary, item, skip_rels, ancestors, blockers)
                else:
                    hub.builder.tree_check(item, dev=True, lint=True, link_root=target_dir)
            else:
                hub.models.require(hub.fs_ops.indirect(st) or stat.S_ISREG(st.st_mode), 5, "Invalid source file")
                hub.security.lint_text(rel, document=True)
                hub.security.lint_bytes(item.read_bytes())
        except (hub.models.HubError, OSError, RuntimeError) as exc:
            _add(blockers, hub, "tree_check_failed",
                 str(exc) if isinstance(exc, hub.models.HubError) else "Cannot safely inspect source tree", path=rel)


def _run_tree_check(hub: Any, target_dir: Path, scan: _Scan, blockers: list[dict[str, Any]]) -> None:
    boundary = target_dir.resolve(strict=True)
    for rel in scan.symlinks:
        try:
            resolved = (target_dir / rel).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved.is_relative_to(boundary):
            trel = resolved.relative_to(boundary).as_posix()
            if _matches_rel(trel, scan.skip_rels) or any(p.casefold().startswith(".env") for p in Path(trel).parts):
                _add(blockers, hub, "symlink_to_contaminated", "Symlink points to excluded or contaminated path", path=rel)
                scan.skip_rels.add(rel)
    venv = target_dir / ".venv"
    if not scan.skip_rels or (scan.skip_rels == {".venv"} and not hub.fs_ops.indirect(hub.fs_ops.info(venv)) and (venv / "pyvenv.cfg").is_file()):
        try:
            hub.builder.tree_check(target_dir, dev=True, lint=True, venv=venv if scan.skip_rels else None)
        except (hub.models.HubError, OSError) as exc:
            _add(blockers, hub, "tree_check_failed", str(exc))
        return
    ancestors: set[Path] = {target_dir}
    for rel in scan.skip_rels:
        cur = (target_dir / rel).parent
        while cur != target_dir and cur.is_relative_to(target_dir):
            ancestors.add(cur)
            cur = cur.parent
    _walk_clean_subtrees(hub, target_dir, boundary, target_dir, scan.skip_rels, ancestors, blockers)


def _inspect_catalog(
    hub: Any, hub_dir: Path, skill_name: str, target_dir: Path, skills_dir: Path | None, warnings: list[dict[str, Any]],
) -> dict[str, Any]:
    out = dict.fromkeys(("capability_id", "trust", "type", "ref", "commit", "runtime", "manifest", "platforms"), None)
    out["registered"] = False
    catalog_path = hub_dir / "catalog.toml"
    if not catalog_path.is_file():
        return out
    try:
        caps = hub.config.catalog(catalog_path)
    except (hub.models.HubError, OSError) as exc:
        _add(warnings, hub, "catalog_invalid", str(exc), path="catalog.toml")
        return out
    rel_sub = target_dir.relative_to(skills_dir).as_posix() if skills_dir and target_dir.is_relative_to(skills_dir) else None
    for cap_id, item in caps.items():
        src = item.get("source", {})
        sub = re.sub(r"^(?:\./)+", "", src.get("subpath", "").replace("\\", "/")).rstrip("/")
        if cap_id == skill_name or src.get("skill_name") == skill_name or (rel_sub and sub == rel_sub):
            return {
                "registered": True, "capability_id": cap_id, "trust": item.get("trust"), "type": item.get("type"),
                "ref": src.get("ref"), "commit": src.get("commit"), "runtime": src.get("runtime"),
                "manifest": src.get("manifest"), "platforms": item.get("platforms"),
            }
    return out


def _safe_file(hub: Any, target_dir: Path, rel: str, scan: _Scan) -> bool:
    p, st = target_dir / rel, hub.fs_ops.info(target_dir / rel)
    if st is None:
        return False
    if not hub.fs_ops.indirect(st):
        return stat.S_ISREG(st.st_mode)
    try:
        res, bnd = p.resolve(strict=True), target_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return res.is_relative_to(bnd) and res.is_file() and not _matches_rel(res.relative_to(bnd).as_posix(), scan.skip_rels)


def _try_hub(hub: Any, blockers: list[dict[str, Any]], code: str, path: str, fn: Any, *args: Any, **kw: Any) -> Any:
    try:
        return fn(*args, **kw)
    except (hub.models.HubError, OSError) as exc:
        _add(blockers, hub, code, str(exc), path=path)
        return None


def _validate_contracts(
    hub: Any, target_dir: Path, skill_name: str, catalog: dict[str, Any], scan: _Scan, blockers: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if _safe_file(hub, target_dir, "SKILL.md", scan):
        _try_hub(hub, blockers, "skill_md_invalid", "SKILL.md", hub.config.check_skill, target_dir, skill_name)
    if _safe_file(hub, target_dir, "skill-runtime.toml", scan):
        spec = _try_hub(hub, blockers, "runtime_manifest_invalid", "skill-runtime.toml",
                        hub.config.runtime_manifest, target_dir / "skill-runtime.toml")
        if spec is not None:
            _try_hub(hub, blockers, "runtime_lock_invalid", spec["lock"],
                     lambda: hub.runtime.validate_lock(target_dir, hub.paths.inside(target_dir, spec["lock"])))
    elif _safe_file(hub, target_dir, "requirements.lock", scan):
        _try_hub(hub, blockers, "runtime_lock_invalid", "requirements.lock",
                 lambda: hub.runtime.validate_lock(target_dir, hub.paths.inside(target_dir, "requirements.lock")))
    if not _safe_file(hub, target_dir, "skill-bundle.toml", scan):
        return None
    trust = catalog["trust"] if catalog.get("trust") in ("own", "third_party") else "own"
    bundle = _try_hub(hub, blockers, "bundle_manifest_invalid", "skill-bundle.toml",
                      hub.config.manifest, target_dir / "skill-bundle.toml", skill_name, trust, local_roots=(target_dir,))
    for entry in (bundle or {}).get("skills", []):
        _try_hub(hub, blockers, "bundle_skill_invalid", entry["path"],
                 lambda e=entry: hub.config.check_skill(hub.paths.inside(target_dir, e["path"]), e["name"]))
    return bundle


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
    hub: Any, target_dir: Path, scan: _Scan, tier: str,
    blockers: list[dict[str, Any]], warnings: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    stdlib = sys.stdlib_module_names | {"__future__"}
    third_party: set[str] = set()
    for rel in scan.clean_files:
        if _is_prod(rel) and rel.endswith((".py", ".pyw")):
            mods, ok = _parse_imports(target_dir / rel)
            if not ok:
                _add(warnings, hub, "python_syntax_error", "Unable to parse Python AST", path=rel)
            else:
                third_party.update(m for m in mods if not m.startswith(".") and m not in stdlib and m not in scan.local_stems)
    advisory = sorted(third_party)
    if tier == "T1" and advisory:
        _add(warnings, hub, "advisory_third_party_imports",
             f"T1 scripts import non-stdlib modules ({', '.join(advisory)}); review at Gate A if T2 is needed")
    launcher_non_stdlib: list[str] = []
    if "scripts/run.py" in set(scan.clean_files):
        mods, ok = _parse_imports(target_dir / "scripts/run.py")
        if not ok and tier == "T2":
            _add(blockers, hub, "t2_launcher_syntax_error", "scripts/run.py has invalid syntax", path="scripts/run.py")
        elif ok:
            launcher_non_stdlib = sorted(m for m in mods if m not in stdlib)
            if tier == "T2" and launcher_non_stdlib:
                _add(blockers, hub, "t2_launcher_not_pure_stdlib",
                     f"T2 scripts/run.py imports non-stdlib module(s): {', '.join(launcher_non_stdlib)}", path="scripts/run.py")
    return advisory, launcher_non_stdlib


def _check_missing_and_residue(
    hub: Any, target_dir: Path, scan: _Scan, tier: str,
    bundle: dict[str, Any] | None, blockers: list[dict[str, Any]], warnings: list[dict[str, Any]],
) -> tuple[list[str], dict[str, bool]]:
    present = {rel: _safe_file(hub, target_dir, rel, scan) for rel in _PRESENCE_FILES}
    missing: list[str] = []
    if not present["SKILL.md"] and not (tier == "T3" and bundle and bundle.get("skills")):
        missing.append("SKILL.md")
        _add(blockers, hub, "missing_skill_md", "Missing required SKILL.md", path="SKILL.md")
    if tier == "T2":
        for req in _T2_REQUIRED:
            if not present[req]:
                missing.append(req)
                _add(blockers, hub, "missing_t2_file", f"T2 skill requires {req}", path=req)
    for rel in scan.clean_files:
        if Path(rel).name == "uv.lock":
            is_blk = tier == "T2" and rel == "uv.lock"
            _add(blockers if is_blk else warnings, hub, "uv_lock_present",
                 "Remove uv.lock and use hash-pinned requirements.lock" if is_blk else "Leftover uv.lock present", path=rel)
    for items, code, label in (
        (scan.crlf_files, "crlf_line_endings", "text file(s) use CRLF line endings"),
        (scan.bom_files, "utf8_bom", "text file(s) contain a UTF-8 BOM"),
        (scan.contaminated, "contaminated_entries_present", "local dev/credential entry(s) reported metadata-only"),
    ):
        if items:
            _add(warnings, hub, code, f"{len(items)} {label}")
    for rel, err in scan.read_errors:
        _add(warnings, hub, "unreadable_entry", f"Could not inspect entry ({err})", path=rel)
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


def _collect_git_and_baseline(hub: Any, target_dir: Path, blockers: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, str]]:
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
    dirty, untracked = _parse_porcelain_z(st_out, rel_target, hub.security.redact) if rc_st == 0 else ([], [])
    baseline: dict[str, str] = {}
    rc_ls, ls_out = _git_cmd(top, ["ls-files", "-z", "--", rel_target])
    tracked_rels = [rel for raw_path in sorted(p for p in (ls_out.split("\0") if rc_ls == 0 else ()) if p) if (rel := _strip_prefix(raw_path, rel_target))]
    state = "dirty" if (dirty or (untracked and tracked_rels)) else ("untracked" if untracked else "clean")
    for rel in tracked_rels:
        if any(p.casefold() in _CONTAM_DIRS or p.casefold().startswith(".env") for p in Path(rel).parts):
            _add(blockers, hub, "tracked_contaminated_file", "Tracked file is in a contaminated or .env path", path=rel)
            continue
        fp, st = target_dir / rel, hub.fs_ops.info(target_dir / rel)
        if st is not None and not hub.fs_ops.indirect(st) and stat.S_ISREG(st.st_mode):
            try:
                baseline[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()
            except OSError:
                pass
    return {"is_git_repo": True, "state": state, "dirty_files": dirty, "untracked_files": untracked}, baseline


def audit_target(target_dir: Path, hub_dir: Path, hub: Any, skills_dir: Path | None = None) -> dict[str, Any]:
    target = target_dir.resolve(strict=True)
    skill_name, blockers, warnings = target.name, [], []
    scan = _scan_tree(hub, target)
    catalog = _inspect_catalog(hub, hub_dir, skill_name, target, skills_dir, warnings)
    _run_tree_check(hub, target, scan, blockers)
    bundle = _validate_contracts(hub, target, skill_name, catalog, scan, blockers)
    tier, tier_reason = _detect_tier(target, scan)
    advisory_imports, launcher_non_stdlib = _analyze_python_imports(hub, target, scan, tier, blockers, warnings)
    missing_files, present_files = _check_missing_and_residue(hub, target, scan, tier, bundle, blockers, warnings)
    git_info, baseline = _collect_git_and_baseline(hub, target, blockers)
    return {
        "ok": True, "ready": len(blockers) == 0, "validator": "skill_hub",
        "target": hub.security.redact(str(target)), "skill_name": hub.security.redact(skill_name),
        "tier": tier, "tier_advisory": True, "tier_reason": hub.security.redact(tier_reason),
        "blockers": blockers, "warnings": warnings, "missing_files": missing_files,
        "present_files": present_files,
        "crlf_files": [hub.security.redact(p) for p in scan.crlf_files],
        "bom_files": [hub.security.redact(p) for p in scan.bom_files],
        "advisory_third_party_imports": advisory_imports, "launcher_non_stdlib": launcher_non_stdlib,
        "contaminated_entries": [hub.security.redact(p) for p in scan.contaminated],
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
    print(json.dumps({"ok": False, "ready": False, "error": error, "detail": _PRELOAD_SECRET_RE.sub("[REDACTED]", detail)}, indent=2, ensure_ascii=True))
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
    hub, hub_dir, hub_err = _load_skill_hub(args.hub_dir)
    if hub is None or hub_dir is None:
        return _emit_error("skill_hub_unavailable", hub_err or "skill_hub could not be loaded")
    target_dir, err = _resolve_dir(args.target_dir, "Target directory")
    if target_dir is None:
        return _emit_error("invalid_target", err or "Invalid target")
    skills_dir: Path | None = None
    if args.skills_dir:
        skills_dir, s_err = _resolve_dir(args.skills_dir, "--skills-dir")
        if skills_dir is None:
            return _emit_error("invalid_args", s_err or "Invalid --skills-dir")
    report = audit_target(target_dir, hub_dir, hub, skills_dir=skills_dir)
    print(json.dumps(report, indent=2, ensure_ascii=True) if args.json else _format_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
