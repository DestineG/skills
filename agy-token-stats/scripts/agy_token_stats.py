#!/usr/bin/env python3
"""Antigravity local transcript token usage statistics CLI.

Pure Python standard library (no third-party dependencies).
Scans ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl
and aggregates token usage by time window, model group, model, day, and conversation.
"""

from __future__ import annotations

import argparse
import calendar
import fnmatch
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]


DEFAULT_CONFIG_PATH = Path.home() / ".agy-token-stats.json"
DEFAULT_DATA_ROOT = Path.home() / ".gemini" / "antigravity"

DEFAULT_CONFIG: dict[str, Any] = {
    "timezone": "Asia/Shanghai",
    "ultra_start": None,
    "billing_day": 1,
    "data_root": "~/.gemini/antigravity",
    "groups": {
        "official": ["gemini-*"],
        "third_party": ["claude-*", "gpt-*", "o1-*", "o3-*"],
    },
    "aliases": {
        "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
        "gemini-4-hydrogen-tiered-high": "Gemini 4 Hydrogen (High)",
        "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
    },
}

# Fallback fixed offsets for common IANA zones on Windows without tzdata installed
COMMON_TZ_OFFSETS: dict[str, int] = {
    "UTC": 0,
    "ETC/UTC": 0,
    "ASIA/SHANGHAI": 8,
    "ASIA/CHONGQING": 8,
    "ASIA/HONG_KONG": 8,
    "ASIA/TAIPEI": 8,
    "ASIA/SINGAPORE": 8,
    "ASIA/TOKYO": 9,
    "ASIA/SEOUL": 9,
}


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def parse_timezone(tz_name: str | None) -> tuple[tzinfo, str]:
    """Resolve timezone string into a tzinfo object without requiring tzdata."""
    if not tz_name or tz_name.lower() == "local":
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        return local_tz, str(local_tz)

    # Explicit UTC offset like +08:00, -05:00, UTC+8
    m = re.fullmatch(r"(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?", tz_name.strip(), re.IGNORECASE)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        minutes = int(m.group(3) or 0)
        offset = timedelta(hours=sign * hours, minutes=sign * minutes)
        label = f"{m.group(1)}{hours:02d}:{minutes:02d}"
        return timezone(offset, name=label), label

    if ZoneInfo is not None:
        try:
            zi = ZoneInfo(tz_name)
            return zi, tz_name
        except Exception:
            pass

    upper = tz_name.strip().upper()
    if upper in COMMON_TZ_OFFSETS:
        h = COMMON_TZ_OFFSETS[upper]
        label = f"{tz_name} (UTC{h:+03d}:00)"
        return timezone(timedelta(hours=h), name=tz_name), label

    raise ValueError(
        f"Unsupported timezone '{tz_name}'. Use an offset like '+08:00' or install tzdata."
    )


def parse_iso_datetime(value: str, default_tz: tzinfo, is_end_date: bool = False) -> datetime:
    """Parse ISO-8601 date or datetime string into an aware datetime."""
    s = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        y, m, d = (int(p) for p in s.split("-"))
        if is_end_date:
            return datetime(y, m, d, 23, 59, 59, 999999, tzinfo=default_tz)
        return datetime(y, m, d, 0, 0, 0, tzinfo=default_tz)

    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(default_tz)


def clamp_day(year: int, month: int, day: int) -> int:
    last_day = calendar.monthrange(year, month)[1]
    return max(1, min(day, last_day))


def load_config(config_path: Path) -> tuple[dict[str, Any], bool, list[str]]:
    """Load user config merged with defaults. Returns (config, file_exists, warnings)."""
    warnings: list[str] = []
    merged: dict[str, Any] = {
        "timezone": DEFAULT_CONFIG["timezone"],
        "ultra_start": DEFAULT_CONFIG["ultra_start"],
        "billing_day": DEFAULT_CONFIG["billing_day"],
        "data_root": DEFAULT_CONFIG["data_root"],
        "groups": {k: list(v) for k, v in DEFAULT_CONFIG["groups"].items()},
        "aliases": dict(DEFAULT_CONFIG["aliases"]),
    }

    if not config_path.exists():
        return merged, False, warnings

    with config_path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise ValueError(f"Config file must contain a JSON object: {config_path}")

    for key in ("timezone", "ultra_start", "billing_day", "data_root"):
        if key in raw and raw[key] is not None:
            merged[key] = raw[key]

    if "groups" in raw:
        if isinstance(raw["groups"], dict):
            merged["groups"] = raw["groups"]
        else:
            warnings.append("Config 'groups' is not an object; using defaults.")

    if "aliases" in raw:
        if isinstance(raw["aliases"], dict):
            merged["aliases"] = {**merged["aliases"], **raw["aliases"]}
        else:
            warnings.append("Config 'aliases' is not an object; using defaults.")

    return merged, True, warnings


