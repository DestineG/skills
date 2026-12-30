#!/usr/bin/env python3
"""Minimal, zero-dependency CLI for cross-machine session handoffs."""

from __future__ import annotations

import argparse
import datetime as dt
import errno
import json
import math
import os
import re
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

DEFAULT_STALE_DAYS = 14
SOFT_BUDGET_UNITS = 450
DEFAULT_LOCK_TIMEOUT = 10.0
CONFIG_PATH = Path.home() / ".handoff-config.json"

SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
UNIT_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]|[A-Za-z0-9_]+")
APPENDIX_RE = re.compile(
    r"(?im)^(?:#{1,3}\s*(?:附录|appendix)\b|【附录)"
)

YAML_RISKY_START = set("-?:,[]{}#&*!|>'\"%@`")
YAML_RESERVED = {"true", "false", "null", "none", "yes", "no", "on", "off", "~"}

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("sk_key", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{8,}")),
    ("gh" + "p_token", re.compile(r"(?<![A-Za-z0-9_])gh" + r"p_[A-Za-z0-9]{12,}")),
    ("github_pat", re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{12,}")),
    ("aws_access_key", re.compile(r"(?<![A-Za-z0-9_])AKIA[0-9A-Z]{16}(?![A-Za-z0-9_])")),
    ("google_api_key", re.compile(r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{16,}")),
    ("slack_token", re.compile(r"(?<![A-Za-z0-9_])xox[bp]-[0-9A-Za-z-]{10,}")),
    (
        "jwt",
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{4,}"
        ),
    ),
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]{3,}-----")),
    (
        "url_credentials",
        re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@"),
    ),
    (
        "secret_assignment",
        re.compile(
            r"(?i)(?<![A-Za-z0-9])(?:password|token|secret)\s*=\s*(?!<REDACTED\b)[^\s,;]+"
        ),
    ),
]
KNOWN_SECRET_KINDS = {kind for kind, _ in SECRET_PATTERNS}


def configure_stdio() -> None:
    """Ensure UTF-8 stdio on Windows and POSIX."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def load_user_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        return {}
    try:
        raw = CONFIG_PATH.read_text(encoding="utf-8").lstrip("\ufeff")
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
        print(
            f"[handoff] warning: ignoring non-object config at {CONFIG_PATH}",
            file=sys.stderr,
        )
        return {}
    except Exception as exc:
        print(
            f"[handoff] warning: failed to parse {CONFIG_PATH}: {exc}",
            file=sys.stderr,
        )
        return {}


def resolve_handoff_dir(cli_dir: str | None, config: dict[str, Any]) -> Path:
    if cli_dir and cli_dir.strip():
        return Path(cli_dir.strip()).expanduser()
    env_dir = os.environ.get("HANDOFF_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    cfg_dir = config.get("handoff_dir")
    if isinstance(cfg_dir, str) and cfg_dir.strip():
        return Path(cfg_dir.strip()).expanduser()
    return Path.home() / "handoffs"


def resolve_lock_timeout(cli_timeout: str | None, config: dict[str, Any]) -> float:
    if cli_timeout is not None:
        source, value = "--lock-timeout", cli_timeout
    elif "HANDOFF_LOCK_TIMEOUT" in os.environ:
        source, value = "HANDOFF_LOCK_TIMEOUT", os.environ["HANDOFF_LOCK_TIMEOUT"]
    elif "lock_timeout" in config:
        source, value = "lock_timeout", config["lock_timeout"]
    else:
        return DEFAULT_LOCK_TIMEOUT

    error = f"{source} must be a finite number of seconds > 0"
    if isinstance(value, bool):
        raise ValueError(error)
    try:
        timeout = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(error) from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(error)
    return timeout


def resolve_stale_days(cli_stale: int | None, config: dict[str, Any]) -> int:
    if cli_stale is not None:
        return max(1, cli_stale)
    cfg_stale = config.get("stale_days")
    if isinstance(cfg_stale, int) and cfg_stale >= 1:
        return cfg_stale
    return DEFAULT_STALE_DAYS


def validate_slug(raw: str) -> str:
    slug = raw.strip()
    if slug.endswith(".md"):
        slug = slug[:-3]
    if not slug or ".." in slug or not SLUG_RE.match(slug):
        raise ValueError(
            f"invalid slug {raw!r}: use ASCII letters/digits/._-, starting with alphanumeric, no '..'."
        )
    return slug


def normalize_text(text: str) -> str:
    return text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def format_yaml_scalar(value: str) -> str:
    clean = " ".join(value.replace("\r", "\n").splitlines()).strip()
    if not clean:
        return '""'
    needs_quote = (
        clean[0] in YAML_RISKY_START
        or clean[-1] == ":"
        or ": " in clean
        or " #" in clean
        or '"' in clean
        or "'" in clean
        or "\t" in clean
        or clean.lower() in YAML_RESERVED
    )
    if needs_quote:
        return json.dumps(clean, ensure_ascii=False)
    return clean


def parse_yaml_scalar(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            parsed = json.loads(val)
            if isinstance(parsed, str):
                return parsed
        except Exception:
            return val[1:-1]
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    return val


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    normalized = normalize_text(text)
    if not normalized.startswith("---\n"):
        return {}, normalized.strip("\n")

    lines = normalized.split("\n")
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, normalized.strip("\n")

    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, raw_val = stripped.split(":", 1)
        key = key.strip()
        if key:
            meta[key] = parse_yaml_scalar(raw_val)

    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n").rstrip("\n")
    return meta, body


def render_document(meta: dict[str, str], body: str) -> str:
    preferred_order = [
        "id",
        "project",
        "status",
        "updated",
        "archived",
        "head",
        "source",
        "summary",
        "archive_note",
    ]
    lines = ["---"]
    seen: set[str] = set()
    for key in preferred_order:
        if key in meta and meta[key] != "":
            lines.append(f"{key}: {format_yaml_scalar(meta[key])}")
            seen.add(key)
    for key, val in meta.items():
        if key not in seen and val != "":
            lines.append(f"{key}: {format_yaml_scalar(val)}")
    lines.append("---")
    lines.append("")
    lines.append(body.strip("\n"))
    lines.append("")
    return "\n".join(lines)


def _try_lock(lock: BinaryIO) -> bool:
    try:
        if os.name == "nt":
            # Lock byte zero, even on an empty file. Append mode starts at EOF.
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise
        return False
    return True


@contextmanager
def store_lock(base_dir: Path, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[None]:
    base_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    # Closing releases the OS lock. Keep the file so waiters all lock the same inode.
    with (base_dir / ".handoff.lock").open("a+b") as lock:
        while not _try_lock(lock):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"timed out waiting for handoff store lock in {base_dir}")
            time.sleep(min(0.05, remaining))
        yield


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def mask_match(value: str) -> str:
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}***{value[-2:]}"


def scan_secrets(
    text: str, allowed_kinds: set[str]
) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for line_no, line in enumerate(text.split("\n"), start=1):
        for kind, pattern in SECRET_PATTERNS:
            if kind in allowed_kinds:
                continue
            match = pattern.search(line)
            if match:
                hits.append((kind, line_no, mask_match(match.group(0))))
    return hits


def count_units(body: str) -> tuple[int, int, int]:
    """Return (total_units, core_units, appendix_units)."""
    match = APPENDIX_RE.search(body)
    if match:
        core_part = body[: match.start()]
        appendix_part = body[match.start() :]
        core_units = len(UNIT_RE.findall(core_part))
        appendix_units = len(UNIT_RE.findall(appendix_part))
        return core_units + appendix_units, core_units, appendix_units
    total = len(UNIT_RE.findall(body))
    return total, total, 0


def parse_date_safe(raw: str, fallback: dt.date) -> dt.date:
    try:
        return dt.date.fromisoformat(raw.strip()[:10])
    except Exception:
        return fallback


def load_active_entries(base_dir: Path, stale_days: int) -> list[dict[str, Any]]:
    active_dir = base_dir / "active"
    if not active_dir.is_dir():
        return []
    today = dt.date.today()
    entries: list[dict[str, Any]] = []
    for path in sorted(active_dir.glob("*.md")):
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            mtime_date = dt.date.fromtimestamp(path.stat().st_mtime)
        except OSError:
            continue
        meta, body = parse_frontmatter(raw)
        updated_str = meta.get("updated") or mtime_date.isoformat()
        updated_date = parse_date_safe(updated_str, mtime_date)
        age_days = max(0, (today - updated_date).days)
        fallback_summary = ""
        for line in body.splitlines():
            stripped = line.strip().lstrip("#").strip()
            if stripped:
                fallback_summary = stripped[:60]
                break
        entries.append(
            {
                "id": meta.get("id") or path.stem,
                "project": meta.get("project") or "-",
                "status": meta.get("status") or "active",
                "updated": updated_date.isoformat(),
                "age_days": age_days,
                "stale": age_days > stale_days,
                "head": meta.get("head") or "",
                "source": meta.get("source") or "",
                "summary": meta.get("summary") or fallback_summary or "-",
                "rel_path": f"active/{path.name}",
                "path": str(path),
            }
        )
    entries.sort(key=lambda item: (item["updated"], item["id"]), reverse=True)
    # Sort same-date entries ascending by id for deterministic display.
    entries.sort(key=lambda item: item["id"])
    entries.sort(key=lambda item: item["updated"], reverse=True)
    return entries


def count_archived_files(base_dir: Path) -> int:
    archive_dir = base_dir / "archive"
    if not archive_dir.is_dir():
        return 0
    return sum(1 for _ in archive_dir.rglob("*.md"))


def escape_md_cell(value: str) -> str:
    return " ".join(value.splitlines()).replace("|", r"\|").strip()


def rebuild_index(
    base_dir: Path, stale_days: int, lock_timeout: float = DEFAULT_LOCK_TIMEOUT
) -> tuple[int, int]:
    with store_lock(base_dir, lock_timeout):
        (base_dir / "active").mkdir(exist_ok=True)
        return _rebuild_index_locked(base_dir, stale_days)


def _rebuild_index_locked(base_dir: Path, stale_days: int) -> tuple[int, int]:
    entries = load_active_entries(base_dir, stale_days)
    archived_count = count_archived_files(base_dir)
    lines = [
        "# Active Handoffs",
        "",
        "<!-- Auto-generated by handoff.py; do not hand-edit. -->",
        "",
    ]
    if entries:
        lines.append("| ID | Project | Status | Updated | Summary |")
        lines.append("|---|---|---|---|---|")
        for entry in entries:
            status_text = (
                f"{entry['status']} (stale)" if entry["stale"] else entry["status"]
            )
            link = f"[{escape_md_cell(entry['id'])}]({entry['rel_path']})"
            lines.append(
                f"| {link} | {escape_md_cell(entry['project'])} "
                f"| {escape_md_cell(status_text)} | {entry['updated']} "
                f"| {escape_md_cell(entry['summary'])} |"
            )
    else:
        lines.append("_No active handoffs._")

    lines.append("")
    lines.append(
        f"_Active: {len(entries)} | Archived: {archived_count} | Stale threshold: {stale_days}d_"
    )
    lines.append("")
    atomic_write(base_dir / "INDEX.md", "\n".join(lines))
    return len(entries), archived_count


def parse_allowed_patterns(raw_list: list[str] | None) -> set[str]:
    allowed: set[str] = set()
    for item in raw_list or []:
        for token in item.split(","):
            kind = token.strip()
            if not kind:
                continue
            if kind not in KNOWN_SECRET_KINDS:
                print(
                    f"[handoff] warning: unknown secret pattern kind {kind!r} "
                    f"(known: {', '.join(sorted(KNOWN_SECRET_KINDS))})",
                    file=sys.stderr,
                )
            allowed.add(kind)
    return allowed


def cmd_save(args: argparse.Namespace, base_dir: Path, stale_days: int) -> int:
    try:
        slug = validate_slug(args.slug)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    raw_stdin = normalize_text(sys.stdin.read())
    body = raw_stdin.strip("\n")
    if not body.strip():
        print("Error: empty handoff body on stdin.", file=sys.stderr)
        return 1

    allowed = parse_allowed_patterns(args.allow_secret_pattern)
    sources = {
        "stdin": raw_stdin,
        "--summary": args.summary,
        "--project": args.project,
        "--head": args.head,
        "--source": args.source,
    }
    hits = [
        (kind, source, line_no, masked)
        for source, value in sources.items()
        if value
        for kind, line_no, masked in scan_secrets(normalize_text(value), allowed)
    ]
    if hits:
        triggered_kinds = sorted({kind for kind, *_ in hits})
        print("Error: suspected secret(s) detected; refusing to write handoff.", file=sys.stderr)
        for kind, source, line_no, masked in hits:
            print(f"  - kind={kind} ({source} line {line_no}, match={masked})", file=sys.stderr)
        flags = " ".join(f"--allow-secret-pattern {k}" for k in triggered_kinds)
        print(
            f"Replace with env var reference or <REDACTED:<kind>>, or re-run with {flags} if confirmed false positive.",
            file=sys.stderr,
        )
        return 1

    meta: dict[str, str] = {
        "id": slug,
        "project": args.project.strip(),
        "status": args.status,
        "updated": dt.date.today().isoformat(),
    }
    if args.head and args.head.strip():
        meta["head"] = args.head.strip()
    if args.source and args.source.strip():
        meta["source"] = args.source.strip()
    meta["summary"] = args.summary.strip()

    target = base_dir / "active" / f"{slug}.md"
    with store_lock(base_dir, args.lock_timeout):
        atomic_write(target, render_document(meta, body))
        active_count, archived_count = _rebuild_index_locked(base_dir, stale_days)

    total_units, core_units, appendix_units = count_units(body)
    if core_units > SOFT_BUDGET_UNITS:
        if appendix_units > 0:
            print(
                f"[handoff] note: core is ~{core_units} units "
                f"(appendix ~{appendix_units}, total ~{total_units}; soft core target ~200-350). Saved anyway.",
                file=sys.stderr,
            )
        else:
            print(
                f"[handoff] note: core is ~{core_units} units "
                f"(above soft target ~200-350). Saved anyway.",
                file=sys.stderr,
            )

    print(
        f"Saved active/{slug}.md (INDEX.md updated: active={active_count}, archived={archived_count})"
    )
    return 0


def cmd_list(args: argparse.Namespace, base_dir: Path, stale_days: int) -> int:
    entries = load_active_entries(base_dir, stale_days)
    if args.project:
        proj_q = args.project.strip().lower()
        entries = [e for e in entries if e["project"].lower() == proj_q]
    if args.status != "all":
        entries = [e for e in entries if e["status"].lower() == args.status]

    if args.format == "json":
        print(json.dumps(entries, ensure_ascii=False, indent=2))
        return 0

    archived_count = count_archived_files(base_dir)
    if not entries:
        print(f"No matching active handoffs in {base_dir} (archived: {archived_count}).")
        return 0

    print("| ID | Project | Status | Updated | Summary |")
    print("|---|---|---|---|---|")
    for entry in entries:
        status_text = (
            f"{entry['status']} (stale)" if entry["stale"] else entry["status"]
        )
        print(
            f"| {escape_md_cell(entry['id'])} | {escape_md_cell(entry['project'])} "
            f"| {escape_md_cell(status_text)} | {entry['updated']} "
            f"| {escape_md_cell(entry['summary'])} |"
        )
    print(f"\nActive shown: {len(entries)} | Archived: {archived_count}")
    if len(entries) > 10:
        print(
            f"Tip: {len(entries)} active handoffs; consider archiving finished ones.",
            file=sys.stderr,
        )
    return 0


def archive_versions(
    directory: Path, slug: str, *, recursive: bool
) -> Iterator[tuple[Path, int]]:
    glob = directory.rglob if recursive else directory.glob
    for path in glob(f"{slug}*.md"):
        suffix = path.stem[len(slug):]
        if not suffix:
            yield path, 1
        elif re.fullmatch(r"--[1-9][0-9]*", suffix) and suffix != "--1":
            yield path, int(suffix[2:])


def find_archived_slug(base_dir: Path, slug: str) -> Path | None:
    archive_dir = base_dir / "archive"
    if not archive_dir.is_dir():
        return None
    # YYYY-MM sorts chronologically. Within a month, --10 follows --9.
    matches = archive_versions(archive_dir, slug, recursive=True)
    for path, version in sorted(matches, key=lambda item: (item[0].parent, item[1]), reverse=True):
        if not path.is_file():
            continue
        if version > 1:
            # A numeric suffix can also be part of an independent task's slug.
            # Old files without frontmatter still use the filename convention.
            meta, _ = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
            if os.path.normcase(meta.get("id", "")) == os.path.normcase(path.stem):
                continue
        return path
    return None


def cmd_show(args: argparse.Namespace, base_dir: Path, _stale_days: int) -> int:
    try:
        slug = validate_slug(args.slug)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    target = base_dir / "active" / f"{slug}.md"
    if not target.is_file():
        archived = find_archived_slug(base_dir, slug)
        if archived is None:
            print(f"Error: handoff '{slug}' not found in {base_dir}.", file=sys.stderr)
            return 1
        rel = archived.relative_to(base_dir).as_posix()
        print(f"[handoff] note: showing archived handoff {rel}", file=sys.stderr)
        target = archived

    raw = normalize_text(target.read_text(encoding="utf-8", errors="replace"))
    if args.raw:
        sys.stdout.write(raw if raw.endswith("\n") else raw + "\n")
        return 0

    _, body = parse_frontmatter(raw)
    sys.stdout.write(body + "\n")
    return 0


def unique_archive_dest(month_dir: Path, slug: str) -> Path:
    versions = archive_versions(month_dir, slug, recursive=False)
    last = max((version for _, version in versions), default=0)
    suffix = f"--{last + 1}" if last else ""
    dest = month_dir / f"{slug}{suffix}.md"
    # glob may suppress directory scan errors. Never replace an existing snapshot.
    if dest.exists():
        raise FileExistsError(f"archive destination already exists: {dest}")
    return dest


def cmd_archive(args: argparse.Namespace, base_dir: Path, stale_days: int) -> int:
    try:
        slug = validate_slug(args.slug)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    with store_lock(base_dir, args.lock_timeout):
        return _archive_locked(args, base_dir, stale_days, slug)


def _archive_locked(args: argparse.Namespace, base_dir: Path, stale_days: int, slug: str) -> int:
    src = base_dir / "active" / f"{slug}.md"
    try:
        original = src.stat()
        raw = src.read_bytes()
    except FileNotFoundError:
        print(f"Error: active handoff '{slug}' not found at {src}.", file=sys.stderr)
        return 1

    meta, body = parse_frontmatter(raw.decode("utf-8"))
    today = dt.date.today()
    meta["id"] = meta.get("id") or slug
    meta["status"] = "done"
    meta["archived"] = today.isoformat()
    if args.note and args.note.strip():
        meta["archive_note"] = " ".join(args.note.splitlines()).strip()

    month_dir = base_dir / "archive" / today.strftime("%Y-%m")
    dest = unique_archive_dest(month_dir, slug)
    atomic_write(dest, render_document(meta, body))

    # Editors and older clients may not honor our lock. Keep both versions on conflict.
    try:
        current_bytes = src.read_bytes()
        current = src.stat()
        unchanged = (
            os.path.samestat(original, current)
            and original.st_mtime_ns == current.st_mtime_ns
            and raw == current_bytes
        )
    except FileNotFoundError:
        unchanged = False
    if unchanged:
        src.unlink()

    active_count, archived_count = _rebuild_index_locked(base_dir, stale_days)
    rel_dest = dest.relative_to(base_dir).as_posix()
    if not unchanged:
        print(f"Error: {src} changed during archive. Kept snapshot at {rel_dest}.", file=sys.stderr)
        return 1
    print(
        f"Archived active/{slug}.md -> {rel_dest} "
        f"(INDEX.md updated: active={active_count}, archived={archived_count})"
    )
    return 0


def cmd_reindex(args: argparse.Namespace, base_dir: Path, stale_days: int) -> int:
    active_count, archived_count = rebuild_index(base_dir, stale_days, args.lock_timeout)
    print(f"Rebuilt INDEX.md (active={active_count}, archived={archived_count})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="handoff.py",
        description="Minimal session handoff manager (zero third-party dependencies).",
    )

    def add_store_args(sub: argparse.ArgumentParser) -> None:
        # An omitted subcommand option must preserve the value before the command.
        sub.add_argument(
            "--dir",
            default=argparse.SUPPRESS,
            help="Override handoff data directory.",
        )
        sub.add_argument(
            "--lock-timeout",
            metavar="SECONDS",
            default=argparse.SUPPRESS,
            help=f"Wait for the store lock for up to SECONDS (> 0, default: {DEFAULT_LOCK_TIMEOUT}).",
        )

    add_store_args(parser)
    subparsers = parser.add_subparsers(dest="command", required=True)

    # save
    p_save = subparsers.add_parser(
        "save", help="Save or overwrite an active handoff (reads body from stdin)."
    )
    p_save.add_argument("slug", help="Stable task slug, e.g. nanochat--d20-rl-eval")
    p_save.add_argument("--project", required=True, help="Project or domain name")
    p_save.add_argument("--summary", required=True, help="One-line summary for INDEX.md")
    p_save.add_argument(
        "--status",
        choices=["active", "paused"],
        default="active",
        help="Handoff status (default: active)",
    )
    p_save.add_argument("--head", default=None, help="Optional git short SHA (e.g. a1b2c3d)")
    p_save.add_argument("--source", default=None, help="Optional source tool/session label")
    p_save.add_argument(
        "--allow-secret-pattern",
        action="append",
        default=[],
        metavar="KIND",
        help=(
            "Allow a confirmed false-positive secret pattern kind (repeatable). "
            f"Kinds: {', '.join(sorted(KNOWN_SECRET_KINDS))}"
        ),
    )
    add_store_args(p_save)
    p_save.set_defaults(func=cmd_save)

    # list
    p_list = subparsers.add_parser("list", help="List active handoffs.")
    p_list.add_argument("--project", default=None, help="Filter by project (exact, case-insensitive)")
    p_list.add_argument(
        "--status",
        choices=["active", "paused", "all"],
        default="all",
        help="Filter by status (default: all)",
    )
    p_list.add_argument(
        "--stale-days",
        type=int,
        default=None,
        help=f"Days before marking stale (default: config or {DEFAULT_STALE_DAYS})",
    )
    p_list.add_argument(
        "--format",
        choices=["table", "json"],
        default="table",
        help="Output format (default: table)",
    )
    add_store_args(p_list)
    p_list.set_defaults(func=cmd_list)

    # show
    p_show = subparsers.add_parser("show", help="Print a handoff prompt.")
    p_show.add_argument("slug", help="Handoff slug")
    p_show.add_argument(
        "--raw",
        action="store_true",
        help="Include YAML frontmatter instead of stripping it.",
    )
    add_store_args(p_show)
    p_show.set_defaults(func=cmd_show)

    # archive
    p_archive = subparsers.add_parser(
        "archive", help="Archive an active handoff to archive/YYYY-MM/."
    )
    p_archive.add_argument("slug", help="Handoff slug")
    p_archive.add_argument(
        "--note",
        default=None,
        help="Optional one-line completion/archive note.",
    )
    add_store_args(p_archive)
    p_archive.set_defaults(func=cmd_archive)

    # reindex
    p_reindex = subparsers.add_parser(
        "reindex", help="Rebuild INDEX.md from active/*.md."
    )
    p_reindex.add_argument(
        "--stale-days",
        type=int,
        default=None,
        help=f"Days before marking stale (default: config or {DEFAULT_STALE_DAYS})",
    )
    add_store_args(p_reindex)
    p_reindex.set_defaults(func=cmd_reindex)

    return parser


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_user_config()
    base_dir = resolve_handoff_dir(getattr(args, "dir", None), config)
    try:
        args.lock_timeout = resolve_lock_timeout(getattr(args, "lock_timeout", None), config)
    except ValueError as exc:
        parser.error(str(exc))
    cli_stale = getattr(args, "stale_days", None)
    stale_days = resolve_stale_days(cli_stale, config)
    try:
        return int(args.func(args, base_dir, stale_days))
    except (OSError, UnicodeDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
