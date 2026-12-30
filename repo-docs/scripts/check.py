#!/usr/bin/env python3
"""check.py - Zero-token deterministic drift & health checker for repo-docs.

Pure Python 3.11+ standard library (zero third-party dependencies, no PyYAML).

Usage:
  check.py [--repo PATH] [--drift-threshold N] [--json]

Exit codes:
  0  all checks passed (OK / INFO / WARN only; no FAIL)
  1  one or more FAIL checks (broken links, over line budget, invalid verify.toml,
     malformed frontmatter, or anchor drift >= drift_threshold)
  2  invalid CLI arguments or repository path
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 11):  # pragma: no cover
    sys.stderr.write(
        "check.py requires Python 3.11+ (tomllib). "
        "Try: uv run --python 3.11 python check.py --repo .\n"
    )
    raise SystemExit(2)

import argparse
import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2
AGENTS_MAX_LINES = 60
DOC_MAX_LINES = 120
CLAUDE_WARN_LINES = 30
DEFAULT_DRIFT_THRESHOLD = 5
BOM = b"\xef\xbb\xbf"

SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
DOMAIN_SEG_RE = re.compile(
    r"^[A-Za-z0-9-]+\.(?:com|org|net|io|dev|ai|sh|edu|gov|co|app|me|xyz|cn|uk|de|jp|gg|tv|info)$",
    re.IGNORECASE,
)
SAFE_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
UNICODE_SEG_BAD_RE = re.compile(r"[\s<>\{\}\*\?\$|\"'()\[\];,=:]")
FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\n]+)\)")
LINE_SUFFIX_RE = re.compile(r"(?::\d+(?:-\d+)?|#L\d+(?:-L\d+)?)$")

STRICT_REPO_DIRS = frozenset({
    "src", "lib", "pkg", "pkgs", "packages", "cmd", "internal",
    "docs", "tests", "scripts", "templates", "crates",
    ".agents", ".github",
})
KNOWN_FILE_EXTS = frozenset({
    "py", "pyi", "ts", "tsx", "js", "jsx", "mjs", "cjs", "md", "mdx",
    "toml", "yaml", "yml", "json", "jsonc", "sh", "bash", "zsh",
    "ps1", "cmd", "bat", "rs", "go", "java", "kt", "scala",
    "c", "h", "cc", "cpp", "hpp", "cs", "rb", "php", "swift",
    "css", "scss", "less", "html", "htm", "xml", "svg", "sql",
    "txt", "ini", "cfg", "conf", "tmpl", "tpl", "lock", "mk",
})
IGNORE_FIRST_SEGS = frozenset({
    "application", "text", "image", "audio", "video", "font", "multipart",
    "message", "model", "origin", "upstream", "refs", "heads", "tags", "remotes",
})
RUNTIME_IGNORED_PREFIXES = (".agents/evidence", ".git")


@dataclass
class CheckResult:
    level: str   # OK | INFO | WARN | FAIL
    check: str
    target: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "level": self.level,
            "check": self.check,
            "target": self.target,
            "message": self.message,
        }


# --------------------------------------------------------------------------- helpers

def rel_posix(path: Path, repo: Path) -> str:
    try:
        return path.relative_to(repo).as_posix()
    except ValueError:
        return path.as_posix()


def read_text_file(path: Path) -> tuple[str | None, bool, str | None]:
    """Return (text_lf, had_bom, error)."""
    try:
        raw = path.read_bytes()
    except OSError as e:
        return None, False, f"cannot read file: {e}"
    had_bom = raw.startswith(BOM)
    if had_bom:
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        return None, had_bom, f"not valid UTF-8: {e}"
    return text.replace("\r\n", "\n"), had_bom, None


def strip_inline_comment(val: str) -> str:
    in_quote: str | None = None
    for i, ch in enumerate(val):
        if in_quote:
            if ch == in_quote:
                in_quote = None
        elif ch in ("'", '"'):
            in_quote = ch
        elif ch == "#" and (i == 0 or val[i - 1].isspace()):
            return val[:i].rstrip()
    return val.strip()


def unquote(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def parse_inline_list(raw: str) -> tuple[list[str] | None, str | None]:
    if not raw.endswith("]"):
        return None, f"unclosed inline list: {raw}"
    inner = raw[1:-1].strip()
    if not inner:
        return [], None
    items: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    for ch in inner:
        if in_quote:
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
        elif ch in ("'", '"'):
            in_quote = ch
            buf.append(ch)
        elif ch == ",":
            item = unquote("".join(buf).strip())
            if item:
                items.append(item)
            buf = []
        else:
            buf.append(ch)
    if in_quote:
        return None, f"unterminated quote in inline list: {raw}"
    tail = unquote("".join(buf).strip())
    if tail:
        items.append(tail)
    return items, None


def parse_frontmatter(text: str) -> tuple[dict | None, str, str | None]:
    """Parse lightweight YAML frontmatter using stdlib only.

    Returns (data_or_none, body_without_frontmatter, error_or_none).
    """
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None, text, None
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end_idx is None:
        return None, text, "unterminated YAML frontmatter (missing closing ---)"
    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1:])
    data: dict[str, object] = {}
    current_list_key: str | None = None
    for ln in fm_lines:
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m_item = re.match(r"^[ \t]*-[ \t]+(.*)$", ln)
        if m_item and current_list_key is not None:
            val = unquote(strip_inline_comment(m_item.group(1)))
            if val:
                lst = data[current_list_key]
                if isinstance(lst, list):
                    lst.append(val)
            continue
        m_kv = re.match(r"^([A-Za-z_][\w-]*)[ \t]*:(.*)$", ln)
        if not m_kv:
            current_list_key = None
            continue
        key = m_kv.group(1)
        raw_val = strip_inline_comment(m_kv.group(2).strip())
        if raw_val == "":
            data[key] = []
            current_list_key = key
        elif raw_val.startswith("["):
            items, err = parse_inline_list(raw_val)
            if err:
                return None, body, err
            data[key] = items
            current_list_key = None
        else:
            data[key] = unquote(raw_val)
            current_list_key = None
    return data, body, None


def strip_dot_slash(p: str) -> str:
    while p.startswith("./"):
        p = p[2:]
    return p


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    pat = strip_dot_slash(pattern.replace("\\", "/"))
    if pat.endswith("/"):
        pat += "**"
    out = ["^"]
    i, n = 0, len(pat)
    while i < n:
        if pat[i:i + 3] == "**/":
            out.append("(?:[^/]+/)*")
            i += 3
        elif pat[i:i + 2] == "**":
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        elif pat[i] == "[":
            j = pat.find("]", i + 1)
            if j == -1:
                out.append(re.escape("["))
                i += 1
            else:
                cls = pat[i + 1:j]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                out.append(f"[{cls}]")
                i = j + 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def glob_match(rel_path: str, pattern: str) -> bool:
    p = strip_dot_slash(rel_path.replace("\\", "/"))
    return bool(glob_to_regex(pattern).match(p))


def strip_fenced_code(body: str) -> str:
    out: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for ln in body.split("\n"):
        m = FENCE_RE.match(ln)
        if fence_char is None:
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                out.append("")
            else:
                out.append(ln)
        else:
            stripped = ln.lstrip(" ")
            if (len(ln) - len(stripped) <= 3
                    and stripped.startswith(fence_char * fence_len)
                    and stripped.strip(fence_char).strip() == ""):
                fence_char = None
                fence_len = 0
            out.append("")
    return "\n".join(out)


def is_runtime_ignored(norm_ref: str, extra_ignored: tuple[str, ...] = ()) -> bool:
    clean = strip_dot_slash(norm_ref).rstrip("/")
    for pref in (*RUNTIME_IGNORED_PREFIXES, *extra_ignored):
        p = strip_dot_slash(pref.replace("\\", "/")).rstrip("/")
        if p and (clean == p or clean.startswith(p + "/")):
            return True
    return False


def clean_md_link_target(raw: str, extra_ignored: tuple[str, ...] = ()) -> str | None:
    t = raw.strip()
    if not t:
        return None
    if t.startswith("<") and ">" in t:
        t = t[1:t.index(">")].strip()
    else:
        t = t.split()[0]
    t = t.split("#", 1)[0].split("?", 1)[0].strip()
    if not t or t.startswith(("/", "~")):
        return None
    if SCHEME_RE.match(t) or WIN_DRIVE_RE.match(t):
        return None
    if any(ch in t for ch in ("<", ">", "{", "}", "*", "?", "$", "|")) or "..." in t:
        return None
    t = t.replace("\\", "/")
    if is_runtime_ignored(t, extra_ignored):
        return None
    return t


def clean_code_path_candidate(raw: str, repo: Path, extra_ignored: tuple[str, ...] = ()) -> str | None:
    t = raw.strip()
    if not t or any(ch.isspace() for ch in t):
        return None
    if t.startswith(("/", "\\", "~", "@", "-", "#", "$", ">", "!")):
        return None
    if SCHEME_RE.match(t) or WIN_DRIVE_RE.match(t):
        return None
    if any(ch in t for ch in ("<", ">", "{", "}", "*", "?", "$", "|", '"', "'", "(", ")", "[", "]", ";", ",", "=")):
        return None
    if "..." in t:
        return None
    t = LINE_SUFFIX_RE.sub("", t)
    t = t.replace("\\", "/")
    if "/" not in t:
        return None
    if is_runtime_ignored(t, extra_ignored):
        return None
    explicit_rel = t.startswith(("./", "../"))
    stripped = strip_dot_slash(t)
    segs = [s for s in stripped.split("/") if s]
    if not segs:
        return None
    if any(UNICODE_SEG_BAD_RE.search(s) for s in segs):
        return None
    first = segs[0]
    if not explicit_rel:
        if first in IGNORE_FIRST_SEGS:
            return None
        if not first.startswith(".") and DOMAIN_SEG_RE.match(first):
            return None
        last = segs[-1]
        ext = last.rsplit(".", 1)[1].lower() if "." in last and not last.startswith(".") else ""
        in_strict_dir = first in STRICT_REPO_DIRS
        has_known_ext = ext in KNOWN_FILE_EXTS
        ends_slash_existing_root = (
            t.endswith("/")
            and SAFE_SEG_RE.match(first) is not None
            and first == first.lower()
            and (repo / first).is_dir()
        )
        if not (in_strict_dir or has_known_ext or ends_slash_existing_root):
            return None
        if not has_known_ext and any(not SAFE_SEG_RE.match(s) for s in segs):
            return None
    return t


def extract_path_refs(body: str, repo: Path, extra_ignored: tuple[str, ...] = ()) -> list[tuple[str, str]]:
    """Extract (kind, ref) pairs from markdown outside fenced code blocks."""
    cleaned = strip_fenced_code(body)
    refs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, ref: str) -> None:
        key = (kind, ref)
        if key not in seen:
            seen.add(key)
            refs.append(key)

    # First collect inline code spans and mask them so markdown links inside backticks are ignored.
    def _mask_code(m: re.Match[str]) -> str:
        cand = clean_code_path_candidate(m.group(1), repo, extra_ignored)
        if cand is not None:
            add("code", cand)
        return " " * len(m.group(0))

    no_code = INLINE_CODE_RE.sub(_mask_code, cleaned)
    for m in MD_LINK_RE.finditer(no_code):
        target = clean_md_link_target(m.group(1), extra_ignored)
        if target is not None:
            add("link", target)
    return refs


def _path_inside_repo(candidate: Path, repo_resolved: Path) -> bool:
    try:
        candidate.resolve().relative_to(repo_resolved)
        return True
    except ValueError:
        return False


def ref_exists(repo: Path, doc_path: Path, ref: str, kind: str) -> bool:
    want_dir = ref.endswith("/")
    rel = ref.rstrip("/")
    repo_resolved = repo.resolve()
    candidates: list[Path] = []
    if kind == "link":
        candidates.append(doc_path.parent / rel)
        if not rel.startswith(("./", "../")) and doc_path.parent != repo:
            candidates.append(repo / rel)
    else:
        if rel.startswith("../"):
            candidates.append(doc_path.parent / rel)
        elif rel.startswith("./"):
            candidates.append(doc_path.parent / rel)
            if doc_path.parent != repo:
                candidates.append(repo / rel)
        else:
            candidates.append(repo / rel)
            if doc_path.parent != repo:
                candidates.append(doc_path.parent / rel)
    for cand in candidates:
        if not _path_inside_repo(cand, repo_resolved):
            continue
        if want_dir:
            if cand.is_dir():
                return True
        elif cand.exists():
            return True
    return False


# --------------------------------------------------------------------------- git

def run_git(repo: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        ["git", "-C", os.fspath(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
    )


def detect_git(repo: Path) -> tuple[bool, str | None, str | None]:
    """Return (is_git_repo, head_sha_or_none, skip_reason_or_none)."""
    if not shutil.which("git"):
        return False, None, "git not found on PATH; anchor drift check skipped"
    r = run_git(repo, ["rev-parse", "--is-inside-work-tree"])
    if r.returncode != 0 or r.stdout.strip().lower() != "true":
        return False, None, "not a git repository; anchor drift check skipped"
    h = run_git(repo, ["rev-parse", "--verify", "--quiet", "HEAD"])
    if h.returncode != 0 or not h.stdout.strip():
        return True, None, "git repository has no commits yet; anchor drift check skipped"
    return True, h.stdout.strip(), None


def is_placeholder_sha(val: str) -> bool:
    v = val.strip()
    if not v:
        return True
    if v.lower() in ("todo", "none", "tbd", "unset", "null"):
        return True
    return any(ch in v for ch in ("<", ">", "{", "}", " "))


# --------------------------------------------------------------------------- checks

def check_verify_toml(repo: Path, results: list[CheckResult]) -> tuple[str, ...]:
    """Validate .agents/verify.toml and return any configured runtime evidence dir(s)."""
    cfg = repo / ".agents" / "verify.toml"
    rel = ".agents/verify.toml"
    if not cfg.exists():
        results.append(CheckResult("WARN", "verify_toml", rel, "missing (run repo-docs init to create)"))
        return ()
    if not cfg.is_file():
        results.append(CheckResult("FAIL", "verify_toml", rel, "exists but is not a regular file"))
        return ()
    try:
        raw = cfg.read_bytes()
    except OSError as e:
        results.append(CheckResult("FAIL", "verify_toml", rel, f"cannot read: {e}"))
        return ()
    if raw.startswith(BOM):
        results.append(CheckResult("FAIL", "verify_toml", rel, "starts with UTF-8 BOM (must be UTF-8 without BOM)"))
        return ()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        results.append(CheckResult("FAIL", "verify_toml", rel, f"TOML parse error: {e}"))
        return ()

    errs: list[str] = []
    extra_ignored: list[str] = []
    ver = data.get("version")
    if type(ver) is not int or ver != 1:
        errs.append("version must be integer 1")

    ev = data.get("evidence")
    if ev is not None:
        if not isinstance(ev, dict):
            errs.append("[evidence] must be a table")
        else:
            if "dir" in ev:
                if not isinstance(ev["dir"], str) or not ev["dir"].strip():
                    errs.append("evidence.dir must be a non-empty string")
                else:
                    extra_ignored.append(ev["dir"].strip())
            if "max_tail_lines" in ev and (type(ev["max_tail_lines"]) is not int or ev["max_tail_lines"] <= 0):
                errs.append("evidence.max_tail_lines must be a positive integer")

    docs_tbl = data.get("docs")
    if docs_tbl is not None:
        if not isinstance(docs_tbl, dict):
            errs.append("[docs] must be a table")
        elif "check_after_verify" in docs_tbl and not isinstance(docs_tbl["check_after_verify"], bool):
            errs.append("docs.check_after_verify must be a boolean")

    checks = data.get("checks")
    if not isinstance(checks, list) or len(checks) == 0:
        errs.append("[[checks]] must be a non-empty array of tables")
    else:
        seen_names: set[str] = set()
        for idx, c in enumerate(checks):
            label = f"checks[{idx}]"
            if not isinstance(c, dict):
                errs.append(f"{label} must be a table")
                continue
            name = c.get("name")
            if not isinstance(name, str) or not name.strip():
                errs.append(f"{label}.name must be a non-empty string")
            else:
                if name in seen_names:
                    errs.append(f"duplicate check name '{name}'")
                seen_names.add(name)
                label = f"checks[{name}]"
            cmd = c.get("cmd")
            if isinstance(cmd, str):
                if not cmd.strip():
                    errs.append(f"{label}.cmd string must be non-empty")
            elif isinstance(cmd, list):
                if not cmd or any(not isinstance(x, str) for x in cmd) or not cmd[0].strip():
                    errs.append(f"{label}.cmd list must be non-empty list[str]")
            else:
                errs.append(f"{label}.cmd must be list[str] or non-empty str")
            if "timeout_sec" in c:
                ts = c["timeout_sec"]
                if isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts <= 0:
                    errs.append(f"{label}.timeout_sec must be a positive number")
            if "required" in c and not isinstance(c["required"], bool):
                errs.append(f"{label}.required must be a boolean")
            if "shell" in c and not isinstance(c["shell"], bool):
                errs.append(f"{label}.shell must be a boolean")
            if "cwd" in c:
                cwd = c["cwd"]
                if not isinstance(cwd, str) or not cwd.strip():
                    errs.append(f"{label}.cwd must be a non-empty string")
                else:
                    cwd_path = repo / cwd
                    if not _path_inside_repo(cwd_path, repo.resolve()) or not cwd_path.is_dir():
                        errs.append(f"{label}.cwd '{cwd}' does not exist inside repo")
            if "max_duration_ms" in c:
                md = c["max_duration_ms"]
                if type(md) is not int or md <= 0:
                    errs.append(f"{label}.max_duration_ms must be a positive integer")

    if errs:
        for e in errs:
            results.append(CheckResult("FAIL", "verify_toml", rel, e))
    else:
        results.append(CheckResult("OK", "verify_toml", rel, f"valid schema ({len(checks)} check(s))"))
    return tuple(extra_ignored)


def check_claude_md(repo: Path, results: list[CheckResult]) -> None:
    p = repo / "CLAUDE.md"
    if not p.exists():
        return
    text, had_bom, err = read_text_file(p)
    if err or text is None:
        results.append(CheckResult("FAIL", "claude_md", "CLAUDE.md", err or "unreadable"))
        return
    if had_bom:
        results.append(CheckResult("WARN", "claude_md", "CLAUDE.md", "starts with UTF-8 BOM"))
    lines = text.splitlines()
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    is_pointer = len(non_empty) <= 3 and any(ln in ("@AGENTS.md", "@./AGENTS.md") for ln in non_empty)
    if is_pointer:
        results.append(CheckResult("OK", "claude_md", "CLAUDE.md", "thin @AGENTS.md pointer"))
    elif len(lines) > CLAUDE_WARN_LINES:
        results.append(CheckResult(
            "WARN", "claude_md", "CLAUDE.md",
            f"{len(lines)} lines (>{CLAUDE_WARN_LINES}) and not a thin @AGENTS.md pointer; risk of duplication",
        ))
    else:
        results.append(CheckResult("OK", "claude_md", "CLAUDE.md", f"{len(lines)} lines (<= {CLAUDE_WARN_LINES})"))


def check_markdown_doc(
    repo: Path,
    doc_path: Path,
    max_lines: int,
    head_sha: str | None,
    drift_threshold: int,
    extra_ignored: tuple[str, ...],
    results: list[CheckResult],
) -> None:
    rel = rel_posix(doc_path, repo)
    text, had_bom, err = read_text_file(doc_path)
    if err or text is None:
        results.append(CheckResult("FAIL", "read", rel, err or "unreadable"))
        return
    if had_bom:
        results.append(CheckResult("FAIL", "encoding", rel, "starts with UTF-8 BOM (breaks frontmatter)"))

    line_count = len(text.splitlines())
    if line_count > max_lines:
        results.append(CheckResult(
            "FAIL", "line_budget", rel,
            f"{line_count} lines exceeds budget of {max_lines} (prune before adding)",
        ))
    else:
        results.append(CheckResult("OK", "line_budget", rel, f"{line_count}/{max_lines} lines"))

    fm, body, fm_err = parse_frontmatter(text)
    if fm_err:
        results.append(CheckResult("FAIL", "frontmatter", rel, fm_err))
    elif fm is None:
        results.append(CheckResult("WARN", "frontmatter", rel, "missing YAML frontmatter (verified_at / anchors)"))
    else:
        verified_at = str(fm.get("verified_at", "")).strip() if fm.get("verified_at") is not None else ""
        raw_anchors = fm.get("anchors")
        if raw_anchors is not None and not isinstance(raw_anchors, list):
            results.append(CheckResult("WARN", "frontmatter", rel, "anchors should be a YAML list"))
            anchors: list[str] = []
        else:
            anchors = [str(a).strip() for a in (raw_anchors or []) if str(a).strip()]
        if head_sha is not None:
            if is_placeholder_sha(verified_at):
                results.append(CheckResult("WARN", "drift", rel, "verified_at is unset/placeholder"))
            elif not anchors:
                results.append(CheckResult("INFO", "drift", rel, "no anchors declared; drift check skipped"))
            else:
                ver = run_git(repo, ["rev-parse", "--verify", "--quiet", f"{verified_at}^{{commit}}"])
                if ver.returncode != 0:
                    results.append(CheckResult(
                        "WARN", "drift", rel,
                        f"verified_at '{verified_at}' not found in git history; refresh needed",
                    ))
                else:
                    diff = run_git(
                        repo,
                        ["-c", "core.quotepath=false", "diff", "--name-only", "--relative", f"{verified_at}..HEAD"],
                    )
                    if diff.returncode != 0:
                        results.append(CheckResult("WARN", "drift", rel, f"git diff failed: {diff.stderr.strip()}"))
                    else:
                        changed = [ln.strip() for ln in diff.stdout.splitlines() if ln.strip()]
                        matched = sorted({f for f in changed if any(glob_match(f, pat) for pat in anchors)})
                        n = len(matched)
                        if n == 0:
                            results.append(CheckResult("OK", "drift", rel, f"0 anchored files changed since {verified_at[:12]}"))
                        elif n < drift_threshold:
                            preview = ", ".join(matched[:5])
                            results.append(CheckResult(
                                "WARN", "drift", rel,
                                f"{n}/{drift_threshold} anchored file(s) changed since {verified_at[:12]}: {preview}",
                            ))
                        else:
                            preview = ", ".join(matched[:5]) + (" ..." if n > 5 else "")
                            results.append(CheckResult(
                                "FAIL", "drift", rel,
                                f"{n} >= {drift_threshold} anchored files changed since {verified_at[:12]} "
                                f"(run repo-docs refresh): {preview}",
                            ))

    refs = extract_path_refs(body, repo, extra_ignored)
    broken = [ref for kind, ref in refs if not ref_exists(repo, doc_path, ref, kind)]
    if broken:
        for b in broken:
            results.append(CheckResult("FAIL", "links", rel, f"broken relative path reference: {b}"))
    else:
        results.append(CheckResult("OK", "links", rel, f"{len(refs)} relative path ref(s) verified"))


def run_checks(repo: Path, drift_threshold: int) -> dict:
    results: list[CheckResult] = []
    is_git, head_sha, git_skip = detect_git(repo)
    if git_skip:
        results.append(CheckResult("INFO", "git", ".", git_skip))

    verify_results: list[CheckResult] = []
    extra_ignored = check_verify_toml(repo, verify_results)

    agents_md = repo / "AGENTS.md"
    docs_dir = repo / "docs"
    doc_files = sorted(p for p in docs_dir.glob("*.md") if p.is_file()) if docs_dir.is_dir() else []

    if agents_md.is_file():
        check_markdown_doc(repo, agents_md, AGENTS_MAX_LINES, head_sha, drift_threshold, extra_ignored, results)
    else:
        results.append(CheckResult("WARN", "agents_md", "AGENTS.md", "missing (run repo-docs init to create)"))

    for dp in doc_files:
        check_markdown_doc(repo, dp, DOC_MAX_LINES, head_sha, drift_threshold, extra_ignored, results)

    results.extend(verify_results)
    check_claude_md(repo, results)

    summary = {"FAIL": 0, "WARN": 0, "OK": 0, "INFO": 0}
    for r in results:
        summary[r.level] = summary.get(r.level, 0) + 1

    return {
        "repo": os.fspath(repo.resolve()),
        "is_git": is_git,
        "head": head_sha,
        "drift_threshold": drift_threshold,
        "checks": [r.to_dict() for r in results],
        "summary": summary,
    }


# --------------------------------------------------------------------------- cli

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="check.py",
        description="Zero-token deterministic drift, link, line-budget, and verify.toml checker for repo-docs.",
    )
    p.add_argument("--repo", default=".", help="target repository directory (default: current directory)")
    p.add_argument(
        "--drift-threshold",
        type=int,
        default=DEFAULT_DRIFT_THRESHOLD,
        help=f"anchored changed files threshold for FAIL (default: {DEFAULT_DRIFT_THRESHOLD})",
    )
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON output")
    return p


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return EXIT_OK if e.code in (0, None) else EXIT_USAGE

    if args.drift_threshold < 1:
        sys.stderr.write("error: --drift-threshold must be >= 1\n")
        return EXIT_USAGE
    repo = Path(os.path.abspath(os.path.expanduser(args.repo)))
    if not repo.exists() or not repo.is_dir():
        sys.stderr.write(f"error: repository path does not exist or is not a directory: {repo}\n")
        return EXIT_USAGE

    report = run_checks(repo, args.drift_threshold)
    s = report["summary"]
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"repo-docs check: {report['repo']}")
        for c in report["checks"]:
            print(f"  [{c['level']:<4}] {c['check']:<11} {c['target']:<24} {c['message']}")
        print(f"summary: FAIL={s['FAIL']} WARN={s['WARN']} OK={s['OK']} INFO={s['INFO']}")
    return EXIT_FAIL if s["FAIL"] > 0 else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