def resolve_data_root(cli_root: str | None, config: dict[str, Any]) -> Path:
    raw = cli_root or os.environ.get("AGY_DATA_ROOT") or config.get("data_root") or str(DEFAULT_DATA_ROOT)
    return Path(raw).expanduser()


def resolve_window(
    window: str,
    from_str: str | None,
    to_str: str | None,
    tz: tzinfo,
    config: dict[str, Any],
    now: datetime,
) -> tuple[datetime | None, datetime | None, str]:
    """Return (start_dt, end_dt, description) in target timezone."""
    if from_str or to_str:
        start_dt = parse_iso_datetime(from_str, tz, is_end_date=False) if from_str else None
        end_dt = parse_iso_datetime(to_str, tz, is_end_date=True) if to_str else None
        desc = f"custom ({start_dt.strftime('%Y-%m-%d %H:%M') if start_dt else '...'} ~ {end_dt.strftime('%Y-%m-%d %H:%M') if end_dt else 'now'})"
        return start_dt, end_dt, desc

    w = window.lower()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    if w == "all":
        return None, None, "all (all local records)"
    if w == "today":
        return today_start, now, f"today ({today_start.strftime('%Y-%m-%d')} 00:00 ~ now)"
    if w == "yesterday":
        y_start = today_start - timedelta(days=1)
        y_end = today_start - timedelta(microseconds=1)
        return y_start, y_end, f"yesterday ({y_start.strftime('%Y-%m-%d')})"
    if w in ("7d", "30d"):
        days = int(w[:-1])
        start_dt = today_start - timedelta(days=days - 1)
        return start_dt, now, f"{w} ({start_dt.strftime('%Y-%m-%d')} 00:00 ~ now)"
    if w == "ultra":
        ultra_raw = config.get("ultra_start")
        if not ultra_raw:
            return None, now, "ultra (ultra_start not configured -> falling back to all)"
        start_dt = parse_iso_datetime(str(ultra_raw), tz)
        return start_dt, now, f"ultra ({start_dt.strftime('%Y-%m-%d %H:%M:%S')} ~ now)"
    if w == "cycle":
        billing_day = int(config.get("billing_day") or 1)
        cur_anchor_day = clamp_day(now.year, now.month, billing_day)
        if now.day >= cur_anchor_day:
            c_start = datetime(now.year, now.month, cur_anchor_day, 0, 0, 0, tzinfo=tz)
            ny, nm = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
            c_end = datetime(ny, nm, clamp_day(ny, nm, billing_day), 0, 0, 0, tzinfo=tz)
        else:
            py, pm = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
            c_start = datetime(py, pm, clamp_day(py, pm, billing_day), 0, 0, 0, tzinfo=tz)
            c_end = datetime(now.year, now.month, cur_anchor_day, 0, 0, 0, tzinfo=tz)
        return c_start, min(c_end, now), f"cycle ({c_start.strftime('%Y-%m-%d')} ~ {c_end.strftime('%Y-%m-%d')})"

    raise ValueError(f"Unknown window: {window}")


def classify_model(model: str, groups: dict[str, list[str]]) -> str:
    m_low = model.lower()
    for group_name, patterns in groups.items():
        if not isinstance(patterns, list):
            continue
        for pat in patterns:
            if fnmatch.fnmatchcase(m_low, str(pat).lower()):
                return group_name
    return "unknown"


def new_bucket() -> dict[str, int]:
    return {"calls": 0, "input": 0, "cache": 0, "output": 0}


def add_bucket(bucket: dict[str, int], in_t: int, ca_t: int, out_t: int) -> None:
    bucket["calls"] += 1
    bucket["input"] += in_t
    bucket["cache"] += ca_t
    bucket["output"] += out_t


