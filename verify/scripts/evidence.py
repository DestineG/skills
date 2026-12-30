#!/usr/bin/env python3
"""evidence.py - run a repo's verification checks and record machine-captured evidence.

Reads <repo>/.agents/verify.toml (schema below) and/or ad-hoc --cmd NAME=COMMAND
entries, runs every check, and writes one JSON evidence file to
<repo>/<evidence.dir>/<timestamp>-<sha>.json. Agents must quote this file instead
of claiming results from memory.

.agents/verify.toml (version 1)
    version = 1
    [evidence]
    dir = ".agents/evidence"      # default
    max_tail_lines = 40           # default
    [docs]
    check_after_verify = true     # hint for the verify skill (repo-docs check.py)
    [[checks]]
    name = "unit-tests"           # required, unique
    cmd = ["uv", "run", "pytest"] # required: list[str] (no shell) or str
    timeout_sec = 120             # default 120
    required = true               # default true
    # cwd = "."                   # optional, relative to repo
    # max_duration_ms = 60000     # optional budget; exceeding it => FAIL
    # shell = false               # str cmd only: run through the shell when true

CLI
    evidence.py [--repo PATH] [--config PATH] [--cmd NAME=COMMAND ...] [--json]

Exit codes: 0 all required checks passed | 1 a required check failed | 2 usage/config error

Pure standard library, Python 3.11+.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 11):  # pragma: no cover
    sys.stderr.write("evidence.py requires Python 3.11+ (tomllib)\n")
    raise SystemExit(2)

import argparse
import datetime as _dt
import fnmatch
import json
import os
import re
import shlex
import subprocess
import time
import tomllib
from pathlib import Path
from shutil import which

SCHEMA = "agent-env/verify-evidence@1"
EXIT_PASS, EXIT_FAIL, EXIT_USAGE = 0, 1, 2
IS_WIN = os.name == "nt"
DEFAULT_TIMEOUT = 120
DEFAULT_TAIL = 40
DEFAULT_EVIDENCE_DIR = ".agents/evidence"
TEST_DIR_NAMES = {"test", "tests", "__tests__", "spec", "specs", "testing"}
TEST_FILE_GLOBS = ("test_*.py", "*_test.py", "*.test.*", "*.spec.*", "*_test.go", "*_spec.rb",
                   "*Test.java", "*Tests.cs", "conftest.py")
SECRET_RE = re.compile(
    r"(?i)\b([A-Z0-9_\-]*(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|private[_-]?key)[A-Z0-9_\-]*)"
    r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
)


class UsageError(Exception):
    pass


# --------------------------------------------------------------------------- config

def load_config(path: Path) -> dict:
    try:
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise UsageError(f"{path}: invalid TOML: {e}") from None
    errs: list[str] = []
    ver = cfg.get("version")
    if type(ver) is not int or ver != 1:
        errs.append("version must be integer 1")
    ev = cfg.get("evidence", {})
    if not isinstance(ev, dict):
        errs.append("[evidence] must be a table")
        ev = {}
    if "dir" in ev and (not isinstance(ev["dir"], str) or not ev["dir"].strip()):
        errs.append("evidence.dir must be a non-empty string")
    if "max_tail_lines" in ev and (type(ev["max_tail_lines"]) is not int or ev["max_tail_lines"] <= 0):
        errs.append("evidence.max_tail_lines must be a positive integer")
    docs = cfg.get("docs", {})
    if not isinstance(docs, dict):
        errs.append("[docs] must be a table")
    elif "check_after_verify" in docs and not isinstance(docs["check_after_verify"], bool):
        errs.append("docs.check_after_verify must be a boolean")
    checks = cfg.get("checks", [])
    if not isinstance(checks, list):
        errs.append("[[checks]] must be an array of tables")
        checks = []
    for i, c in enumerate(checks):
        errs += validate_check(c, f"checks[{i}]")
    if errs:
        raise UsageError(f"{path}: invalid verify.toml:\n  " + "\n  ".join(errs))
    return cfg


def validate_check(c, where: str) -> list[str]:
    errs = []
    if not isinstance(c, dict):
        return [f"{where} must be a table"]
    if not isinstance(c.get("name"), str) or not c["name"].strip():
        errs.append(f"{where}.name must be a non-empty string")
    cmd = c.get("cmd")
    if isinstance(cmd, list):
        if not cmd or not all(isinstance(x, str) for x in cmd) or not cmd[0].strip():
            errs.append(f"{where}.cmd list must be a non-empty list[str] with a non-blank program")
    elif isinstance(cmd, str):
        if not cmd.strip():
            errs.append(f"{where}.cmd must not be empty")
    else:
        errs.append(f"{where}.cmd must be a list of strings or a string")
    t = c.get("timeout_sec", DEFAULT_TIMEOUT)
    if isinstance(t, bool) or not isinstance(t, (int, float)) or t <= 0:
        errs.append(f"{where}.timeout_sec must be a positive number")
    if not isinstance(c.get("required", True), bool):
        errs.append(f"{where}.required must be a boolean")
    if "cwd" in c and (not isinstance(c["cwd"], str) or not c["cwd"].strip()):
        errs.append(f"{where}.cwd must be a non-empty string")
    if "max_duration_ms" in c:
        m = c["max_duration_ms"]
        if isinstance(m, bool) or not isinstance(m, int) or m <= 0:
            errs.append(f"{where}.max_duration_ms must be a positive integer")
    if not isinstance(c.get("shell", False), bool):
        errs.append(f"{where}.shell must be a boolean")
    return errs


def parse_cmd_arg(s: str) -> dict:
    if "=" not in s:
        raise UsageError(f"--cmd expects NAME=COMMAND, got: {s!r}")
    name, cmd = s.split("=", 1)
    if not name.strip() or not cmd.strip():
        raise UsageError(f"--cmd expects NAME=COMMAND, got: {s!r}")
    return {"name": name.strip(), "cmd": cmd.strip()}


# --------------------------------------------------------------------------- git

def git(repo: Path, *args: str) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", "-c", "core.quotepath=false", "-C", os.fspath(repo), *args],
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    except (FileNotFoundError, OSError):
        return 127, ""
    return r.returncode, r.stdout


def git_info(repo: Path) -> dict:
    rc, top = git(repo, "rev-parse", "--show-toplevel")
    if rc != 0:
        return {"is_repo": False, "head": None, "branch": None, "dirty": None, "changed_files": []}
    _, head = git(repo, "rev-parse", "--verify", "-q", "HEAD")
    _, branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _, status = git(repo, "status", "--porcelain=v1", "-z", "-uall")
    changed = []
    tokens = status.split("\0")
    i = 0
    while i < len(tokens):
        ent = tokens[i]
        i += 1
        if len(ent) < 4:
            continue
        changed.append(ent[3:])
        if ent[0] in "RC":
            i += 1  # -z rename/copy: the next token is the original path
    return {"is_repo": True, "head": head.strip() or None, "branch": branch.strip() or None,
            "dirty": bool(changed), "changed_files": changed}


def is_test_path(p: str) -> bool:
    parts = p.replace("\\", "/").split("/")
    if any(seg.lower() in TEST_DIR_NAMES for seg in parts[:-1]):
        return True
    base = parts[-1]
    return any(fnmatch.fnmatchcase(base, g) for g in TEST_FILE_GLOBS)


def evidence_ignored(repo: Path, ev_dir: str, is_repo: bool) -> bool | None:
    if not is_repo:
        return None
    probe = (ev_dir.rstrip("/\\") + "/probe.json").replace("\\", "/")
    rc, _ = git(repo, "check-ignore", "-q", "--no-index", probe)
    return rc == 0


# --------------------------------------------------------------------------- run

def redact(text: str) -> str:
    return SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)


def tail(data: bytes, n: int) -> str:
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    lines = text.rstrip("\n").split("\n") if text.strip() else []
    return redact("\n".join(lines[-n:]))


def kill_tree(proc: subprocess.Popen) -> None:
    if IS_WIN:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    try:
        proc.kill()
    except OSError:
        pass


def build_argv(check: dict):
    """Return (argv_or_string, shell)."""
    cmd = check["cmd"]
    if isinstance(cmd, list):
        argv = list(cmd)
        if not os.path.isabs(argv[0]) and os.sep not in argv[0] and "/" not in argv[0]:
            argv[0] = which(argv[0]) or argv[0]
        return argv, False
    if check.get("shell"):
        return cmd, True
    if IS_WIN:
        return resolve_win_cmdline(cmd), False  # CreateProcess parses the rest natively
    argv = shlex.split(cmd)
    argv[0] = which(argv[0]) or argv[0]
    return argv, False


def resolve_win_cmdline(cmd: str) -> str:
    """Resolve the program token via PATH/PATHEXT (npm -> npm.CMD) and re-quote it."""
    s = cmd.lstrip()
    if s.startswith('"'):
        end = s.find('"', 1)
        if end == -1:
            return cmd
        prog, rest = s[1:end], s[end + 1:]
    else:
        parts = s.split(None, 1)
        prog = parts[0]
        rest = (" " + parts[1]) if len(parts) > 1 else ""
    if os.path.isabs(prog) or "\\" in prog or "/" in prog:
        resolved = prog
    else:
        resolved = which(prog) or prog
    return f'"{resolved}"{rest}'


def run_check(repo: Path, check: dict, tail_lines: int) -> dict:
    timeout = check.get("timeout_sec", DEFAULT_TIMEOUT)
    budget = check.get("max_duration_ms")
    cwd = (repo / check["cwd"]).resolve() if check.get("cwd") else repo
    rec = {
        "name": check["name"], "cmd": check["cmd"], "cwd": os.fspath(cwd),
        "required": check.get("required", True), "timeout_sec": timeout, "max_duration_ms": budget,
        "exit_code": None, "duration_ms": None, "timed_out": False, "budget_exceeded": False,
        "start_error": None, "stdout_tail": "", "stderr_tail": "", "status": "ERROR",
    }
    argv, shell = build_argv(check)
    t0 = time.perf_counter()
    try:
        proc = subprocess.Popen(argv, cwd=os.fspath(cwd), shell=shell, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except (OSError, ValueError) as e:
        rec["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        rec["start_error"] = f"{type(e).__name__}: {e}"
        return rec
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = b"", b""
        rec["timed_out"] = True
    dur = int((time.perf_counter() - t0) * 1000)
    rec["duration_ms"] = dur
    rec["exit_code"] = None if rec["timed_out"] else proc.returncode
    rec["stdout_tail"] = tail(out or b"", tail_lines)
    rec["stderr_tail"] = tail(err or b"", tail_lines)
    rec["budget_exceeded"] = bool(budget) and dur > budget
    if rec["timed_out"]:
        rec["status"] = "TIMEOUT"
    elif rec["exit_code"] != 0 or rec["budget_exceeded"]:
        rec["status"] = "FAIL"
    else:
        rec["status"] = "PASS"
    return rec


# --------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="evidence.py", description="Run verification checks and record evidence.")
    ap.add_argument("--repo", default=".", help="repository root (default: cwd)")
    ap.add_argument("--config", help="verify.toml path (default: <repo>/.agents/verify.toml)")
    ap.add_argument("--cmd", action="append", default=[], metavar="NAME=COMMAND",
                    help="ad-hoc check (repeatable); overrides a config check with the same name")
    ap.add_argument("--json", action="store_true", help="print the evidence JSON to stdout")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return EXIT_PASS if e.code in (0, None) else EXIT_USAGE
    try:
        return run(args)
    except UsageError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE


def run(args) -> int:
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        raise UsageError(f"repo not found: {repo}")
    cfg_path = Path(args.config).resolve() if args.config else repo / ".agents" / "verify.toml"
    cfg: dict = {}
    source = []
    if cfg_path.is_file():
        cfg = load_config(cfg_path)
        source.append(os.fspath(cfg_path))
    elif args.config:
        raise UsageError(f"config not found: {cfg_path}")
    checks = {c["name"]: c for c in cfg.get("checks", [])}
    if len(checks) != len(cfg.get("checks", [])):
        raise UsageError("duplicate check names in verify.toml")
    for s in args.cmd:
        c = parse_cmd_arg(s)
        checks[c["name"]] = c
    if args.cmd:
        source.append("--cmd")
    if not checks:
        raise UsageError("no checks: create .agents/verify.toml or pass --cmd NAME=COMMAND "
                         "(take the real commands from AGENTS.md)")
    ev = cfg.get("evidence", {})
    ev_dir = ev.get("dir", DEFAULT_EVIDENCE_DIR)
    tail_lines = ev.get("max_tail_lines", DEFAULT_TAIL)

    g = git_info(repo)
    for c in checks.values():
        if c.get("cwd"):
            cwd = (repo / c["cwd"]).resolve()
            if cwd != repo and repo not in cwd.parents:
                raise UsageError(f"check '{c['name']}': cwd escapes the repo: {c['cwd']}")
            if not cwd.is_dir():
                raise UsageError(f"check '{c['name']}': cwd does not exist: {c['cwd']}")
    results = [run_check(repo, c, tail_lines) for c in checks.values()]
    req_failed = [r["name"] for r in results if r["required"] and r["status"] != "PASS"]
    ignored = evidence_ignored(repo, ev_dir, g["is_repo"])
    warnings = []
    if ignored is False:
        warnings.append(f"{ev_dir}/ is NOT git-ignored; add it to .gitignore (not changed automatically)")
    changed_tests = [p for p in g["changed_files"] if is_test_path(p)]
    if changed_tests:
        warnings.append("test files changed in the working tree; declare this explicitly in the report")
    now = _dt.datetime.now(_dt.timezone.utc)
    doc = {
        "schema": SCHEMA,
        "created_at": now.isoformat(timespec="seconds"),
        "repo": os.fspath(repo),
        "config": source,
        "git": {"is_repo": g["is_repo"], "head": g["head"], "branch": g["branch"], "dirty": g["dirty"]},
        "changed_files": g["changed_files"],
        "changed_test_files": changed_tests,
        "docs_check_after_verify": bool(cfg.get("docs", {}).get("check_after_verify", True)),
        "checks": results,
        "summary": {
            "total": len(results),
            "passed": sum(r["status"] == "PASS" for r in results),
            "failed": sum(r["status"] != "PASS" for r in results),
            "required_failed": req_failed,
            "verdict": "FAIL" if req_failed else "PASS",
        },
        "evidence_dir_ignored": ignored,
        "warnings": warnings,
    }
    out_dir = (repo / ev_dir).resolve()
    sha = (g["head"] or "nogit")[:12]
    out_path = out_dir / f"{now.strftime('%Y%m%dT%H%M%SZ')}-{sha}.json"
    n = 1
    while out_path.exists():
        n += 1
        out_path = out_dir / f"{now.strftime('%Y%m%dT%H%M%SZ')}-{sha}-{n}.json"
    doc["evidence_file"] = os.fspath(out_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes((json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))

    if args.json:
        print(json.dumps(doc, indent=2, ensure_ascii=False))
    else:
        for r in results:
            extra = []
            if r["timed_out"]:
                extra.append(f"timed out after {r['timeout_sec']}s")
            if r["budget_exceeded"]:
                extra.append(f"budget {r['max_duration_ms']}ms exceeded")
            if r["start_error"]:
                extra.append(r["start_error"])
            req = "" if r["required"] else " (optional)"
            print(f"[{r['status']:<7}] {r['name']}{req}: exit={r['exit_code']} {r['duration_ms']}ms"
                  + (f"  ({'; '.join(extra)})" if extra else ""))
        for w in warnings:
            print(f"WARN: {w}")
        if changed_tests:
            print("changed test files: " + ", ".join(changed_tests))
        print(f"verdict: {doc['summary']['verdict']}  evidence: {out_path}")
    return EXIT_FAIL if req_failed else EXIT_PASS


if __name__ == "__main__":
    sys.exit(main())