def enrich_bucket(bucket: dict[str, int]) -> dict[str, Any]:
    in_t = bucket["input"]
    ca_t = bucket["cache"]
    out_t = bucket["output"]
    denom = in_t + ca_t
    hit_rate = (ca_t / denom) if denom > 0 else 0.0
    return {
        "calls": bucket["calls"],
        "input_tokens": in_t,
        "cache_read_tokens": ca_t,
        "output_tokens": out_t,
        "cache_hit_rate": round(hit_rate, 4),
        "total_no_cache": in_t + out_t,
        "total_with_cache": in_t + ca_t + out_t,
    }


def find_transcripts(data_root: Path) -> list[Path]:
    brain_dir = data_root / "brain"
    if not brain_dir.exists():
        return []
    return sorted(brain_dir.glob("*/.system_generated/logs/transcript.jsonl"))


def extract_conversation_id(transcript_path: Path) -> str:
    # <data_root>/brain/<conv_id>/.system_generated/logs/transcript.jsonl
    try:
        return transcript_path.parents[2].name
    except IndexError:
        return transcript_path.parent.name


TOKEN_FIELDS = {
    "input": ("input_tokens",),
    "cache": ("cache_read_tokens", "cache_read_input_tokens", "cache_read"),
    "creation": ("cache_creation_tokens", "cache_creation_input_tokens", "cache_creation"),
    "output": ("output_tokens",),
}
TOKEN_MARKERS = tuple(f'"{name}"' for names in TOKEN_FIELDS.values() for name in names)


def parse_usage(obj: dict[str, Any]) -> tuple[dict[str, int], bool]:
    """Return valid counts and whether any field was malformed. Prefer the first valid alias."""
    counts = {}
    malformed = False
    for field, names in TOKEN_FIELDS.items():
        for name in names:
            if name not in obj:
                continue
            value = obj[name]
            if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
                malformed = True
                continue
            try:
                count = int(value)
            except (TypeError, ValueError, OverflowError):
                malformed = True
                continue
            if count < 0:
                malformed = True
                continue
            counts[field] = count
            break
    return counts, malformed


def scan_transcripts(
    transcripts: list[Path],
    tz: tzinfo,
    groups_cfg: dict[str, list[str]],
    start_dt: datetime | None,
    end_dt: datetime | None,
    group_filter: set[str] | None,
    allowed_statuses: set[str] | None,
) -> dict[str, Any]:
    by_group: dict[str, dict[str, int]] = defaultdict(new_bucket)
    by_model: dict[str, dict[str, int]] = defaultdict(new_bucket)
    by_day_group: dict[tuple[str, str], dict[str, int]] = defaultdict(new_bucket)
    by_conv: dict[str, dict[str, Any]] = {}
    total = new_bucket()

    seen_keys: set[tuple[Any, ...]] = set()
    malformed_lines = 0
    skipped_status = 0
    duplicate_records = 0
    matched_records = 0
    raw_models_seen: set[str] = set()
    earliest_dt: datetime | None = None
    latest_dt: datetime | None = None

    for path in transcripts:
        conv_id = extract_conversation_id(path)
        try:
            fh = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue

        with fh:
            for line in fh:
                if not any(marker in line for marker in TOKEN_MARKERS):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    malformed_lines += 1
                    continue

                if not isinstance(obj, dict) or obj.get("source") != "MODEL":
                    continue
                model = obj.get("model")
                if not model:
                    continue
                model = str(model)
                raw_models_seen.add(model)

                status = str(obj.get("status") or "")
                if allowed_statuses is not None and status.upper() not in allowed_statuses:
                    skipped_status += 1
                    continue

                created_raw = obj.get("created_at")
                if not created_raw:
                    continue
                try:
                    dt = parse_iso_datetime(str(created_raw), tz)
                except ValueError:
                    malformed_lines += 1
                    continue

                if earliest_dt is None or dt < earliest_dt:
                    earliest_dt = dt
                if latest_dt is None or dt > latest_dt:
                    latest_dt = dt

                if start_dt is not None and dt < start_dt:
                    continue
                if end_dt is not None and dt > end_dt:
                    continue

                counts, malformed = parse_usage(obj)
                if malformed:
                    malformed_lines += 1
                if not counts:
                    continue

                dedup_key = (
                    str(path),
                    obj.get("step_index"),
                    obj.get("source"),
                    obj.get("type"),
                    model,
                    created_raw,
                )
                if dedup_key in seen_keys:
                    duplicate_records += 1
                    continue
                seen_keys.add(dedup_key)

                grp = classify_model(model, groups_cfg)
                if group_filter is not None and grp not in group_filter:
                    continue

                # Cache writes are fresh input, so they must not increase the hit rate.
                in_t = counts.get("input", 0) + counts.get("creation", 0)
                ca_t = counts.get("cache", 0)
                out_t = counts.get("output", 0)

                matched_records += 1
                add_bucket(total, in_t, ca_t, out_t)
                add_bucket(by_group[grp], in_t, ca_t, out_t)
                add_bucket(by_model[model], in_t, ca_t, out_t)

                day_str = dt.strftime("%Y-%m-%d")
                add_bucket(by_day_group[(day_str, grp)], in_t, ca_t, out_t)

                if conv_id not in by_conv:
                    by_conv[conv_id] = {
                        "bucket": new_bucket(),
                        "models": defaultdict(int),
                        "first": dt,
                        "last": dt,
                    }
                c = by_conv[conv_id]
                add_bucket(c["bucket"], in_t, ca_t, out_t)
                c["models"][model] += in_t + ca_t + out_t
                if dt < c["first"]:
                    c["first"] = dt
                if dt > c["last"]:
                    c["last"] = dt

    return {
        "total": total,
        "by_group": by_group,
        "by_model": by_model,
        "by_day_group": by_day_group,
        "by_conv": by_conv,
        "meta": {
            "transcript_files": len(transcripts),
            "matched_records": matched_records,
            "malformed_lines": malformed_lines,
            "skipped_status": skipped_status,
            "duplicate_records": duplicate_records,
            "raw_models_seen": sorted(raw_models_seen),
            "earliest_record": earliest_dt.isoformat() if earliest_dt else None,
            "latest_record": latest_dt.isoformat() if latest_dt else None,
        },
    }


def fmt_int(n: int) -> str:
    return f"{n:,}"


def fmt_pct(r: float) -> str:
    return f"{r * 100:.1f}%"


def render_table(headers: list[str], rows: list[list[str]], right_align: set[int]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(cols: list[str]) -> str:
        parts = []
        for i, c in enumerate(cols):
            if i in right_align:
                parts.append(c.rjust(widths[i]))
            else:
                parts.append(c.ljust(widths[i]))
        return "| " + " | ".join(parts) + " |"

    sep = "| " + " | ".join(
        ("-" * max(3, widths[i] - 1) + ":") if i in right_align else ("-" * max(3, widths[i]))
        for i in range(len(headers))
    ) + " |"

    lines = [fmt_row(headers), sep]
    lines.extend(fmt_row(r) for r in rows)
    return "\n".join(lines)


def cmd_stats(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser()
    config, config_exists, warnings = load_config(config_path)
    tz_str = args.tz or config.get("timezone") or "Asia/Shanghai"
    tz, tz_label = parse_timezone(tz_str)
    data_root = resolve_data_root(args.data_root, config)
    now = datetime.now(tz)

    start_dt, end_dt, window_desc = resolve_window(
        args.window, args.from_date, args.to_date, tz, config, now
    )

    group_filter: set[str] | None = None
    if args.group:
        group_filter = {g.strip() for g in args.group.split(",") if g.strip()}

    allowed_statuses: set[str] | None
    if args.include_status.upper() == "ALL":
        allowed_statuses = None
    else:
        allowed_statuses = {s.strip().upper() for s in args.include_status.split(",") if s.strip()}

    transcripts = find_transcripts(data_root)
    result = scan_transcripts(
        transcripts=transcripts,
        tz=tz,
        groups_cfg=config["groups"],
        start_dt=start_dt,
        end_dt=end_dt,
        group_filter=group_filter,
        allowed_statuses=allowed_statuses,
    )

    aliases: dict[str, str] = config.get("aliases", {})
    groups_cfg: dict[str, list[str]] = config.get("groups", {})

    summary = enrich_bucket(result["total"])
    group_order = list(groups_cfg.keys()) + ["unknown"]
    by_group_out = []
    for g in group_order:
        if g in result["by_group"]:
            by_group_out.append({"group": g, **enrich_bucket(result["by_group"][g])})

    by_model_out = []
    for m, b in result["by_model"].items():
        grp = classify_model(m, groups_cfg)
        by_model_out.append({
            "group": grp,
            "model_id": m,
            "model": aliases.get(m, m),
            **enrich_bucket(b),
        })
    by_model_out.sort(
        key=lambda x: (
            group_order.index(x["group"]) if x["group"] in group_order else 999,
            -x["total_with_cache"],
        )
    )

    by_day_out = []
    if args.by_day:
        for (day_str, grp), b in sorted(result["by_day_group"].items()):
            by_day_out.append({"date": day_str, "group": grp, **enrich_bucket(b)})

    top_conv_out = []
    if args.top and args.top > 0:
        ranked = sorted(
            result["by_conv"].items(),
            key=lambda kv: kv[1]["bucket"]["input"] + kv[1]["bucket"]["cache"] + kv[1]["bucket"]["output"],
            reverse=True,
        )[: args.top]
        for cid, info in ranked:
            primary_m = max(info["models"].items(), key=lambda kv: kv[1])[0]
            top_conv_out.append({
                "conversation_id": cid,
                "primary_model": aliases.get(primary_m, primary_m),
                "first_at": info["first"].strftime("%Y-%m-%d %H:%M"),
                "last_at": info["last"].strftime("%Y-%m-%d %H:%M"),
                **enrich_bucket(info["bucket"]),
            })

    payload: dict[str, Any] = {
        "meta": {
            "window": window_desc,
            "start": start_dt.isoformat() if start_dt else None,
            "end": end_dt.isoformat() if end_dt else None,
            "timezone": tz_label,
            "group_filter": sorted(group_filter) if group_filter else None,
            "config_path": str(config_path),
            "config_exists": config_exists,
            "data_root": str(data_root),
            "transcript_files": result["meta"]["transcript_files"],
            "matched_records": result["meta"]["matched_records"],
            "scope_note": "Local Antigravity transcripts only (excludes web Gemini and other devices). input_tokens and cache_read_tokens are mutually exclusive.",
        },
        "summary": summary,
        "by_group": by_group_out,
        "by_model": by_model_out,
    }
    if args.by_day:
        payload["by_day"] = by_day_out
    if args.top and args.top > 0:
        payload["top_conversations"] = top_conv_out
    if warnings:
        payload["warnings"] = warnings

    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    # Markdown table output
    print(f"Window: {window_desc} | TZ: {tz_label} | Files: {result['meta']['transcript_files']}")
    if group_filter:
        print(f"Group filter: {', '.join(sorted(group_filter))}")
    if not config_exists:
        print(f"Note: Config not found at {config_path}; using defaults. Run 'config init' to set ultra_start.")
    for w in warnings:
        print(f"Warning: {w}")
    print()

    if summary["calls"] == 0:
        print("No matching model token records found in this window.")
        return 0

    print("### Summary by Group")
    grp_rows = [
        [
            r["group"],
            fmt_int(r["calls"]),
            fmt_int(r["input_tokens"]),
            fmt_int(r["cache_read_tokens"]),
            fmt_int(r["output_tokens"]),
            fmt_pct(r["cache_hit_rate"]),
            fmt_int(r["total_no_cache"]),
            fmt_int(r["total_with_cache"]),
        ]
        for r in by_group_out
    ]
    grp_rows.append([
        "TOTAL",
        fmt_int(summary["calls"]),
        fmt_int(summary["input_tokens"]),
        fmt_int(summary["cache_read_tokens"]),
        fmt_int(summary["output_tokens"]),
        fmt_pct(summary["cache_hit_rate"]),
        fmt_int(summary["total_no_cache"]),
        fmt_int(summary["total_with_cache"]),
    ])
    print(
        render_table(
            ["Group", "Calls", "Input", "Cache Read", "Output", "Hit%", "No-Cache", "Total"],
            grp_rows,
            {1, 2, 3, 4, 5, 6, 7},
        )
    )
    print()

    print("### Breakdown by Model")
    mdl_rows = [
        [
            r["group"],
            r["model"],
            fmt_int(r["calls"]),
            fmt_int(r["input_tokens"]),
            fmt_int(r["cache_read_tokens"]),
            fmt_int(r["output_tokens"]),
            fmt_pct(r["cache_hit_rate"]),
            fmt_int(r["total_no_cache"]),
            fmt_int(r["total_with_cache"]),
        ]
        for r in by_model_out
    ]
    print(
        render_table(
            ["Group", "Model", "Calls", "Input", "Cache Read", "Output", "Hit%", "No-Cache", "Total"],
            mdl_rows,
            {2, 3, 4, 5, 6, 7, 8},
        )
    )

    if args.by_day and by_day_out:
        print()
        print("### Daily Trend")
        day_rows = [
            [
                r["date"],
                r["group"],
                fmt_int(r["calls"]),
                fmt_int(r["input_tokens"]),
                fmt_int(r["cache_read_tokens"]),
                fmt_int(r["output_tokens"]),
                fmt_pct(r["cache_hit_rate"]),
                fmt_int(r["total_no_cache"]),
                fmt_int(r["total_with_cache"]),
            ]
            for r in by_day_out
        ]
        print(
            render_table(
                ["Date", "Group", "Calls", "Input", "Cache Read", "Output", "Hit%", "No-Cache", "Total"],
                day_rows,
                {2, 3, 4, 5, 6, 7, 8},
            )
        )

    if args.top and args.top > 0 and top_conv_out:
        print()
        print(f"### Top {len(top_conv_out)} Conversations (ID only, no prompt content)")
        conv_rows = [
            [
                r["conversation_id"],
                r["primary_model"],
                f"{r['first_at']} ~ {r['last_at']}",
                fmt_int(r["calls"]),
                fmt_int(r["total_no_cache"]),
                fmt_int(r["total_with_cache"]),
            ]
            for r in top_conv_out
        ]
        print(
            render_table(
                ["Conversation ID", "Primary Model", "Time Range", "Calls", "No-Cache", "Total"],
                conv_rows,
                {3, 4, 5},
            )
        )

    print()
    print("Note: Local Antigravity transcripts only (excludes web Gemini / other devices). Input & Cache Read are mutually exclusive.")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser()
    config, config_exists, warnings = load_config(config_path)
    tz, tz_label = parse_timezone(args.tz or config.get("timezone"))
    data_root = resolve_data_root(args.data_root, config)
    brain_dir = data_root / "brain"
    transcripts = find_transcripts(data_root)

    scan = scan_transcripts(
        transcripts=transcripts,
        tz=tz,
        groups_cfg=config["groups"],
        start_dt=None,
        end_dt=None,
        group_filter=None,
        allowed_statuses={"DONE"},
    )
    meta = scan["meta"]
    aliases = config.get("aliases", {})

    print("=== agy-token-stats doctor ===")
    print(f"Config path      : {config_path} ({'OK' if config_exists else 'MISSING - using defaults'})")
    print(f"Timezone         : {tz_label}")
    print(f"Ultra start      : {config.get('ultra_start') or '(not set)'}")
    print(f"Billing day      : {config.get('billing_day')}")
    print(f"Data root        : {data_root} ({'OK' if data_root.exists() else 'NOT FOUND'})")
    print(f"Brain dir        : {brain_dir} ({'OK' if brain_dir.exists() else 'NOT FOUND'})")
    print(f"Transcript files : {meta['transcript_files']}")
    print(f"Valid DONE calls : {meta['matched_records']}")
    print(f"Skipped non-DONE : {meta['skipped_status']}")
    print(f"Duplicate skipped: {meta['duplicate_records']}")
    print(f"Malformed lines  : {meta['malformed_lines']}")
    print(f"Time span        : {meta['earliest_record']} ~ {meta['latest_record']}")
    for w in warnings:
        print(f"Warning          : {w}")

    print()
    print("Discovered raw models:")
    unmapped = []
    unaliased = []
    for m in meta["raw_models_seen"]:
        grp = classify_model(m, config["groups"])
        alias = aliases.get(m)
        if grp == "unknown":
            unmapped.append(m)
        if not alias:
            unaliased.append(m)
        print(f"  - {m:34s} -> group={grp:12s} alias={alias or '(none)'}")

    if unmapped:
        print(f"\nAction suggested: {len(unmapped)} model(s) fell into 'unknown': {', '.join(unmapped)}")
    if unaliased:
        print(f"Info: {len(unaliased)} model(s) have no display alias yet: {', '.join(unaliased)}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser()

    if args.config_action == "init":
        if config_path.exists() and not args.force:
            print(f"Config already exists at {config_path}. Pass --force to overwrite.", file=sys.stderr)
            return 1
        cfg = {
            "timezone": args.tz or DEFAULT_CONFIG["timezone"],
            "ultra_start": args.ultra_start or datetime.now().astimezone().isoformat(timespec="seconds"),
            "billing_day": args.billing_day if args.billing_day is not None else 1,
            "data_root": DEFAULT_CONFIG["data_root"],
            "groups": DEFAULT_CONFIG["groups"],
            "aliases": DEFAULT_CONFIG["aliases"],
        }
        # Validate before writing
        tz, _ = parse_timezone(cfg["timezone"])
        parse_iso_datetime(cfg["ultra_start"], tz)
        if not (1 <= int(cfg["billing_day"]) <= 31):
            raise ValueError("billing_day must be between 1 and 31")

        config_path.parent.mkdir(parents=True, exist_ok=True)
        with config_path.open("w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        print(f"Wrote personal config to {config_path}")
        return 0

    if args.config_action == "show":
        cfg, exists, warnings = load_config(config_path)
        print(json.dumps({"config_path": str(config_path), "exists": exists, "warnings": warnings, "config": cfg}, ensure_ascii=False, indent=2))
        return 0

    if args.config_action == "validate":
        if not config_path.exists():
            print(f"ERROR: Config file does not exist: {config_path}", file=sys.stderr)
            return 1
        cfg, _, warnings = load_config(config_path)
        tz, tz_label = parse_timezone(cfg.get("timezone"))
        if cfg.get("ultra_start"):
            parse_iso_datetime(str(cfg["ultra_start"]), tz)
        bd = int(cfg.get("billing_day") or 0)
        if not (1 <= bd <= 31):
            raise ValueError(f"billing_day must be 1..31, got {bd}")
        if not isinstance(cfg.get("groups"), dict):
            raise ValueError("groups must be a JSON object")
        print(f"OK: {config_path} is valid (tz={tz_label}, billing_day={bd}, groups={list(cfg['groups'].keys())})")
        for w in warnings:
            print(f"Warning: {w}")
        return 0

    return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agy_token_stats.py",
        description="Analyze local Antigravity transcript token usage.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # stats
    ps = sub.add_parser("stats", help="Aggregate token usage statistics")
    ps.add_argument(
        "--window",
        choices=["ultra", "cycle", "today", "yesterday", "7d", "30d", "all"],
        default="ultra",
        help="Time window preset (default: ultra)",
    )
    ps.add_argument("--from", dest="from_date", help="Custom start ISO date/datetime")
    ps.add_argument("--to", dest="to_date", help="Custom end ISO date/datetime")
    ps.add_argument("--tz", help="Override timezone (e.g. Asia/Shanghai or +08:00)")
    ps.add_argument("--group", help="Filter by group name(s), comma-separated (e.g. official)")
    ps.add_argument("--by-day", action="store_true", help="Include daily trend breakdown")
    ps.add_argument("--top", type=int, default=0, help="Show top N conversations by total tokens (ID only)")
    ps.add_argument(
        "--include-status",
        default="DONE",
        help="Comma-separated step statuses to include, or ALL (default: DONE)",
    )
    ps.add_argument("--format", choices=["table", "json"], default="table", help="Output format")
    ps.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to personal config JSON")
    ps.add_argument("--data-root", help="Override Antigravity data root (default: ~/.gemini/antigravity)")
    ps.set_defaults(func=cmd_stats)

    # doctor
    pd = sub.add_parser("doctor", help="Inspect environment, config, and discovered models")
    pd.add_argument("--tz", help="Override timezone")
    pd.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to personal config JSON")
    pd.add_argument("--data-root", help="Override Antigravity data root")
    pd.set_defaults(func=cmd_doctor)

    # config
    pc = sub.add_parser("config", help="Manage personal configuration (~/.agy-token-stats.json)")
    pc.add_argument("config_action", choices=["init", "show", "validate"])
    pc.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to personal config JSON")
    pc.add_argument("--force", action="store_true", help="Overwrite existing config on init")
    pc.add_argument("--tz", help="Timezone for config init")
    pc.add_argument("--ultra-start", help="Ultra subscription start ISO datetime for config init")
    pc.add_argument("--billing-day", type=int, help="Monthly billing day (1-31) for config init")
    pc.set_defaults(func=cmd_config)

    return p


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
