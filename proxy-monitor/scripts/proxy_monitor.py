#!/usr/bin/env python3
"""Proxy Monitor CLI — zero-dependency Python 3 stdlib proxy quality monitor.

Benchmarks and continuously monitors a local proxy (default http://127.0.0.1:7890)
for AI-coding readiness (Anthropic/OpenAI/Gemini/Antigravity reachability, WAF &
geo-blocks, exit IP/ASN/country drift & LB flapping, ~110s slow-stream & 65s silent
idle-tunnel survival, peak vs off-peak latency & throughput) with multi-source
(`airport/node`) switching, resuming, SQLite WAL storage, and PASS/WARNING/FAIL grading.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import ssl
import struct
import subprocess
import sys
import threading
import time
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import unquote, urlsplit, urlunsplit

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Constants & Defaults
# ---------------------------------------------------------------------------

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFLICT = 2

DEFAULT_STATE_DIR = Path.home() / ".proxy-monitor"

DEFAULT_CONFIG: dict[str, Any] = {
    "proxy_url": "http://127.0.0.1:7890",
    "timezone": "Asia/Shanghai",
    "peak_window": "20:00-23:30",
    "tick_interval_sec": 300,
    "ip_check_interval_sec": 900,
    "slow_stream_interval_sec": 1800,
    "idle_test_interval_sec": 3600,
    "speed_hours": [10, 15, 21],
    "speed_slot_tolerance_min": 20,
    "daily_cap_mb_global": 100,
    "daily_cap_mb_per_source": 45,
    "forbidden_countries": ["HK", "CN", "MO"],
    "min_active_hours": 24,
    "min_peak_windows": 2,
    "sleep_gap_threshold_sec": 420,
}

# Fixed offsets fallback for common IANA zones on Windows without tzdata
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
    "EUROPE/LONDON": 0,
    "AMERICA/LOS_ANGELES": -8,
    "AMERICA/NEW_YORK": -5,
}

PROBE_SPECS: list[tuple[str, str, str]] = [
    ("gstatic_204", "https://www.gstatic.com/generate_204", "GET"),
    ("cf_204", "https://cp.cloudflare.com/generate_204", "GET"),
    ("github", "https://api.github.com/zen", "GET"),
    ("anthropic", "https://api.anthropic.com/v1/models", "GET"),
    ("openai", "https://api.openai.com/v1/models", "GET"),
    ("antigravity", "https://antigravity.google.com", "HEAD"),
    ("gemini", "https://generativelanguage.googleapis.com/v1beta/models", "GET"),
]

TRANSIT_TARGETS = ("gstatic_204", "cf_204")
AI_TARGETS = ("anthropic", "openai", "antigravity", "gemini")

IPIFY_URL = "https://api.ipify.org"
CF_TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
AI_TRACE_URLS = (
    "https://claude.ai/cdn-cgi/trace",
    "https://chatgpt.com/cdn-cgi/trace",
)
IPINFO_URL = "https://ipinfo.io/json"

SLOW_STREAM_URL = "https://speed.cloudflare.com/__down?bytes=122880"
SLOW_STREAM_BYTES = 122880
SLOW_STREAM_MAX_TIME = 145
SLOW_STREAM_RATE = "1K"

IDLE_HOST = "cp.cloudflare.com"
IDLE_PORT = 443
IDLE_SLEEP_SEC = 65

SPEED_TEST_URL = "https://speed.cloudflare.com/__down?bytes=10485760"
SPEED_TEST_BYTES = 10485760
SPEED_TEST_MAX_TIME = 60

CURL_CONNECT_TIMEOUT = 8
CURL_PROBE_MAX_TIME = 15
CURL_METRICS_SENTINEL = "\n__PM_CURL_METRICS__\n"
CURL_WRITE_OUT = (
    "%{http_code}|%{content_type}|%{time_appconnect}|"
    "%{time_starttransfer}|%{time_total}|%{size_download}|%{exitcode}"
)

FLAP_DELAY_SEC = 3.0
DRIFT_FOLLOWUP_DELAY_SEC = 30.0
LOG_MAX_BYTES = 2 * 1024 * 1024
MIB = 1024 * 1024

RUNTIME_PROXY_ENV = "PROXY_MONITOR_RUNTIME_PROXY"
STATE_DIR_ENV = "PROXY_MONITOR_STATE_DIR"

# Internal stop-check hook used only during daemon execution (keeps idle_tunnel_test signature clean)
_ACTIVE_STOP_CHECK: Callable[[], bool] | None = None


# ---------------------------------------------------------------------------
# Stdio, Time, Unicode & Formatting Helpers
# ---------------------------------------------------------------------------


def configure_stdio() -> None:
    """Safely configure stdout/stderr for UTF-8 on Windows without crashing."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def now_utc() -> float:
    """Return current UTC epoch timestamp as float (mockable in tests)."""
    return time.time()


def _now_epoch() -> float:
    """Normalize now_utc() return value (float or datetime) into UTC epoch float."""
    val = now_utc()
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc).timestamp()
        return val.timestamp()
    return float(val)


def parse_timezone(tz_name: str | None) -> tuple[tzinfo, str]:
    """Resolve timezone string into a tzinfo object without requiring tzdata."""
    if not tz_name or tz_name.strip().lower() == "local":
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        return local_tz, str(local_tz)

    raw = tz_name.strip()
    m = re.fullmatch(r"(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?", raw, re.IGNORECASE)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        minutes = int(m.group(3) or 0)
        offset = timedelta(hours=sign * hours, minutes=sign * minutes)
        label = f"{m.group(1)}{hours:02d}:{minutes:02d}"
        return timezone(offset, name=label), label

    if ZoneInfo is not None:
        try:
            zi = ZoneInfo(raw)
            return zi, raw
        except Exception:
            pass

    upper = raw.upper()
    if upper in COMMON_TZ_OFFSETS:
        h = COMMON_TZ_OFFSETS[upper]
        return timezone(timedelta(hours=h), name=raw), raw

    raise ValueError(
        f"Unsupported timezone '{tz_name}'. Use an IANA zone or offset like '+08:00'."
    )


def epoch_to_local(epoch: float, tz: tzinfo) -> datetime:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).astimezone(tz)


def format_local_ts(epoch: float | None, tz: tzinfo, *, iso_short: bool = False) -> str:
    if epoch is None:
        return "-"
    dt = epoch_to_local(epoch, tz)
    if iso_short:
        return dt.strftime("%Y-%m-%dT%H:%M")
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def format_local_iso(epoch: float | None, tz: tzinfo) -> str | None:
    if epoch is None:
        return None
    return epoch_to_local(epoch, tz).isoformat(timespec="seconds")


def local_date_str(epoch: float, tz: tzinfo) -> str:
    return epoch_to_local(epoch, tz).strftime("%Y-%m-%d")


def local_day_bounds(epoch: float, tz: tzinfo) -> tuple[float, float]:
    dt = epoch_to_local(epoch, tz)
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return start.timestamp(), end.timestamp()


def parse_peak_window(spec: str) -> tuple[int, int]:
    """Parse 'HH:MM-HH:MM' into (start_minute, end_minute)."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", spec or "")
    if not m:
        raise ValueError(f"Invalid peak_window '{spec}'. Expected 'HH:MM-HH:MM'.")
    sh, sm, eh, em = (int(g) for g in m.groups())
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 24 and 0 <= em <= 59):
        raise ValueError(f"Invalid peak_window time values in '{spec}'.")
    if eh == 24 and em != 0:
        raise ValueError(f"Invalid peak_window end time in '{spec}'.")
    return sh * 60 + sm, eh * 60 + em


def is_peak_ts(epoch: float, cfg: dict[str, Any], tz: tzinfo) -> int:
    """Return 1 if epoch falls in configured local peak window, else 0."""
    start_m, end_m = parse_peak_window(str(cfg.get("peak_window", DEFAULT_CONFIG["peak_window"])))
    dt = epoch_to_local(epoch, tz)
    cur_m = dt.hour * 60 + dt.minute
    if start_m <= end_m:
        return 1 if (start_m <= cur_m < end_m) else 0
    return 1 if (cur_m >= start_m or cur_m < end_m) else 0


def parse_since_ts(value: str, tz: tzinfo, now_ts: float | None = None) -> float:
    """Parse --since timestamp (ISO with offset, naive local, HH:MM today local, or epoch)."""
    s = value.strip()
    if not s:
        raise ValueError("Timestamp cannot be empty.")

    # Raw numeric UTC epoch (>= year 2001)
    if re.fullmatch(r"\d{10}(?:\.\d+)?", s):
        return float(s)

    ref_epoch = _now_epoch() if now_ts is None else float(now_ts)
    ref_local = epoch_to_local(ref_epoch, tz)

    # HH:MM or HH:MM:SS -> today in configured local timezone (subtract 1 day if in future)
    m_hm = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if m_hm:
        hh = int(m_hm.group(1))
        mm = int(m_hm.group(2))
        ss = int(m_hm.group(3) or 0)
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
            raise ValueError(f"Invalid time '{value}'.")
        dt = ref_local.replace(hour=hh, minute=mm, second=ss, microsecond=0)
        if dt.timestamp() > ref_epoch:
            dt = dt - timedelta(days=1)
        return dt.timestamp()

    # Date only YYYY-MM-DD -> local midnight
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        y, mo, d = (int(p) for p in s.split("-"))
        return datetime(y, mo, d, 0, 0, 0, tzinfo=tz).timestamp()

    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(
            f"Invalid timestamp '{value}'. Use ISO-8601 (e.g. '2026-12-12T03:12' or "
            "'2026-12-12T03:12+08:00') or local 'HH:MM'."
        ) from exc

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.timestamp()


def parse_duration_sec(value: str) -> float:
    """Parse duration like '24h', '6h', '7d', '30m', '120s' into seconds."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhdSMHD])\s*", value or "")
    if not m:
        raise ValueError(f"Invalid duration '{value}'. Expected e.g. '24h', '7d', '30m'.")
    num = float(m.group(1))
    unit = m.group(2).lower()
    mult = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]
    if num <= 0:
        raise ValueError(f"Duration must be positive: '{value}'.")
    return num * mult


def display_width(s: str) -> int:
    """Compute terminal column width accounting for CJK double-width glyphs."""
    width = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        eaw = unicodedata.east_asian_width(ch)
        width += 2 if eaw in ("W", "F") else 1
    return width


def pad_display(s: str, width: int, align: str = "left") -> str:
    """Pad string to terminal display width safely for CJK/Unicode text."""
    pad = max(0, width - display_width(s))
    if align == "right":
        return (" " * pad) + s
    return s + (" " * pad)


def render_table(
    headers: list[str],
    rows: list[list[str]],
    aligns: list[str] | None = None,
) -> str:
    """Render an aligned plain-text table using CJK-safe display widths."""
    if aligns is None:
        aligns = ["left"] * len(headers)
    widths = [display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], display_width(str(cell)))
    lines: list[str] = []
    lines.append(
        "  ".join(pad_display(h, widths[i], aligns[i]) for i, h in enumerate(headers)).rstrip()
    )
    lines.append("  ".join("-" * w for w in widths).rstrip())
    for row in rows:
        cells = [
            pad_display(str(row[i]) if i < len(row) else "", widths[i], aligns[i])
            for i in range(len(headers))
        ]
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


def json_dumps_utf8(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Pure Functions (Contract: no DB or network side effects)
# ---------------------------------------------------------------------------


def parse_source_name(s: str) -> tuple[str, str]:
    """Validate and NFC-normalize a source name, returning (name, group_name).

    Accepts Unicode/Chinese names such as 'ele/美高专3' -> ('ele/美高专3', 'ele').
    Rejects empty strings, control chars, leading/trailing '/', '//', or blank segments.
    """
    if not isinstance(s, str):
        raise ValueError("Source name must be a string.")
    name = unicodedata.normalize("NFC", s).strip()
    if not name:
        raise ValueError("Source name cannot be empty.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("Source name cannot contain control characters.")
    if name.startswith("/") or name.endswith("/") or "//" in name:
        raise ValueError(
            f"Invalid source name '{s}': cannot start/end with '/' or contain '//'."
        )
    parts = name.split("/")
    if any(not p.strip() for p in parts):
        raise ValueError(f"Invalid source name '{s}': empty path segment.")
    group = name.split("/", 1)[0]
    return name, group


def redact_proxy(url: str | None) -> str:
    """Strip user:pass@ credentials from a proxy URL cleanly."""
    if not url:
        return ""
    raw = str(url).strip()
    if not raw:
        return ""
    try:
        has_scheme = "://" in raw
        parsed = urlsplit(raw if has_scheme else f"http://{raw}")
        host = parsed.hostname
        if host:
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            try:
                port = f":{parsed.port}" if parsed.port is not None else ""
            except ValueError:
                port = ""
            netloc = f"{host}{port}"
            scheme = parsed.scheme or "http"
            return urlunsplit((scheme, netloc, parsed.path, "", ""))
    except Exception:
        pass
    # Regex fallback for malformed URLs so credentials still never leak
    return re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@", r"\1", raw)


def _redact_text_creds(text: str) -> str:
    return re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@", r"\1", text)


def classify_probe(
    target: str,
    http_code: int | None,
    content_type: str | None,
    curl_rc: int | None,
) -> str:
    """Classify a single HTTP probe result into 'ok', 'warn', or 'fail'."""
    rc = 0 if curl_rc is None else int(curl_rc)
    code = 0 if http_code is None else int(http_code)
    ct = (content_type or "").lower()

    if rc != 0 or code == 0:
        return "fail"

    if target in ("gstatic_204", "cf_204"):
        return "ok" if code == 204 else "fail"

    if target == "github":
        if code == 200:
            return "ok"
        if code == 403:
            return "warn"
        return "fail"

    if target in ("anthropic", "openai"):
        if code in (200, 401) and "json" in ct:
            return "ok"
        if code == 429 and "json" in ct:
            return "warn"
        if code == 403 or "html" in ct or code >= 500:
            return "fail"
        return "fail"

    if target == "antigravity":
        if 200 <= code < 400:
            return "ok"
        if code == 429:
            return "warn"
        return "fail"

    if target == "gemini":
        if code in (200, 400, 401, 403) and "json" in ct:
            return "ok"
        if code == 429 or "html" in ct or code >= 500:
            return "fail"
        return "fail"

    return "ok" if 200 <= code < 400 else "fail"


def detect_sleep_gap(
    last_tick_ts: float | None,
    expected_next_ts: float | None,
    tick_start_ts: float,
    tolerance_sec: float,
) -> float:
    """Return gap since last_tick_ts iff wake-up overran expected_next_ts by > tolerance_sec."""
    if last_tick_ts is None or expected_next_ts is None:
        return 0.0
    if (float(tick_start_ts) - float(expected_next_ts)) > float(tolerance_sec):
        return round(float(tick_start_ts) - float(last_tick_ts), 3)
    return 0.0


def percentile(values: list[float], p: float) -> float | None:
    """Linear-interpolated percentile (0..100). Returns None for empty list."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(ordered) - 1)
    if f == c:
        return ordered[f]
    return ordered[f] + (ordered[c] - ordered[f]) * (k - f)


def asn_token(asn_org: str | None) -> str | None:
    """Extract canonical AS number (e.g. 'AS2516') if present, else normalized org string."""
    if not asn_org:
        return None
    s = asn_org.strip()
    if not s:
        return None
    m = re.match(r"^(AS\d+)\b", s, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    return s.upper()


def format_drift_warning(
    since_epoch: float,
    base_country: str | None,
    base_asn: str | None,
    new_country: str | None,
    new_asn: str | None,
    tz: tzinfo,
    target_placeholder: str = "<source>",
) -> str:
    """Format canonical exit-drift warning message."""
    ts_str = format_local_ts(since_epoch, tz, iso_short=True)
    c1 = base_country or "?"
    a1 = asn_token(base_asn) or base_asn or "?"
    c2 = new_country or "?"
    a2 = asn_token(new_asn) or new_asn or "?"
    return (
        f"⚠ EXIT DRIFT since {ts_str}: {c1}/{a1} → {c2}/{a2}. "
        f'Changed node? → reassign --since "{ts_str}" --to {target_placeholder}'
    )


def _worst_level(*levels: str) -> str:
    rank = {"N/A": 0, "PASS": 1, "WARNING": 2, "FAIL": 3}
    best = "N/A"
    for lv in levels:
        if rank.get(lv, 0) > rank[best]:
            best = lv
    return best


def grade(stats: dict[str, Any], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Pure grading function evaluating all 5 dimensions + coverage gate (no DB access).

    Returns:
      {
        "verdict": "PASS" | "WARNING" | "FAIL" | "PRELIMINARY",
        "raw_verdict": "PASS" | "WARNING" | "FAIL",
        "is_preliminary": bool,
        "has_hard_fail": bool,
        "dimensions": {
          "availability": {"level": ..., "reasons": [...]},
          "ai_status": {"level": ..., "reasons": [...]},
          "ip_stability": {"level": ..., "reasons": [...]},
          "streaming": {"level": ..., "reasons": [...]},
          "latency_speed": {"level": ..., "reasons": [...]},
        },
        "reasons": [...],
        "coverage_note": str | None,
      }
    """
    eff_cfg = dict(DEFAULT_CONFIG)
    if cfg:
        eff_cfg.update(cfg)

    min_active_h = float(eff_cfg.get("min_active_hours", 24))
    min_peak_w = int(eff_cfg.get("min_peak_windows", 2))
    forbidden = {str(c).upper() for c in eff_cfg.get("forbidden_countries", ["HK", "CN", "MO"])}

    dimensions: dict[str, dict[str, Any]] = {}
    all_reasons: list[str] = []

    # 1. Availability (All / Peak)
    avail_reasons: list[str] = []
    avail_all = stats.get("avail_all_pct")
    avail_peak = stats.get("avail_peak_pct")
    max_consec = int(stats.get("max_consec_drops", 0) or 0)
    iso_peak_drops = int(stats.get("isolated_peak_drops", 0) or 0)

    if avail_all is None:
        avail_level = "N/A"
    else:
        avail_level = "PASS"
        if avail_all < 98.0:
            avail_level = _worst_level(avail_level, "FAIL")
            avail_reasons.append(f"Availability {avail_all:.2f}% < 98.0% (FAIL threshold)")
        elif avail_all < 99.5:
            avail_level = _worst_level(avail_level, "WARNING")
            avail_reasons.append(f"Availability {avail_all:.2f}% < 99.5% (PASS threshold)")

        if avail_peak is not None:
            if avail_peak < 98.0:
                avail_level = _worst_level(avail_level, "FAIL")
                avail_reasons.append(f"Peak availability {avail_peak:.2f}% < 98.0% (FAIL threshold)")
            elif avail_peak < 99.0:
                avail_level = _worst_level(avail_level, "WARNING")
                avail_reasons.append(f"Peak availability {avail_peak:.2f}% < 99.0% (PASS threshold)")

        if max_consec >= 2:
            avail_level = _worst_level(avail_level, "FAIL")
            avail_reasons.append(
                f"{max_consec} consecutive failed ticks >= 2 (FAIL threshold)"
            )
        elif max_consec == 1 or iso_peak_drops >= 1:
            avail_level = _worst_level(avail_level, "WARNING")
            if iso_peak_drops >= 1:
                avail_reasons.append(
                    f"{iso_peak_drops} isolated peak drop(s) (PASS requires 0)"
                )
            else:
                avail_reasons.append("1 isolated tick drop (PASS requires 0)")

    dimensions["availability"] = {"level": avail_level, "reasons": avail_reasons}

    # 2. AI Status & WAF
    ai_reasons: list[str] = []
    ai_total = int(stats.get("ai_total", 0) or 0)
    ai_ok = int(stats.get("ai_ok", ai_total) or 0)
    geo_blocks = int(stats.get("ai_geo_blocks", 0) or 0)
    waf_html = int(stats.get("ai_waf_html", 0) or 0)
    gemini_fails = int(stats.get("ai_gemini_fails", 0) or 0)
    ai_429 = int(stats.get("ai_429_warns", 0) or 0)
    gh_403 = int(stats.get("github_403_warns", 0) or 0)
    ai_other_fails = int(stats.get("ai_other_fails", 0) or 0)

    if ai_total == 0 and geo_blocks == 0 and waf_html == 0 and gemini_fails == 0:
        ai_level = "N/A"
    else:
        ai_level = "PASS"
        if geo_blocks > 0:
            ai_level = _worst_level(ai_level, "FAIL")
            ai_reasons.append(f"AI geo-block 403 detected ({geo_blocks}x; FAIL > 0)")
        if waf_html >= 2:
            ai_level = _worst_level(ai_level, "FAIL")
            ai_reasons.append(f"Repeated Cloudflare/HTML WAF challenge ({waf_html}x; FAIL >= 2)")
        elif waf_html == 1:
            ai_level = _worst_level(ai_level, "WARNING")
            ai_reasons.append("1 HTML WAF challenge detected (PASS requires 0)")
        if gemini_fails > 0:
            ai_level = _worst_level(ai_level, "FAIL")
            ai_reasons.append(f"Gemini API HTML/429/block failure ({gemini_fails}x; FAIL > 0)")
        if ai_other_fails > 0:
            ai_ok_pct = (100.0 * ai_ok / ai_total) if ai_total > 0 else 0.0
            if ai_ok_pct < 98.0:
                ai_level = _worst_level(ai_level, "FAIL")
                ai_reasons.append(
                    f"AI endpoint failures ({ai_other_fails}x, ok={ai_ok_pct:.1f}% < 98.0%)"
                )
            else:
                ai_level = _worst_level(ai_level, "WARNING")
                ai_reasons.append(
                    f"AI endpoint transient failure(s) ({ai_other_fails}x, ok={ai_ok_pct:.1f}% >= 98.0%)"
                )
        if ai_429 > 0:
            ai_level = _worst_level(ai_level, "WARNING")
            ai_reasons.append(f"AI HTTP 429 rate-limit ({ai_429}x)")
        if gh_403 > 0:
            ai_level = _worst_level(ai_level, "WARNING")
            ai_reasons.append(f"GitHub 403 shared-IP rate-limit ({gh_403}x)")

    dimensions["ai_status"] = {"level": ai_level, "reasons": ai_reasons}

    # 3. IP & Geo Stability
    ip_reasons: list[str] = []
    ip_total = int(stats.get("ip_checks_total", 0) or 0)
    unique_ips = int(stats.get("unique_ips", 0) or 0)
    flaps = int(stats.get("flaps", 0) or 0)
    countries = sorted({str(c).upper() for c in (stats.get("countries") or []) if c})
    forbidden_hits = int(stats.get("forbidden_hits", 0) or 0)
    forbidden_in_countries = [c for c in countries if c in forbidden]
    rule_splits = int(stats.get("rule_splits", 0) or 0)
    country_shifts = int(stats.get("country_shifts", 0) or 0)
    asn_shifts = int(stats.get("asn_shifts", 0) or 0)

    if ip_total == 0 and unique_ips == 0 and flaps == 0 and not countries and forbidden_hits == 0:
        ip_level = "N/A"
    else:
        ip_level = "PASS"
        if flaps > 0:
            ip_level = _worst_level(ip_level, "FAIL")
            ip_reasons.append(f"LB flapping detected ({flaps}x ip1 != ip2; FAIL > 0)")
        if forbidden_hits > 0 or forbidden_in_countries:
            ip_level = _worst_level(ip_level, "FAIL")
            bad = ",".join(forbidden_in_countries) if forbidden_in_countries else "forbidden"
            ip_reasons.append(
                f"Forbidden exit country ({bad}, hits={max(forbidden_hits, len(forbidden_in_countries))}; FAIL > 0)"
            )
        if len(countries) > 1 or country_shifts > 0:
            ip_level = _worst_level(ip_level, "FAIL")
            ip_reasons.append(
                f"Country hop/drift detected ({','.join(countries) or 'shift'}; FAIL > 1 country)"
            )
        if unique_ips > 3:
            ip_level = _worst_level(ip_level, "FAIL")
            ip_reasons.append(f"Too many exit IPs ({unique_ips} > 3; FAIL > 3)")
        elif unique_ips in (2, 3):
            ip_level = _worst_level(ip_level, "WARNING")
            ip_reasons.append(f"{unique_ips} same-country exit IPs (PASS prefers 1 IP)")
        if asn_shifts > 0:
            ip_level = _worst_level(ip_level, "WARNING")
            ip_reasons.append(f"ASN drift detected ({asn_shifts}x)")
        if rule_splits > 0:
            ip_level = _worst_level(ip_level, "WARNING")
            ip_reasons.append(f"CF vs AI domain rule-split ({rule_splits}x)")

    dimensions["ip_stability"] = {"level": ip_level, "reasons": ip_reasons}

    # 4. ~110s Stream / 65s Idle
    stream_reasons: list[str] = []
    slow_total = int(stats.get("slow_total", 0) or 0)
    slow_ok = int(stats.get("slow_ok", 0) or 0)
    slow_pct = stats.get("slow_pass_pct")
    if slow_pct is None and slow_total > 0:
        slow_pct = 100.0 * slow_ok / slow_total
    slow_peak_fails = int(stats.get("slow_peak_fails", 0) or 0)
    slow_60s_cutoffs = int(stats.get("slow_60s_cutoffs", 0) or 0)

    idle_total = int(stats.get("idle_total", 0) or 0)
    idle_ok = int(stats.get("idle_ok", 0) or 0)
    idle_pct = stats.get("idle_pass_pct")
    if idle_pct is None and idle_total > 0:
        idle_pct = 100.0 * idle_ok / idle_total
    idle_fails = stats.get("idle_fails")
    if idle_fails is None:
        idle_fails = max(0, idle_total - idle_ok)
    else:
        idle_fails = int(idle_fails)

    if slow_total == 0 and slow_pct is None and idle_total == 0 and idle_pct is None:
        stream_level = "N/A"
    else:
        stream_level = "PASS"
        if slow_pct is not None:
            if slow_pct < 92.0:
                stream_level = _worst_level(stream_level, "FAIL")
                stream_reasons.append(f"110s slow-stream pass {slow_pct:.1f}% < 92.0% (FAIL threshold)")
            elif slow_pct < 98.0:
                if slow_peak_fails > 0:
                    stream_level = _worst_level(stream_level, "FAIL")
                    stream_reasons.append(
                        f"110s slow-stream pass {slow_pct:.1f}% < 98.0% with {slow_peak_fails} peak fail(s) (WARNING allows non-peak only)"
                    )
                else:
                    stream_level = _worst_level(stream_level, "WARNING")
                    stream_reasons.append(
                        f"110s slow-stream pass {slow_pct:.1f}% < 98.0% (non-peak only)"
                    )
        if slow_60s_cutoffs >= 2:
            stream_level = _worst_level(stream_level, "FAIL")
            stream_reasons.append(
                f"Repeatable ~60s slow-stream cutoff ({slow_60s_cutoffs}x; FAIL >= 2)"
            )
        if idle_pct is not None:
            if idle_fails >= 2 or (idle_total >= 20 and idle_pct < 95.0):
                stream_level = _worst_level(stream_level, "FAIL")
                stream_reasons.append(
                    f"65s idle-tunnel pass {idle_pct:.1f}% ({idle_fails} fail(s) — repeatable ~60s cutoff)"
                )
            elif idle_pct < 95.0:
                stream_level = _worst_level(stream_level, "WARNING")
                stream_reasons.append(
                    f"65s idle-tunnel pass {idle_pct:.1f}% < 95.0% ({idle_fails} isolated fail)"
                )

    dimensions["streaming"] = {"level": stream_level, "reasons": stream_reasons}

    # 5. Peak Latency & Speed
    ls_reasons: list[str] = []
    use_peak_lat = stats.get("peak_p95_ms") is not None or stats.get("peak_p50_ms") is not None
    lat_scope = "Peak" if use_peak_lat else "Overall"
    p50 = stats.get("peak_p50_ms") if use_peak_lat else stats.get("overall_p50_ms")
    p95 = stats.get("peak_p95_ms") if use_peak_lat else stats.get("overall_p95_ms")
    jitter = stats.get("peak_jitter_ms") if use_peak_lat else stats.get("overall_jitter_ms")
    if jitter is None and p50 is not None and p95 is not None:
        jitter = max(0.0, float(p95) - float(p50))

    use_peak_spd = stats.get("peak_speed_median_mbps") is not None
    spd_scope = "Peak" if use_peak_spd else "Overall"
    spd_mbps = (
        stats.get("peak_speed_median_mbps")
        if use_peak_spd
        else stats.get("overall_speed_median_mbps")
    )
    spd_total = int(stats.get("speed_total", 0) or 0)
    spd_ok = int(stats.get("speed_ok", 0) or 0)

    if p50 is None and p95 is None and spd_mbps is None and spd_total == 0:
        ls_level = "N/A"
    else:
        ls_level = "PASS"
        if p95 is not None:
            if float(p95) > 1800.0:
                ls_level = _worst_level(ls_level, "FAIL")
                ls_reasons.append(f"{lat_scope} P95 latency {p95:.0f}ms > 1800ms (FAIL threshold)")
            elif float(p95) > 1000.0:
                ls_level = _worst_level(ls_level, "WARNING")
                ls_reasons.append(f"{lat_scope} P95 latency {p95:.0f}ms > 1000ms (PASS threshold)")
        if p50 is not None and float(p50) >= 450.0:
            ls_level = _worst_level(ls_level, "WARNING")
            ls_reasons.append(f"{lat_scope} P50 latency {p50:.0f}ms >= 450ms (PASS threshold)")
        if jitter is not None and float(jitter) >= 400.0:
            ls_level = _worst_level(ls_level, "WARNING")
            ls_reasons.append(f"{lat_scope} jitter {jitter:.0f}ms >= 400ms (PASS threshold)")

        if spd_mbps is not None:
            spd_mbs = float(spd_mbps) / 8.0
            if spd_mbs < 1.0:
                ls_level = _worst_level(ls_level, "FAIL")
                ls_reasons.append(
                    f"{spd_scope} speed {spd_mbs:.2f} MB/s ({spd_mbps:.1f} Mbps) < 1.0 MB/s (FAIL threshold)"
                )
            elif spd_mbs < 3.0:
                ls_level = _worst_level(ls_level, "WARNING")
                ls_reasons.append(
                    f"{spd_scope} speed {spd_mbs:.2f} MB/s ({spd_mbps:.1f} Mbps) < 3.0 MB/s (PASS threshold)"
                )
        elif spd_total > 0 and spd_ok == 0:
            ls_level = _worst_level(ls_level, "FAIL")
            ls_reasons.append(f"All {spd_total} speed test(s) failed (0 MB/s)")

    dimensions["latency_speed"] = {"level": ls_level, "reasons": ls_reasons}

    # Combine dimension results
    raw_worst = _worst_level(*(d["level"] for d in dimensions.values()))
    raw_verdict = "PASS" if raw_worst == "N/A" else raw_worst
    has_hard_fail = raw_verdict == "FAIL"

    for dim_name, dim_val in dimensions.items():
        for r in dim_val["reasons"]:
            all_reasons.append(f"[{dim_val['level']} {dim_name}] {r}")

    # Coverage check (PRELIMINARY gate)
    active_h = float(stats.get("active_hours", 0.0) or 0.0)
    peak_w = int(stats.get("peak_windows", 0) or 0)
    is_preliminary = (active_h < min_active_h) or (peak_w < min_peak_w)
    coverage_note: str | None = None

    if is_preliminary:
        coverage_note = (
            f"need {min_active_h:g}h + {min_peak_w} peaks "
            f"(have {active_h:.1f}h, {peak_w} peaks)"
        )
        all_reasons.append(f"[PRELIMINARY coverage] {coverage_note}")
        verdict = "PRELIMINARY"
    else:
        verdict = raw_verdict

    return {
        "verdict": verdict,
        "raw_verdict": raw_verdict,
        "is_preliminary": is_preliminary,
        "has_hard_fail": has_hard_fail,
        "dimensions": dimensions,
        "reasons": all_reasons,
        "coverage_note": coverage_note,
    }


# ---------------------------------------------------------------------------
# Config & State Directory
# ---------------------------------------------------------------------------


def get_state_dir(cli_state_dir: str | None = None) -> Path:
    if cli_state_dir:
        return Path(cli_state_dir).expanduser().resolve()
    env_dir = os.environ.get(STATE_DIR_ENV)
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return DEFAULT_STATE_DIR.expanduser().resolve()


def state_paths(state_dir: Path) -> dict[str, Path]:
    return {
        "dir": state_dir,
        "db": state_dir / "monitor.db",
        "config": state_dir / "config.json",
        "pid": state_dir / "monitor.pid",
        "stop": state_dir / "monitor.stop",
        "log": state_dir / "monitor.log",
    }


def load_config(state_dir: Path) -> tuple[dict[str, Any], list[str]]:
    """Load config.json merged with DEFAULT_CONFIG; returns (cfg, unknown_keys)."""
    cfg = dict(DEFAULT_CONFIG)
    cfg_path = state_paths(state_dir)["config"]
    unknown_keys: list[str] = []
    if cfg_path.exists():
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Config file '{cfg_path}' must contain a JSON object.")
        for k, v in raw.items():
            if k not in DEFAULT_CONFIG:
                unknown_keys.append(str(k))
            else:
                cfg[k] = v
    unknown_keys.sort()
    return cfg, unknown_keys


def parse_speed_hours_arg(val: str | None) -> list[int] | None:
    """Parse '--speed-hours 10,15,21' or '' into list[int]."""
    if val is None:
        return None
    s = val.strip()
    if not s or s.lower() in ("none", "off", "disabled"):
        return []
    hours: list[int] = []
    for part in s.split(","):
        p = part.strip()
        if not p:
            continue
        try:
            h = int(p)
        except ValueError as exc:
            raise ValueError(f"Invalid speed hour '{p}' in '{val}'.") from exc
        if not (0 <= h <= 23):
            raise ValueError(f"Speed hour must be 0..23, got {h}.")
        if h not in hours:
            hours.append(h)
    hours.sort()
    return hours


def append_log(log_path: Path, message: str) -> None:
    """Append timestamped, credential-redacted line to size-capped daemon log."""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.exists() and log_path.stat().st_size > LOG_MAX_BYTES:
            data = log_path.read_bytes()
            keep = data[-(LOG_MAX_BYTES // 2) :]
            nl = keep.find(b"\n")
            if nl != -1:
                keep = keep[nl + 1 :]
            log_path.write_bytes(keep)
        ts = datetime.fromtimestamp(_now_epoch(), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        safe = _redact_text_creds(message).replace("\r", " ").replace("\n", " ")
        with log_path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"[{ts}] {safe}\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# SQLite WAL Schema & Connection Helpers
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    group_name TEXT,
    default_proxy_redacted TEXT,
    baseline_country TEXT,
    baseline_asn TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('daemon', 'check')),
    proxy_redacted TEXT NOT NULL,
    started_at REAL NOT NULL,
    last_heartbeat_at REAL NOT NULL,
    ended_at REAL,
    stop_reason TEXT NOT NULL CHECK(stop_reason IN ('active', 'stopped', 'switched', 'crashed')),
    tick_interval_sec INTEGER NOT NULL DEFAULT 300,
    pid INTEGER,
    pid_create_time TEXT,
    split_from_run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
    excluded INTEGER NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_single_active
    ON runs(stop_reason) WHERE stop_reason = 'active';
CREATE INDEX IF NOT EXISTS idx_runs_source_started
    ON runs(source_id, started_at);

CREATE TABLE IF NOT EXISTS ticks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq_in_run INTEGER NOT NULL,
    ts REAL NOT NULL,
    is_peak INTEGER NOT NULL,
    sleep_gap_sec REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_ticks_run_ts ON ticks(run_id, ts);

CREATE TABLE IF NOT EXISTS probes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick_id INTEGER REFERENCES ticks(id) ON DELETE CASCADE,
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    target TEXT NOT NULL,
    http_code INTEGER,
    content_type TEXT,
    appconnect_ms REAL,
    ttfb_ms REAL,
    total_ms REAL,
    bytes INTEGER NOT NULL DEFAULT 0,
    curl_rc INTEGER,
    verdict TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_probes_run_ts ON probes(run_id, ts);
CREATE INDEX IF NOT EXISTS idx_probes_tick_id ON probes(tick_id);

CREATE TABLE IF NOT EXISTS ip_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    is_peak INTEGER NOT NULL,
    ip1 TEXT,
    ip2 TEXT,
    flapped INTEGER NOT NULL DEFAULT 0,
    cf_ip TEXT,
    cf_loc TEXT,
    cf_colo TEXT,
    ai_ip TEXT,
    ai_loc TEXT,
    rule_split INTEGER NOT NULL DEFAULT 0,
    country TEXT,
    asn_org TEXT,
    anomaly TEXT
);
CREATE INDEX IF NOT EXISTS idx_ip_checks_run_ts ON ip_checks(run_id, ts);

CREATE TABLE IF NOT EXISTS stream_tests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    is_peak INTEGER NOT NULL,
    kind TEXT NOT NULL,
    duration_s REAL,
    bytes INTEGER NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_stream_tests_run_ts ON stream_tests(run_id, ts);

CREATE TABLE IF NOT EXISTS speed_tests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    is_peak INTEGER NOT NULL,
    trigger TEXT NOT NULL,
    bytes INTEGER NOT NULL DEFAULT 0,
    duration_s REAL,
    mbps REAL,
    ok INTEGER NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_speed_tests_run_ts ON speed_tests(run_id, ts);
"""


def connect_db_rw(db_path: Path) -> sqlite3.Connection:
    """Open SQLite DB read-write in WAL mode with explicit transactions."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(SCHEMA_SQL)
    return conn


def connect_db_ro(db_path: Path) -> sqlite3.Connection:
    """Open existing SQLite DB strictly read-only via file:?mode=ro URI."""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA query_only=ON;")
    return conn


@contextlib.contextmanager
def tx_immediate(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run an atomic BEGIN IMMEDIATE write transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    else:
        conn.execute("COMMIT")


def resolve_source_targets(
    conn: sqlite3.Connection,
    query: str,
    *,
    include_archived_exact: bool = False,
) -> tuple[str, list[sqlite3.Row]]:
    """Resolve source name or group prefix WITHOUT LIKE (safe for _ and % in names).

    Exact non-archived source match always wins over group prefix match.
    """
    q = unicodedata.normalize("NFC", query).strip()
    if not q:
        return "none", []

    row = conn.execute(
        "SELECT * FROM sources WHERE name = ? AND archived = 0", (q,)
    ).fetchone()
    if row is not None:
        return "exact", [row]

    group_rows = conn.execute(
        "SELECT * FROM sources "
        "WHERE archived = 0 AND (name = ? OR substr(name, 1, length(?) + 1) = ? || '/') "
        "ORDER BY name",
        (q, q, q),
    ).fetchall()
    if group_rows:
        return "group", group_rows

    if include_archived_exact:
        arch = conn.execute("SELECT * FROM sources WHERE name = ?", (q,)).fetchone()
        if arch is not None:
            return "exact", [arch]

    return "none", []


def get_or_create_source_in_tx(
    conn: sqlite3.Connection,
    raw_name: str,
    proxy_redacted: str,
    now_ts: float,
    *,
    fresh: bool = False,
) -> tuple[sqlite3.Row, bool]:
    """Get or create a source inside an open BEGIN IMMEDIATE transaction.

    Returns (source_row, existed_before). When fresh=True, archives any existing
    source of that name without deleting its historical runs.
    """
    name, group_name = parse_source_name(raw_name)
    existing = conn.execute(
        "SELECT * FROM sources WHERE name = ? AND archived = 0", (name,)
    ).fetchone()

    if existing is not None and fresh:
        suffix = int(now_ts)
        archived_name = f"{name}__archived_{suffix}"
        n = 1
        while conn.execute(
            "SELECT 1 FROM sources WHERE name = ?", (archived_name,)
        ).fetchone():
            n += 1
            archived_name = f"{name}__archived_{suffix}_{n}"
        conn.execute(
            "UPDATE sources SET name = ?, archived = 1, updated_at = ? WHERE id = ?",
            (archived_name, now_ts, existing["id"]),
        )
        existing = None

    if existing is not None:
        conn.execute(
            "UPDATE sources SET default_proxy_redacted = ?, updated_at = ? WHERE id = ?",
            (proxy_redacted or existing["default_proxy_redacted"], now_ts, existing["id"]),
        )
        row = conn.execute("SELECT * FROM sources WHERE id = ?", (existing["id"],)).fetchone()
        return row, True

    cur = conn.execute(
        "INSERT INTO sources(name, group_name, default_proxy_redacted, archived, created_at, updated_at) "
        "VALUES (?, ?, ?, 0, ?, ?)",
        (name, group_name, proxy_redacted, now_ts, now_ts),
    )
    row = conn.execute("SELECT * FROM sources WHERE id = ?", (cur.lastrowid,)).fetchone()
    return row, False


# ---------------------------------------------------------------------------
# Process Liveness, PID Create-Time (Zero-psutil) & Crash Reconciliation
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_TERMINATE = 0x0001
    _STILL_ACTIVE = 259
    _ERROR_ACCESS_DENIED = 5

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL


def get_process_info(pid: int) -> tuple[bool, str | None]:
    """Return (is_alive, create_time_token) for a PID without psutil."""
    if not pid or int(pid) <= 0:
        return False, None
    pid_int = int(pid)

    if sys.platform == "win32":
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
        if not handle:
            err = ctypes.get_last_error()
            if err == _ERROR_ACCESS_DENIED:
                return True, None
            return False, None
        try:
            exit_code = wintypes.DWORD(0)
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False, None
            if exit_code.value != _STILL_ACTIVE:
                return False, None
            ct = _FILETIME()
            et = _FILETIME()
            kt = _FILETIME()
            ut = _FILETIME()
            if _kernel32.GetProcessTimes(
                handle,
                ctypes.byref(ct),
                ctypes.byref(et),
                ctypes.byref(kt),
                ctypes.byref(ut),
            ):
                val = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
                return True, str(val)
            return True, None
        finally:
            _kernel32.CloseHandle(handle)

    # POSIX fallback
    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False, None
    except PermissionError:
        return True, None
    except OSError:
        return False, None

    proc_stat = Path(f"/proc/{pid_int}/stat")
    if proc_stat.exists():
        try:
            text = proc_stat.read_text(encoding="utf-8", errors="replace")
            rparen = text.rfind(")")
            if rparen != -1:
                fields = text[rparen + 2 :].split()
                if fields and fields[0] == "Z":
                    return False, None  # Exited but not yet reaped by the parent.
                if len(fields) >= 20:
                    return True, fields[19]
        except Exception:
            pass
    return True, None


def is_pid_alive(pid: int | None, expected_create_time: str | None = None) -> bool:
    """Check whether PID is alive AND matches expected creation time (guards PID reuse)."""
    if not pid:
        return False
    alive, actual_ct = get_process_info(int(pid))
    if not alive:
        return False
    if expected_create_time and actual_ct and str(actual_ct) != str(expected_create_time):
        return False
    return True


def terminate_pid(pid: int) -> bool:
    """Force-terminate a PID (OS fallback when graceful stop sentinel times out)."""
    if not pid or int(pid) <= 0:
        return False
    pid_int = int(pid)
    if sys.platform == "win32":
        handle = _kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid_int)
        if not handle:
            return False
        try:
            return bool(_kernel32.TerminateProcess(handle, 1))
        finally:
            _kernel32.CloseHandle(handle)
    try:
        os.kill(pid_int, signal.SIGTERM)
        return True
    except OSError:
        return False


def read_pid_file(pid_path: Path) -> dict[str, Any] | None:
    if not pid_path.exists():
        return None
    try:
        data = json.loads(pid_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def write_pid_file(pid_path: Path, data: dict[str, Any]) -> None:
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = pid_path.with_suffix(".pid.tmp")
    tmp.write_text(json_dumps_utf8(data), encoding="utf-8")
    os.replace(tmp, pid_path)


def remove_file_quiet(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def reconcile_active_runs(
    state_dir: Path,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Mark any active run whose PID/create_time is dead as crashed (ended_at=last_heartbeat_at)."""
    paths = state_paths(state_dir)
    if not paths["db"].exists() and conn is None:
        return []

    own_conn = conn is None
    db_conn = connect_db_rw(paths["db"]) if own_conn else conn
    assert db_conn is not None
    reconciled: list[dict[str, Any]] = []
    try:
        active_rows = db_conn.execute(
            "SELECT r.*, s.name AS source_name "
            "FROM runs r JOIN sources s ON s.id = r.source_id "
            "WHERE r.stop_reason = 'active'"
        ).fetchall()
        for row in active_rows:
            if not is_pid_alive(row["pid"], row["pid_create_time"]):
                with tx_immediate(db_conn):
                    db_conn.execute(
                        "UPDATE runs SET stop_reason = 'crashed', ended_at = last_heartbeat_at "
                        "WHERE id = ? AND stop_reason = 'active'",
                        (row["id"],),
                    )
                reconciled.append(
                    {
                        "run_id": row["id"],
                        "source": row["source_name"],
                        "pid": row["pid"],
                        "ended_at": row["last_heartbeat_at"],
                    }
                )
                pid_info = read_pid_file(paths["pid"])
                if pid_info and pid_info.get("pid") == row["pid"]:
                    remove_file_quiet(paths["pid"])
                    remove_file_quiet(paths["stop"])
    finally:
        if own_conn:
            db_conn.close()
    return reconciled


# ---------------------------------------------------------------------------
# Network Layer (Two Mockable Entry Points: run_curl & idle_tunnel_test)
# ---------------------------------------------------------------------------


def resolve_curl_bin() -> str | None:
    """Resolve curl.exe on Windows (never PowerShell alias) or curl on POSIX."""
    if sys.platform == "win32":
        return shutil.which("curl.exe") or shutil.which("curl")
    return shutil.which("curl")


def _curl_escape(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _popen_kwargs() -> dict[str, Any]:
    """Subprocess Popen kwargs suppressing Windows console window flashes."""
    if sys.platform == "win32":
        return {"creationflags": 0x08000000}  # CREATE_NO_WINDOW
    return {}


def _run_subprocess(
    cmd: list[str],
    stdin_bytes: bytes | None,
    timeout: float,
) -> tuple[int, bytes, bool]:
    """Run a child command interruptibly via Popen + poll loop.

    Returns (returncode, stdout_bytes, cancelled). Kills child promptly when
    _ACTIVE_STOP_CHECK() fires or timeout expires.
    """
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_popen_kwargs(),
    )

    out_chunks: list[bytes] = []

    def _drain(stream: Any, bucket: list[bytes] | None) -> None:
        try:
            data = stream.read()
            if bucket is not None and data:
                bucket.append(data)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, None), daemon=True)
    t_out.start()
    t_err.start()

    if stdin_bytes is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_bytes)
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    deadline = time.monotonic() + max(0.1, float(timeout))
    cancelled = False
    timed_out = False
    try:
        while True:
            if proc.poll() is not None:
                break
            if _ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK():
                cancelled = True
                try:
                    proc.kill()
                except OSError:
                    pass
                break
            if time.monotonic() >= deadline:
                timed_out = True
                try:
                    proc.kill()
                except OSError:
                    pass
                break
            time.sleep(0.1)
    finally:
        try:
            proc.wait(timeout=2.0)
        except Exception:
            pass
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

    if cancelled:
        return (1, b"", True)
    if timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout)
    return (int(proc.returncode if proc.returncode is not None else 1), b"".join(out_chunks), False)


def run_curl(
    url: str,
    proxy: str | None,
    *,
    method: str = "GET",
    max_time: int | float = CURL_PROBE_MAX_TIME,
    connect_timeout: int | float = CURL_CONNECT_TIMEOUT,
    limit_rate: str | None = None,
    capture_body: bool = False,
) -> dict[str, Any]:
    """Execute a single HTTP request via curl with proxy passed on stdin (-K -).

    Never passes proxy URL or credentials on argv. Rewrites socks5:// -> socks5h://
    so DNS resolves remotely through the proxy.
    Returns dict(http_code, content_type, appconnect_ms, ttfb_ms, total_ms, bytes, curl_rc, body, cancelled).
    """
    curl_bin = resolve_curl_bin()
    if not curl_bin:
        return {
            "http_code": 0,
            "content_type": "",
            "appconnect_ms": 0.0,
            "ttfb_ms": 0.0,
            "total_ms": 0.0,
            "bytes": 0,
            "curl_rc": 127,
            "body": "",
            "cancelled": False,
        }

    cmd: list[str] = [
        curl_bin,
        "-sS",
        "--connect-timeout",
        str(connect_timeout),
        "--max-time",
        str(max_time),
    ]

    stdin_lines: list[str] = []
    if proxy:
        curl_proxy = str(proxy).strip()
        if curl_proxy.lower().startswith("socks5://"):
            curl_proxy = "socks5h://" + curl_proxy[len("socks5://") :]
        cmd.extend(["-K", "-"])
        stdin_lines.append(f"proxy = {_curl_escape(curl_proxy)}")

    upper_method = (method or "GET").upper()
    if upper_method == "HEAD":
        cmd.append("-I")
    elif upper_method != "GET":
        cmd.extend(["-X", upper_method])

    if limit_rate:
        cmd.extend(["--limit-rate", str(limit_rate)])

    if capture_body:
        cmd.extend(["-w", CURL_METRICS_SENTINEL + CURL_WRITE_OUT])
    else:
        cmd.extend(["-o", os.devnull, "-w", CURL_WRITE_OUT])

    cmd.append(url)
    stdin_bytes = ("\n".join(stdin_lines) + "\n").encode("utf-8") if stdin_lines else None
    t0 = time.monotonic()

    try:
        proc_rc, stdout_bytes, cancelled = _run_subprocess(
            cmd, stdin_bytes, float(max_time) + 10.0
        )
    except subprocess.TimeoutExpired:
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return {
            "http_code": 0,
            "content_type": "",
            "appconnect_ms": 0.0,
            "ttfb_ms": 0.0,
            "total_ms": elapsed_ms,
            "bytes": 0,
            "curl_rc": 28,
            "body": "",
            "cancelled": False,
        }
    except OSError:
        return {
            "http_code": 0,
            "content_type": "",
            "appconnect_ms": 0.0,
            "ttfb_ms": 0.0,
            "total_ms": 0.0,
            "bytes": 0,
            "curl_rc": 127,
            "body": "",
            "cancelled": False,
        }

    if cancelled:
        return {
            "http_code": 0,
            "content_type": "",
            "appconnect_ms": 0.0,
            "ttfb_ms": 0.0,
            "total_ms": round((time.monotonic() - t0) * 1000.0, 2),
            "bytes": 0,
            "curl_rc": proc_rc,
            "body": "",
            "cancelled": True,
        }

    raw_out = stdout_bytes.decode("utf-8", errors="replace")
    body = ""
    metrics_str = raw_out.strip()
    if capture_body:
        if CURL_METRICS_SENTINEL in raw_out:
            body, metrics_part = raw_out.rsplit(CURL_METRICS_SENTINEL, 1)
            metrics_str = metrics_part.strip()
        else:
            body = raw_out
            metrics_str = ""

    parts = metrics_str.split("|") if metrics_str else []
    http_code = 0
    content_type = ""
    appconnect_ms = 0.0
    ttfb_ms = 0.0
    total_ms = round((time.monotonic() - t0) * 1000.0, 2)
    size_bytes = 0
    curl_rc = int(proc_rc)

    if len(parts) >= 7:
        try:
            http_code = int(parts[0] or 0)
        except ValueError:
            http_code = 0
        content_type = parts[1].strip()
        try:
            appconnect_ms = round(float(parts[2] or 0.0) * 1000.0, 2)
        except ValueError:
            appconnect_ms = 0.0
        try:
            ttfb_ms = round(float(parts[3] or 0.0) * 1000.0, 2)
        except ValueError:
            ttfb_ms = 0.0
        try:
            total_ms = round(float(parts[4] or 0.0) * 1000.0, 2)
        except ValueError:
            pass
        try:
            size_bytes = int(float(parts[5] or 0))
        except ValueError:
            size_bytes = 0
        try:
            parsed_rc = int(parts[6])
            if proc_rc == 0:
                curl_rc = parsed_rc
        except ValueError:
            pass

    return {
        "http_code": http_code,
        "content_type": content_type,
        "appconnect_ms": appconnect_ms,
        "ttfb_ms": ttfb_ms,
        "total_ms": total_ms,
        "bytes": size_bytes,
        "curl_rc": curl_rc,
        "body": body,
        "cancelled": False,
    }


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Unexpected EOF while reading from proxy/target socket")
        buf.extend(chunk)
    return bytes(buf)


def _read_http_response(sock: socket.socket) -> tuple[int, dict[str, str]]:
    """Read an HTTP/1.x status line, headers, and optional Content-Length body."""
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("Connection closed before HTTP response headers completed")
        buf.extend(chunk)
        if len(buf) > 65536:
            raise ConnectionError("HTTP response header exceeded 64 KiB")

    header_end = buf.index(b"\r\n\r\n") + 4
    header_bytes = bytes(buf[: header_end - 4])
    remainder = len(buf) - header_end
    lines = header_bytes.decode("iso-8859-1", errors="replace").split("\r\n")
    if not lines or " " not in lines[0]:
        raise ConnectionError(f"Malformed HTTP status line: {lines[0] if lines else ''!r}")
    status_parts = lines[0].split(" ", 2)
    status_code = int(status_parts[1])

    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    cl_val = headers.get("content-length")
    if cl_val is not None:
        try:
            need = int(cl_val) - remainder
            if need > 0:
                _recv_exact(sock, need)
        except ValueError:
            pass
    return status_code, headers


def _open_socks5_tunnel(
    sock: socket.socket,
    target_host: str,
    target_port: int,
    username: str | None,
    password: str | None,
) -> None:
    """Perform RFC 1928 (+ optional RFC 1929 user/pass) SOCKS5 CONNECT handshake."""
    if username is not None:
        sock.sendall(b"\x05\x02\x00\x02")
    else:
        sock.sendall(b"\x05\x01\x00")
    ver, method = _recv_exact(sock, 2)
    if ver != 5:
        raise ConnectionError(f"Unexpected SOCKS version {ver}")
    if method == 0xFF:
        raise ConnectionError("SOCKS5 proxy rejected authentication methods")
    if method == 0x02:
        u_bytes = (username or "").encode("utf-8")
        p_bytes = (password or "").encode("utf-8")
        sock.sendall(bytes([1, len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes)
        auth_ver, auth_status = _recv_exact(sock, 2)
        if auth_ver != 1 or auth_status != 0:
            raise ConnectionError("SOCKS5 username/password authentication failed")
    elif method != 0x00:
        raise ConnectionError(f"Unsupported SOCKS5 auth method {method}")

    try:
        ip_obj = ipaddress.ip_address(target_host)
        if ip_obj.version == 4:
            addr_block = b"\x01" + ip_obj.packed
        else:
            addr_block = b"\x04" + ip_obj.packed
    except ValueError:
        host_b = target_host.encode("ascii")
        addr_block = b"\x03" + bytes([len(host_b)]) + host_b

    req = b"\x05\x01\x00" + addr_block + struct.pack("!H", int(target_port))
    sock.sendall(req)

    rep_head = _recv_exact(sock, 4)
    if rep_head[0] != 5 or rep_head[1] != 0:
        raise ConnectionError(f"SOCKS5 CONNECT failed with reply code {rep_head[1]}")
    atyp = rep_head[3]
    if atyp == 1:
        _recv_exact(sock, 4 + 2)
    elif atyp == 3:
        dlen = _recv_exact(sock, 1)[0]
        _recv_exact(sock, dlen + 2)
    elif atyp == 4:
        _recv_exact(sock, 16 + 2)
    else:
        raise ConnectionError(f"Unknown SOCKS5 ATYP {atyp}")


def _open_http_connect_tunnel(
    sock: socket.socket,
    target_host: str,
    target_port: int,
    username: str | None,
    password: str | None,
) -> None:
    """Perform HTTP CONNECT tunnel handshake via an HTTP/HTTPS proxy."""
    lines = [
        f"CONNECT {target_host}:{target_port} HTTP/1.1",
        f"Host: {target_host}:{target_port}",
        "Proxy-Connection: keep-alive",
    ]
    if username is not None:
        token = base64.b64encode(
            f"{username}:{password or ''}".encode("utf-8")
        ).decode("ascii")
        lines.append(f"Proxy-Authorization: Basic {token}")
    payload = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
    sock.sendall(payload)
    status, _ = _read_http_response(sock)
    if status < 200 or status >= 300:
        raise ConnectionError(f"HTTP CONNECT rejected with status {status}")


def _interruptible_sleep(seconds: float) -> bool:
    """Sleep for `seconds` in small steps; returns True if interrupted by stop check."""
    if seconds <= 0:
        return bool(_ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK())
    deadline = time.monotonic() + float(seconds)
    while True:
        if _ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK():
            return True
        rem = deadline - time.monotonic()
        if rem <= 0:
            return False
        time.sleep(min(0.5, rem))


def idle_tunnel_test(
    proxy: str | None,
    host: str = IDLE_HOST,
    port: int = IDLE_PORT,
    idle_s: float = IDLE_SLEEP_SEC,
) -> dict[str, Any]:
    """Pure stdlib socket+ssl silent-idle tunnel test (HTTP CONNECT or SOCKS5).

    1. Open tunnel through proxy to host:port and complete TLS handshake.
    2. Send GET /generate_204 with Connection: keep-alive -> expect 204.
    3. Sleep `idle_s` seconds silently on the open TLS socket.
    4. Send a 2nd GET /generate_204 on the SAME TLS socket -> expect 204.
    """
    t0 = time.monotonic()
    raw_sock: socket.socket | None = None
    tls_sock: ssl.SSLSocket | None = None
    try:
        if proxy:
            parsed = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
            scheme = (parsed.scheme or "http").lower()
            if scheme not in ("http", "socks5", "socks5h"):
                return {
                    "ok": False,
                    "skipped": True,
                    "duration_s": 0.0,
                    "error": f"Unsupported proxy scheme for idle tunnel: '{scheme}' (skipped)",
                }
            p_host = parsed.hostname
            p_port = parsed.port or (1080 if scheme.startswith("socks") else 8080)
            p_user = unquote(parsed.username) if parsed.username is not None else None
            p_pass = unquote(parsed.password) if parsed.password is not None else None
            if not p_host:
                raise ValueError("Invalid proxy host")
            raw_sock = socket.create_connection((p_host, p_port), timeout=12.0)
            if scheme in ("socks5", "socks5h"):
                _open_socks5_tunnel(raw_sock, host, port, p_user, p_pass)
            else:
                _open_http_connect_tunnel(raw_sock, host, port, p_user, p_pass)
        else:
            raw_sock = socket.create_connection((host, port), timeout=12.0)

        ctx = ssl.create_default_context()
        tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        tls_sock.settimeout(15.0)

        req1 = (
            f"GET /generate_204 HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Connection: keep-alive\r\n"
            f"User-Agent: proxy-monitor/1.0\r\n\r\n"
        ).encode("ascii")
        tls_sock.sendall(req1)
        code1, headers1 = _read_http_response(tls_sock)
        if code1 != 204:
            return {
                "ok": False,
                "duration_s": round(time.monotonic() - t0, 3),
                "error": f"1st request returned HTTP {code1} (expected 204)",
            }
        if headers1.get("connection", "").lower() == "close":
            return {
                "ok": False,
                "duration_s": round(time.monotonic() - t0, 3),
                "error": "Upstream returned Connection: close on 1st request",
            }

        if _interruptible_sleep(float(idle_s)):
            return {
                "ok": False,
                "duration_s": round(time.monotonic() - t0, 3),
                "error": "cancelled",
                "cancelled": True,
            }

        req2 = (
            f"GET /generate_204 HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Connection: close\r\n"
            f"User-Agent: proxy-monitor/1.0\r\n\r\n"
        ).encode("ascii")
        tls_sock.sendall(req2)
        code2, _ = _read_http_response(tls_sock)
        elapsed = round(time.monotonic() - t0, 3)
        if code2 != 204:
            return {
                "ok": False,
                "duration_s": elapsed,
                "error": f"2nd request after {idle_s:g}s idle returned HTTP {code2}",
            }
        return {"ok": True, "duration_s": elapsed, "error": None}
    except Exception as exc:
        return {
            "ok": False,
            "duration_s": round(time.monotonic() - t0, 3),
            "error": _redact_text_creds(f"{type(exc).__name__}: {exc}"),
        }
    finally:
        for s in (tls_sock, raw_sock):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass


def check_proxy_tcp(proxy_url: str | None, timeout: float = 3.0) -> tuple[bool, str]:
    """Check TCP port reachability of the configured proxy (used by doctor)."""
    if not proxy_url:
        return False, "No proxy_url configured"
    parsed = urlsplit(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    host = parsed.hostname
    port = parsed.port
    if not host or not port:
        return False, f"Cannot parse host:port from {redact_proxy(proxy_url)}"
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, f"TCP reachable at {host}:{port}"
    except OSError as exc:
        return False, f"Cannot reach {host}:{port}: {exc}"


# ---------------------------------------------------------------------------
# Probe, IP/Drift, Stream, and Speed Test Runners
# ---------------------------------------------------------------------------


def parse_cf_trace(body: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (body or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def run_tick_probes(proxy: str | None) -> tuple[list[dict[str, Any]], bool]:
    """Run all 7 tick probes via run_curl; returns (results, cancelled)."""
    results: list[dict[str, Any]] = []
    for target, url, method in PROBE_SPECS:
        if _ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK():
            return results, True
        res = run_curl(url, proxy, method=method, max_time=CURL_PROBE_MAX_TIME)
        if res.get("cancelled") or (_ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK()):
            return results, True
        verdict = classify_probe(
            target,
            res.get("http_code"),
            res.get("content_type"),
            res.get("curl_rc"),
        )
        results.append(
            {
                "ts": _now_epoch(),
                "target": target,
                "http_code": int(res.get("http_code") or 0),
                "content_type": str(res.get("content_type") or ""),
                "appconnect_ms": float(res.get("appconnect_ms") or 0.0),
                "ttfb_ms": float(res.get("ttfb_ms") or 0.0),
                "total_ms": float(res.get("total_ms") or 0.0),
                "bytes": int(res.get("bytes") or 0),
                "curl_rc": int(res.get("curl_rc") or 0),
                "verdict": verdict,
            }
        )
    return results, False


def _fetch_ip_snapshot(
    proxy: str | None,
    *,
    last_ip: str | None = None,
    last_country: str | None = None,
    last_asn: str | None = None,
    force_ipinfo: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Collect a single IP/geo/rule-split snapshot; returns (snapshot, cancelled)."""
    r1 = run_curl(IPIFY_URL, proxy, method="GET", max_time=CURL_PROBE_MAX_TIME, capture_body=True)
    if r1.get("cancelled") or (_ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK()):
        return {}, True
    ip1 = (r1.get("body") or "").strip() if (r1.get("curl_rc") == 0 and r1.get("http_code") == 200) else None
    if ip1 == "":
        ip1 = None

    if _interruptible_sleep(FLAP_DELAY_SEC):
        return {}, True

    r2 = run_curl(IPIFY_URL, proxy, method="GET", max_time=CURL_PROBE_MAX_TIME, capture_body=True)
    if r2.get("cancelled") or (_ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK()):
        return {}, True
    ip2 = (r2.get("body") or "").strip() if (r2.get("curl_rc") == 0 and r2.get("http_code") == 200) else None
    if ip2 == "":
        ip2 = None

    flapped = 1 if (ip1 and ip2 and ip1 != ip2) else 0

    cf_res = run_curl(CF_TRACE_URL, proxy, method="GET", max_time=CURL_PROBE_MAX_TIME, capture_body=True)
    if cf_res.get("cancelled") or (_ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK()):
        return {}, True
    cf_kv = parse_cf_trace(cf_res.get("body") or "") if cf_res.get("curl_rc") == 0 else {}
    cf_ip = cf_kv.get("ip") or None
    cf_loc = cf_kv.get("loc").upper() if cf_kv.get("loc") else None
    cf_colo = cf_kv.get("colo") or None

    ai_ip: str | None = None
    ai_loc: str | None = None
    for ai_url in AI_TRACE_URLS:
        if _ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK():
            return {}, True
        ai_res = run_curl(ai_url, proxy, method="GET", max_time=CURL_PROBE_MAX_TIME, capture_body=True)
        if ai_res.get("cancelled") or (_ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK()):
            return {}, True
        if ai_res.get("curl_rc") == 0 and ai_res.get("http_code") == 200:
            ai_kv = parse_cf_trace(ai_res.get("body") or "")
            if ai_kv.get("ip") or ai_kv.get("loc"):
                ai_ip = ai_kv.get("ip") or None
                ai_loc = ai_kv.get("loc").upper() if ai_kv.get("loc") else None
                break

    rule_split = 0
    if (ai_loc and cf_loc and ai_loc != cf_loc) or (ai_ip and cf_ip and ai_ip != cf_ip):
        rule_split = 1

    observed_ip = ip1 or cf_ip or ip2
    country = last_country
    asn_org = last_asn

    need_ipinfo = force_ipinfo or (last_ip is None) or (observed_ip and observed_ip != last_ip) or (not country)
    if need_ipinfo:
        if _ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK():
            return {}, True
        info_res = run_curl(IPINFO_URL, proxy, method="GET", max_time=CURL_PROBE_MAX_TIME, capture_body=True)
        if info_res.get("cancelled") or (_ACTIVE_STOP_CHECK and _ACTIVE_STOP_CHECK()):
            return {}, True
        if info_res.get("curl_rc") == 0 and info_res.get("http_code") == 200:
            try:
                parsed = json.loads(info_res.get("body") or "{}")
                if isinstance(parsed, dict):
                    if parsed.get("country"):
                        country = str(parsed["country"]).strip().upper()
                    if parsed.get("org"):
                        asn_org = str(parsed["org"]).strip()
            except Exception:
                pass

    if not country and cf_loc:
        country = cf_loc

    return {
        "ts": _now_epoch(),
        "ip1": ip1,
        "ip2": ip2,
        "flapped": flapped,
        "cf_ip": cf_ip,
        "cf_loc": cf_loc,
        "cf_colo": cf_colo,
        "ai_ip": ai_ip,
        "ai_loc": ai_loc,
        "rule_split": rule_split,
        "country": country,
        "asn_org": asn_org,
        "anomaly": None,
    }, False


def _detect_shift(
    country: str | None,
    asn_org: str | None,
    baseline_country: str | None,
    baseline_asn: str | None,
) -> str | None:
    if baseline_country and country and country.upper() != baseline_country.upper():
        return "country_shift"
    b_asn = asn_token(baseline_asn)
    c_asn = asn_token(asn_org)
    if b_asn and c_asn and c_asn != b_asn:
        return "asn_shift"
    return None


def run_ip_check(
    proxy: str | None,
    *,
    last_ip: str | None = None,
    last_country: str | None = None,
    last_asn: str | None = None,
    baseline_country: str | None = None,
    baseline_asn: str | None = None,
    confirm_drift: bool = True,
    already_drifted: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Run IP/geo/flap/rule-split check + 30s confirmation on first country/ASN shift."""
    snap, cancelled = _fetch_ip_snapshot(
        proxy,
        last_ip=last_ip,
        last_country=last_country,
        last_asn=last_asn,
    )
    if cancelled:
        return {}, True

    shift = _detect_shift(snap["country"], snap["asn_org"], baseline_country, baseline_asn)
    if shift and confirm_drift and not already_drifted:
        if _interruptible_sleep(DRIFT_FOLLOWUP_DELAY_SEC):
            return {}, True
        followup, cancelled = _fetch_ip_snapshot(
            proxy,
            last_ip=None,
            last_country=None,
            last_asn=None,
            force_ipinfo=True,
        )
        if cancelled:
            return {}, True
        confirmed = _detect_shift(
            followup["country"], followup["asn_org"], baseline_country, baseline_asn
        )
        if confirmed:
            followup["anomaly"] = confirmed
            followup["flapped"] = max(snap["flapped"], followup["flapped"])
            return followup, False
        # Transient glitch reverted -> keep confirmed non-drifted snapshot cleanly
        followup["anomaly"] = None
        return followup, False

    if shift and (not confirm_drift or already_drifted):
        snap["anomaly"] = shift
    return snap, False


def run_slow_stream_test(proxy: str | None) -> dict[str, Any]:
    res = run_curl(
        SLOW_STREAM_URL,
        proxy,
        method="GET",
        max_time=SLOW_STREAM_MAX_TIME,
        limit_rate=SLOW_STREAM_RATE,
    )
    rc = int(res.get("curl_rc") or 0)
    http_code = int(res.get("http_code") or 0)
    got_bytes = int(res.get("bytes") or 0)
    dur_s = round(float(res.get("total_ms") or 0.0) / 1000.0, 3)
    ok = 1 if (rc == 0 and got_bytes == SLOW_STREAM_BYTES) else 0
    err = None if ok else f"curl_rc={rc} http={http_code} bytes={got_bytes}/{SLOW_STREAM_BYTES}"
    return {
        "ts": _now_epoch(),
        "kind": "slow_110s",
        "duration_s": dur_s,
        "bytes": got_bytes,
        "ok": ok,
        "error": err,
        "cancelled": bool(res.get("cancelled", False)),
    }


def run_idle_stream_test(proxy: str | None) -> dict[str, Any]:
    res = idle_tunnel_test(proxy, IDLE_HOST, IDLE_PORT, IDLE_SLEEP_SEC)
    return {
        "ts": _now_epoch(),
        "kind": "idle_65s",
        "duration_s": round(float(res.get("duration_s") or 0.0), 3),
        "bytes": 0,
        "ok": 1 if res.get("ok") else 0,
        "error": res.get("error"),
        "cancelled": bool(res.get("cancelled", False)),
        "skipped": bool(res.get("skipped", False)),
    }


def run_speed_test(proxy: str | None, trigger: str = "manual") -> dict[str, Any]:
    res = run_curl(
        SPEED_TEST_URL,
        proxy,
        method="GET",
        max_time=SPEED_TEST_MAX_TIME,
    )
    rc = int(res.get("curl_rc") or 0)
    http_code = int(res.get("http_code") or 0)
    got_bytes = int(res.get("bytes") or 0)
    dur_s = round(float(res.get("total_ms") or 0.0) / 1000.0, 3)
    ok = 1 if (rc == 0 and http_code == 200 and got_bytes >= SPEED_TEST_BYTES and dur_s > 0) else 0
    mbps = round((got_bytes * 8.0) / (dur_s * 1_000_000.0), 3) if (ok and dur_s > 0) else None
    err = None if ok else f"curl_rc={rc} http={http_code} bytes={got_bytes}/{SPEED_TEST_BYTES}"
    return {
        "ts": _now_epoch(),
        "trigger": trigger,
        "bytes": got_bytes,
        "duration_s": dur_s,
        "mbps": mbps,
        "ok": ok,
        "error": err,
        "cancelled": bool(res.get("cancelled", False)),
    }


# ---------------------------------------------------------------------------
# Speed-Test SQLite Deduplication & Daily Bandwidth Cap
# ---------------------------------------------------------------------------


def daily_bytes_used(
    conn: sqlite3.Connection,
    now_ts: float,
    tz: tzinfo,
    source_id: int | None = None,
) -> int:
    """Sum bytes logged across probes, stream_tests, and speed_tests for today (local tz)."""
    day_start, day_end = local_day_bounds(now_ts, tz)
    total = 0
    for table in ("probes", "stream_tests", "speed_tests"):
        if source_id is None:
            row = conn.execute(
                f"SELECT COALESCE(SUM(bytes), 0) FROM {table} WHERE ts >= ? AND ts < ?",
                (day_start, day_end),
            ).fetchone()
        else:
            row = conn.execute(
                f"SELECT COALESCE(SUM(t.bytes), 0) "
                f"FROM {table} t JOIN runs r ON r.id = t.run_id "
                f"WHERE r.source_id = ? AND t.ts >= ? AND t.ts < ?",
                (source_id, day_start, day_end),
            ).fetchone()
        total += int(row[0] or 0)
    return total


def check_bandwidth_cap(
    conn: sqlite3.Connection,
    source_id: int,
    now_ts: float,
    cfg: dict[str, Any],
    tz: tzinfo,
) -> tuple[bool, str | None]:
    """Return (allowed, skip_reason) checking daily global & per-source bandwidth caps."""
    cap_global_mb = float(cfg.get("daily_cap_mb_global", DEFAULT_CONFIG["daily_cap_mb_global"]))
    cap_source_mb = float(
        cfg.get("daily_cap_mb_per_source", DEFAULT_CONFIG["daily_cap_mb_per_source"])
    )
    global_used = daily_bytes_used(conn, now_ts, tz, source_id=None)
    if cap_global_mb > 0 and (global_used + SPEED_TEST_BYTES) > (cap_global_mb * MIB):
        return (
            False,
            f"global daily cap reached ({global_used / MIB:.1f}/{cap_global_mb:g} MB)",
        )
    source_used = daily_bytes_used(conn, now_ts, tz, source_id=source_id)
    if cap_source_mb > 0 and (source_used + SPEED_TEST_BYTES) > (cap_source_mb * MIB):
        return (
            False,
            f"per-source daily cap reached ({source_used / MIB:.1f}/{cap_source_mb:g} MB)",
        )
    return True, None


def should_run_startup_speed(
    conn: sqlite3.Connection,
    source_id: int,
    now_ts: float,
    cfg: dict[str, Any],
    tz: tzinfo,
) -> tuple[bool, str | None]:
    """Allow startup 10 MiB speed test once per source per 12h / local day, under cap."""
    speed_hours = cfg.get("speed_hours", DEFAULT_CONFIG["speed_hours"])
    if isinstance(speed_hours, list) and len(speed_hours) == 0:
        return False, "speed tests disabled (speed_hours=[])"

    allowed, cap_reason = check_bandwidth_cap(conn, source_id, now_ts, cfg, tz)
    if not allowed:
        return False, cap_reason

    day_start, _ = local_day_bounds(now_ts, tz)
    cutoff = min(now_ts - 12 * 3600.0, day_start)
    row = conn.execute(
        "SELECT 1 FROM speed_tests st JOIN runs r ON r.id = st.run_id "
        "WHERE r.source_id = ? AND st.ok = 1 AND st.ts >= ? LIMIT 1",
        (source_id, cutoff),
    ).fetchone()
    if row is not None:
        return False, "startup speed test already completed within 12h/today"
    return True, None


def should_run_scheduled_speed(
    conn: sqlite3.Connection,
    source_id: int,
    now_ts: float,
    cfg: dict[str, Any],
    tz: tzinfo,
) -> tuple[bool, str | None]:
    """Allow scheduled 10 MiB speed test once per (source, local_date, slot) within ±tol."""
    speed_hours = cfg.get("speed_hours", DEFAULT_CONFIG["speed_hours"]) or []
    if not speed_hours:
        return False, None

    tol_sec = float(cfg.get("speed_slot_tolerance_min", 20)) * 60.0
    local_dt = epoch_to_local(now_ts, tz)

    matched_slot: tuple[int, float] | None = None
    for h in speed_hours:
        hour_int = int(h)
        if not (0 <= hour_int <= 23):
            continue
        slot_dt = local_dt.replace(hour=hour_int, minute=0, second=0, microsecond=0)
        slot_epoch = slot_dt.timestamp()
        if abs(now_ts - slot_epoch) <= tol_sec:
            matched_slot = (hour_int, slot_epoch)
            break

    if matched_slot is None:
        return False, None

    slot_hour, slot_epoch = matched_slot
    row = conn.execute(
        "SELECT 1 FROM speed_tests st JOIN runs r ON r.id = st.run_id "
        "WHERE r.source_id = ? AND st.trigger = 'scheduled' "
        "AND st.ts >= ? AND st.ts <= ? LIMIT 1",
        (source_id, slot_epoch - tol_sec, slot_epoch + tol_sec),
    ).fetchone()
    if row is not None:
        return False, f"scheduled slot {slot_hour:02d}:00 already executed today"

    allowed, cap_reason = check_bandwidth_cap(conn, source_id, now_ts, cfg, tz)
    if not allowed:
        return False, cap_reason

    return True, f"slot {slot_hour:02d}:00"


# ---------------------------------------------------------------------------
# Daemon Core Loop & Process Spawning
# ---------------------------------------------------------------------------


def _run_daemon_core(
    state_dir: Path,
    source_name: str,
    proxy_url: str,
    cfg: dict[str, Any],
    *,
    fresh: bool = False,
    max_ticks: int | None = None,
) -> int:
    """Execute the monitoring daemon loop (used by both detached daemon and --foreground)."""
    global _ACTIVE_STOP_CHECK

    paths = state_paths(state_dir)
    tz, _ = parse_timezone(cfg.get("timezone"))
    proxy_redacted = redact_proxy(proxy_url)
    tick_interval = int(cfg.get("tick_interval_sec", 300))
    ip_interval = int(cfg.get("ip_check_interval_sec", 900))
    slow_interval = int(cfg.get("slow_stream_interval_sec", 1800))
    idle_interval = int(cfg.get("idle_test_interval_sec", 3600))
    sleep_gap_thresh = float(cfg.get("sleep_gap_threshold_sec", 420))

    stop_requested = False

    def _handle_sig(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    old_sigint = signal.getsignal(signal.SIGINT)
    old_sigterm = signal.getsignal(signal.SIGTERM) if hasattr(signal, "SIGTERM") else None
    try:
        signal.signal(signal.SIGINT, _handle_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sig)
    except Exception:
        pass

    def _should_stop() -> bool:
        return stop_requested or paths["stop"].exists()

    prev_hook = _ACTIVE_STOP_CHECK
    _ACTIVE_STOP_CHECK = _should_stop

    conn = connect_db_rw(paths["db"])
    run_id: int | None = None
    source_id: int | None = None
    try:
        reconcile_active_runs(state_dir, conn)
        remove_file_quiet(paths["stop"])

        now_ts = _now_epoch()
        pid = os.getpid()
        _, pid_ct = get_process_info(pid)

        try:
            with tx_immediate(conn):
                active = conn.execute(
                    "SELECT r.id, s.name FROM runs r JOIN sources s ON s.id = r.source_id "
                    "WHERE r.stop_reason = 'active'"
                ).fetchone()
                if active is not None:
                    append_log(
                        paths["log"],
                        f"Refused start for '{source_name}': source '{active['name']}' is active.",
                    )
                    return EXIT_CONFLICT

                src_row, _ = get_or_create_source_in_tx(
                    conn, source_name, proxy_redacted, now_ts, fresh=fresh
                )
                source_id = int(src_row["id"])
                canonical_name = str(src_row["name"])

                cur = conn.execute(
                    "INSERT INTO runs("
                    "source_id, kind, proxy_redacted, started_at, last_heartbeat_at, ended_at, "
                    "stop_reason, tick_interval_sec, pid, pid_create_time, split_from_run_id, excluded"
                    ") VALUES (?, 'daemon', ?, ?, ?, NULL, 'active', ?, ?, ?, NULL, 0)",
                    (source_id, proxy_redacted, now_ts, now_ts, tick_interval, pid, pid_ct),
                )
                run_id = int(cur.lastrowid)
        except sqlite3.IntegrityError:
            append_log(paths["log"], f"Active run conflict while starting '{source_name}'.")
            return EXIT_CONFLICT

        write_pid_file(
            paths["pid"],
            {
                "pid": pid,
                "create_time": pid_ct,
                "started_at": now_ts,
                "run_id": run_id,
                "source": canonical_name,
                "proxy_redacted": proxy_redacted,
            },
        )
        append_log(
            paths["log"],
            f"Daemon started: run_id={run_id} source={canonical_name} proxy={proxy_redacted} pid={pid}",
        )

        # Track per-daemon cadence
        seq = 0
        last_tick_ts: float | None = None
        expected_next_ts: float | None = None
        sleep_tolerance = max(60.0, sleep_gap_thresh - tick_interval)
        last_ip_ts: float | None = None
        last_slow_ts: float | None = None
        last_idle_ts: float | None = None
        last_ip_val: str | None = None
        last_country_val: str | None = None
        last_asn_val: str | None = None
        prev_ip_drifted = False
        startup_speed_checked = False

        while not _should_stop():
            tick_start = _now_epoch()
            sleep_gap = detect_sleep_gap(
                last_tick_ts, expected_next_ts, tick_start, sleep_tolerance
            )

            # 1. Tick probes
            probe_rows, cancelled = run_tick_probes(proxy_url)
            if cancelled or _should_stop():
                break

            tick_ts = _now_epoch()
            seq += 1
            peak_flag = is_peak_ts(tick_ts, cfg, tz)

            with tx_immediate(conn):
                cur = conn.execute(
                    "INSERT INTO ticks(run_id, seq_in_run, ts, is_peak, sleep_gap_sec) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (run_id, seq, tick_ts, peak_flag, sleep_gap),
                )
                tick_id = int(cur.lastrowid)
                for pr in probe_rows:
                    conn.execute(
                        "INSERT INTO probes("
                        "tick_id, run_id, ts, target, http_code, content_type, "
                        "appconnect_ms, ttfb_ms, total_ms, bytes, curl_rc, verdict"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            tick_id,
                            run_id,
                            pr["ts"],
                            pr["target"],
                            pr["http_code"],
                            pr["content_type"],
                            pr["appconnect_ms"],
                            pr["ttfb_ms"],
                            pr["total_ms"],
                            pr["bytes"],
                            pr["curl_rc"],
                            pr["verdict"],
                        ),
                    )
                conn.execute(
                    "UPDATE runs SET last_heartbeat_at = ? WHERE id = ?",
                    (tick_ts, run_id),
                )
            last_tick_ts = tick_ts

            # 2. IP & Geo Drift check (startup + every ip_interval)
            now_cur = _now_epoch()
            if not _should_stop() and (
                last_ip_ts is None or (now_cur - last_ip_ts) >= ip_interval
            ):
                src_base = conn.execute(
                    "SELECT baseline_country, baseline_asn FROM sources WHERE id = ?",
                    (source_id,),
                ).fetchone()
                b_country = src_base["baseline_country"] if src_base else None
                b_asn = src_base["baseline_asn"] if src_base else None

                snap, ip_cancelled = run_ip_check(
                    proxy_url,
                    last_ip=last_ip_val,
                    last_country=last_country_val,
                    last_asn=last_asn_val,
                    baseline_country=b_country,
                    baseline_asn=b_asn,
                    confirm_drift=True,
                    already_drifted=prev_ip_drifted,
                )
                if ip_cancelled or _should_stop():
                    break

                ip_ts = float(snap["ts"])
                ip_peak = is_peak_ts(ip_ts, cfg, tz)
                with tx_immediate(conn):
                    conn.execute(
                        "INSERT INTO ip_checks("
                        "run_id, ts, is_peak, ip1, ip2, flapped, cf_ip, cf_loc, cf_colo, "
                        "ai_ip, ai_loc, rule_split, country, asn_org, anomaly"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            run_id,
                            ip_ts,
                            ip_peak,
                            snap["ip1"],
                            snap["ip2"],
                            snap["flapped"],
                            snap["cf_ip"],
                            snap["cf_loc"],
                            snap["cf_colo"],
                            snap["ai_ip"],
                            snap["ai_loc"],
                            snap["rule_split"],
                            snap["country"],
                            snap["asn_org"],
                            snap["anomaly"],
                        ),
                    )
                    if not b_country and snap["country"]:
                        conn.execute(
                            "UPDATE sources SET baseline_country = ?, baseline_asn = ?, updated_at = ? "
                            "WHERE id = ?",
                            (snap["country"], snap["asn_org"], ip_ts, source_id),
                        )
                    elif not b_asn and snap["asn_org"]:
                        conn.execute(
                            "UPDATE sources SET baseline_asn = ?, updated_at = ? WHERE id = ?",
                            (snap["asn_org"], ip_ts, source_id),
                        )
                    conn.execute(
                        "UPDATE runs SET last_heartbeat_at = ? WHERE id = ?",
                        (ip_ts, run_id),
                    )

                last_ip_ts = ip_ts
                last_ip_val = snap["ip1"] or snap["cf_ip"] or last_ip_val
                last_country_val = snap["country"] or last_country_val
                last_asn_val = snap["asn_org"] or last_asn_val
                prev_ip_drifted = bool(snap["anomaly"])
                if snap["anomaly"]:
                    append_log(
                        paths["log"],
                        f"EXIT DRIFT ({snap['anomaly']}): {b_country}/{b_asn} -> {snap['country']}/{snap['asn_org']}",
                    )

            # 3. Startup speed test (SQLite-deduplicated)
            if not _should_stop() and not startup_speed_checked:
                startup_speed_checked = True
                now_cur = _now_epoch()
                do_spd, spd_note = should_run_startup_speed(conn, source_id, now_cur, cfg, tz)
                if do_spd:
                    spd = run_speed_test(proxy_url, trigger="startup")
                    if spd.get("cancelled") or _should_stop():
                        break
                    spd_ts = float(spd["ts"])
                    with tx_immediate(conn):
                        conn.execute(
                            "INSERT INTO speed_tests("
                            "run_id, ts, is_peak, trigger, bytes, duration_s, mbps, ok, error"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                run_id,
                                spd_ts,
                                is_peak_ts(spd_ts, cfg, tz),
                                "startup",
                                spd["bytes"],
                                spd["duration_s"],
                                spd["mbps"],
                                spd["ok"],
                                spd["error"],
                            ),
                        )
                        conn.execute(
                            "UPDATE runs SET last_heartbeat_at = ? WHERE id = ?",
                            (spd_ts, run_id),
                        )
                elif spd_note:
                    append_log(paths["log"], f"Startup speed test skipped: {spd_note}")

            # 4. Slow stream test (~110s, every slow_interval)
            now_cur = _now_epoch()
            if not _should_stop() and (
                last_slow_ts is not None and (now_cur - last_slow_ts) >= slow_interval
            ):
                st = run_slow_stream_test(proxy_url)
                if st.get("cancelled") or _should_stop():
                    break
                st_ts = float(st["ts"])
                with tx_immediate(conn):
                    conn.execute(
                        "INSERT INTO stream_tests("
                        "run_id, ts, is_peak, kind, duration_s, bytes, ok, error"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            run_id,
                            st_ts,
                            is_peak_ts(st_ts, cfg, tz),
                            st["kind"],
                            st["duration_s"],
                            st["bytes"],
                            st["ok"],
                            st["error"],
                        ),
                    )
                    conn.execute(
                        "UPDATE runs SET last_heartbeat_at = ? WHERE id = ?",
                        (st_ts, run_id),
                    )
                last_slow_ts = st_ts
            elif last_slow_ts is None:
                # Arm initial timer so first slow stream runs after 1 cadence
                last_slow_ts = now_cur

            # 5. Silent idle tunnel test (65s, every idle_interval)
            now_cur = _now_epoch()
            if not _should_stop() and (
                last_idle_ts is not None and (now_cur - last_idle_ts) >= idle_interval
            ):
                it = run_idle_stream_test(proxy_url)
                if it.get("cancelled") or _should_stop():
                    break
                it_ts = float(it["ts"])
                if it.get("skipped"):
                    append_log(paths["log"], f"Idle tunnel test skipped: {it.get('error')}")
                else:
                    with tx_immediate(conn):
                        conn.execute(
                            "INSERT INTO stream_tests("
                            "run_id, ts, is_peak, kind, duration_s, bytes, ok, error"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                run_id,
                                it_ts,
                                is_peak_ts(it_ts, cfg, tz),
                                it["kind"],
                                it["duration_s"],
                                it["bytes"],
                                it["ok"],
                                it["error"],
                            ),
                        )
                        conn.execute(
                            "UPDATE runs SET last_heartbeat_at = ? WHERE id = ?",
                            (it_ts, run_id),
                        )
                last_idle_ts = it_ts
            elif last_idle_ts is None:
                last_idle_ts = now_cur

            # 6. Scheduled speed test (SQLite-deduplicated by local date + slot)
            if not _should_stop():
                now_cur = _now_epoch()
                do_sched, sched_note = should_run_scheduled_speed(
                    conn, source_id, now_cur, cfg, tz
                )
                if do_sched:
                    spd = run_speed_test(proxy_url, trigger="scheduled")
                    if spd.get("cancelled") or _should_stop():
                        break
                    spd_ts = float(spd["ts"])
                    with tx_immediate(conn):
                        conn.execute(
                            "INSERT INTO speed_tests("
                            "run_id, ts, is_peak, trigger, bytes, duration_s, mbps, ok, error"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                run_id,
                                spd_ts,
                                is_peak_ts(spd_ts, cfg, tz),
                                "scheduled",
                                spd["bytes"],
                                spd["duration_s"],
                                spd["mbps"],
                                spd["ok"],
                                spd["error"],
                            ),
                        )
                        conn.execute(
                            "UPDATE runs SET last_heartbeat_at = ? WHERE id = ?",
                            (spd_ts, run_id),
                        )
                    append_log(
                        paths["log"],
                        f"Scheduled speed test ({sched_note}): ok={spd['ok']} mbps={spd['mbps']}",
                    )

            if max_ticks is not None and seq >= max_ticks:
                break

            # Wait until next tick (recording expected_next_ts for accurate sleep-gap detection)
            sleep_start = _now_epoch()
            elapsed = sleep_start - tick_start
            wait_s = max(1.0, tick_interval - elapsed)
            expected_next_ts = sleep_start + wait_s
            if _interruptible_sleep(wait_s):
                break

        return EXIT_OK
    except Exception as exc:
        append_log(paths["log"], f"Daemon error: {type(exc).__name__}: {exc}")
        return EXIT_ERROR
    finally:
        _ACTIVE_STOP_CHECK = prev_hook
        try:
            signal.signal(signal.SIGINT, old_sigint)
            if old_sigterm is not None and hasattr(signal, "SIGTERM"):
                signal.signal(signal.SIGTERM, old_sigterm)
        except Exception:
            pass

        if run_id is not None:
            reason = "stopped"
            if paths["stop"].exists():
                try:
                    raw_reason = paths["stop"].read_text(encoding="utf-8").strip()
                    if raw_reason in ("stopped", "switched"):
                        reason = raw_reason
                except Exception:
                    pass
            end_ts = _now_epoch()
            try:
                with tx_immediate(conn):
                    conn.execute(
                        "UPDATE runs SET stop_reason = ?, ended_at = ?, last_heartbeat_at = ? "
                        "WHERE id = ? AND stop_reason = 'active'",
                        (reason, end_ts, end_ts, run_id),
                    )
            except Exception:
                pass
            append_log(paths["log"], f"Daemon exited cleanly: run_id={run_id} reason={reason}")

        pid_info = read_pid_file(paths["pid"])
        if pid_info and pid_info.get("pid") == os.getpid():
            remove_file_quiet(paths["pid"])
        remove_file_quiet(paths["stop"])
        conn.close()


def _spawn_detached_daemon(
    state_dir: Path,
    source_name: str,
    proxy_url: str,
    *,
    fresh: bool = False,
    speed_hours_arg: str | None = None,
) -> tuple[bool, dict[str, Any] | str]:
    """Spawn detached background daemon and wait until PID file confirms registration."""
    paths = state_paths(state_dir)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    remove_file_quiet(paths["stop"])

    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--state-dir",
        str(state_dir),
        "_daemon",
        source_name,
    ]
    if fresh:
        cmd.append("--fresh")
    if speed_hours_arg is not None:
        cmd.extend(["--speed-hours", speed_hours_arg])

    env = os.environ.copy()
    env[RUNTIME_PROXY_ENV] = proxy_url
    env["PYTHONUTF8"] = "1"

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": env,
    }
    if sys.platform == "win32":
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        DETACHED_PROCESS = 0x00000008
        CREATE_NO_WINDOW = 0x08000000
        popen_kwargs["creationflags"] = (
            CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_NO_WINDOW
        )
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)

    # Wait up to 8s for child to write monitor.pid with its PID
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        info = read_pid_file(paths["pid"])
        if info and info.get("pid") == proc.pid:
            return True, info
        rc = proc.poll()
        if rc is not None:
            return False, f"Daemon process exited immediately with code {rc} (see {paths['log']})"
        time.sleep(0.1)

    if is_pid_alive(proc.pid):
        info = read_pid_file(paths["pid"])
        if info:
            return True, info
        return True, {"pid": proc.pid, "source": source_name, "proxy_redacted": redact_proxy(proxy_url)}
    return False, f"Timed out waiting for daemon startup (see {paths['log']})"


def _terminate_and_wait(pid: int, create_time: str | None) -> bool:
    """Confirm exit of the original process, regardless of the signal result."""
    try:
        terminate_pid(pid)
    except OSError:
        # The process may have exited between the liveness check and the signal.
        pass
    deadline = time.monotonic() + 3.0
    while is_pid_alive(pid, create_time):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _stop_failure(pid: int) -> dict[str, Any]:
    return {
        "was_running": True,
        "stopped": False,
        "pid": pid,
        "error": f"Failed to stop daemon: PID {pid} is still running.",
    }


def _stop_daemon(state_dir: Path, *, reason: str = "stopped", timeout: float = 15.0) -> dict[str, Any]:
    """Stop active daemon via graceful sentinel with OS terminate fallback."""
    paths = state_paths(state_dir)
    if not paths["db"].exists():
        pid_info = read_pid_file(paths["pid"])
        if pid_info and is_pid_alive(pid_info.get("pid"), pid_info.get("create_time")):
            return _stop_failure(int(pid_info["pid"]))
        remove_file_quiet(paths["pid"])
        remove_file_quiet(paths["stop"])
        return {"was_running": False, "stopped": False, "reason": "no_database"}

    conn = connect_db_rw(paths["db"])
    try:
        reconcile_active_runs(state_dir, conn)
        active = conn.execute(
            "SELECT r.*, s.name AS source_name "
            "FROM runs r JOIN sources s ON s.id = r.source_id "
            "WHERE r.stop_reason = 'active' LIMIT 1"
        ).fetchone()
        pid_info = read_pid_file(paths["pid"])

        if active is None:
            if pid_info and is_pid_alive(pid_info.get("pid"), pid_info.get("create_time")):
                pid = int(pid_info["pid"])
                ct = pid_info.get("create_time")
                paths["stop"].write_text(reason, encoding="utf-8")
                deadline = time.monotonic() + float(timeout)
                while time.monotonic() < deadline:
                    if not is_pid_alive(pid, ct):
                        break
                    time.sleep(0.2)
                if is_pid_alive(pid, ct) and not _terminate_and_wait(pid, ct):
                    return _stop_failure(pid)
            remove_file_quiet(paths["pid"])
            remove_file_quiet(paths["stop"])
            return {"was_running": False, "stopped": True, "reason": "not_running"}

        pid = active["pid"]
        ct = active["pid_create_time"]
        run_id = int(active["id"])
        source_name = str(active["source_name"])

        paths["stop"].write_text(reason, encoding="utf-8")
        forced = False
        row_flipped = False
        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline:
            if not is_pid_alive(pid, ct):
                break
            row_check = conn.execute(
                "SELECT stop_reason FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row_check and row_check["stop_reason"] != "active":
                row_flipped = True
                break
            time.sleep(0.2)

        if row_flipped and is_pid_alive(pid, ct):
            grace_deadline = time.monotonic() + 5.0
            while time.monotonic() < grace_deadline and is_pid_alive(pid, ct):
                time.sleep(0.1)

        if is_pid_alive(pid, ct):
            forced = True
            if not _terminate_and_wait(int(pid), ct):
                return _stop_failure(pid)

        end_ts = _now_epoch()
        with tx_immediate(conn):
            conn.execute(
                "UPDATE runs SET stop_reason = ?, ended_at = ?, last_heartbeat_at = ? "
                "WHERE id = ? AND stop_reason = 'active'",
                (reason, end_ts, end_ts, run_id),
            )
        remove_file_quiet(paths["pid"])
        remove_file_quiet(paths["stop"])
        return {
            "was_running": True,
            "stopped": True,
            "forced": forced,
            "run_id": run_id,
            "source": source_name,
            "stop_reason": reason,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Read-Only Analytics, Reporting & Comparison Engine
# ---------------------------------------------------------------------------


def _select_runs_for_sources(
    conn: sqlite3.Connection,
    source_ids: list[int],
    *,
    run_id: int | None = None,
    include_excluded: bool = False,
) -> list[sqlite3.Row]:
    if run_id is not None:
        rows = conn.execute(
            "SELECT r.*, s.name AS source_name, s.baseline_country, s.baseline_asn "
            "FROM runs r JOIN sources s ON s.id = r.source_id WHERE r.id = ?",
            (run_id,),
        ).fetchall()
        return list(rows)

    if not source_ids:
        return []
    placeholders = ",".join("?" for _ in source_ids)
    excl_clause = "" if include_excluded else "AND r.excluded = 0"
    rows = conn.execute(
        f"SELECT r.*, s.name AS source_name, s.baseline_country, s.baseline_asn "
        f"FROM runs r JOIN sources s ON s.id = r.source_id "
        f"WHERE r.source_id IN ({placeholders}) {excl_clause} "
        f"ORDER BY r.started_at ASC",
        tuple(source_ids),
    ).fetchall()
    return list(rows)


def compute_report_data(
    conn: sqlite3.Connection,
    source_rows: list[sqlite3.Row],
    cfg: dict[str, Any],
    tz: tzinfo,
    *,
    label: str,
    window: str = "all",
    last_sec: float | None = None,
    active_last_sec: float | None = None,
    run_id: int | None = None,
    peak_only: bool = False,
    by_ip: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Compute comprehensive read-only stats, trends, incidents, drift, and grade."""
    ref_now = _now_epoch() if now_ts is None else float(now_ts)
    source_ids = [int(r["id"]) for r in source_rows]
    runs = _select_runs_for_sources(conn, source_ids, run_id=run_id)
    run_map = {int(r["id"]): r for r in runs}
    run_ids = list(run_map.keys())

    if not run_ids:
        empty_stats: dict[str, Any] = {
            "active_hours": 0.0,
            "peak_hours": 0.0,
            "peak_windows": 0,
            "peak_ticks": 0,
            "total_ticks": 0,
        }
        graded = grade(empty_stats, cfg)
        return {
            "source": label,
            "window": window,
            "peak_only": peak_only,
            "runs_count": 0,
            "daemon_runs_count": 0,
            "active_hours": 0.0,
            "peak_hours": 0.0,
            "peak_windows": 0,
            "sleep_gaps": [],
            "stats": empty_stats,
            "grade": graded,
            "off_peak": {},
            "peak": {},
            "ai_endpoints": {},
            "daily_trend": [],
            "incidents": [],
            "drift_events": [],
            "by_ip": [] if by_ip else None,
        }

    ph = ",".join("?" for _ in run_ids)
    params = tuple(run_ids)

    all_ticks = conn.execute(
        f"SELECT * FROM ticks WHERE run_id IN ({ph}) ORDER BY run_id ASC, seq_in_run ASC, ts ASC",
        params,
    ).fetchall()
    all_probes = conn.execute(
        f"SELECT * FROM probes WHERE run_id IN ({ph}) ORDER BY ts ASC",
        params,
    ).fetchall()
    all_ips = conn.execute(
        f"SELECT * FROM ip_checks WHERE run_id IN ({ph}) ORDER BY ts ASC",
        params,
    ).fetchall()
    all_streams = conn.execute(
        f"SELECT * FROM stream_tests WHERE run_id IN ({ph}) ORDER BY ts ASC",
        params,
    ).fetchall()
    all_speeds = conn.execute(
        f"SELECT * FROM speed_tests WHERE run_id IN ({ph}) ORDER BY ts ASC",
        params,
    ).fetchall()

    # Window filtering
    if last_sec is not None:
        cutoff = ref_now - float(last_sec)
        ticks = [t for t in all_ticks if float(t["ts"]) >= cutoff]
        probes = [p for p in all_probes if float(p["ts"]) >= cutoff]
        ips = [i for i in all_ips if float(i["ts"]) >= cutoff]
        streams = [s for s in all_streams if float(s["ts"]) >= cutoff]
        speeds = [s for s in all_speeds if float(s["ts"]) >= cutoff]
    elif active_last_sec is not None:
        # Select most recent active daemon ticks accumulating up to active_last_sec
        daemon_ticks_desc = sorted(
            (t for t in all_ticks if run_map[int(t["run_id"])]["kind"] == "daemon"),
            key=lambda r: float(r["ts"]),
            reverse=True,
        )
        selected_tick_ids: set[int] = set()
        run_bounds: dict[int, list[float]] = {}
        acc_sec = 0.0
        for t in daemon_ticks_desc:
            r_id = int(t["run_id"])
            step = float(run_map[r_id]["tick_interval_sec"] or 300)
            if acc_sec >= active_last_sec and selected_tick_ids:
                break
            selected_tick_ids.add(int(t["id"]))
            acc_sec += step
            ts_v = float(t["ts"])
            if r_id not in run_bounds:
                run_bounds[r_id] = [ts_v - step, ts_v + step]
            else:
                run_bounds[r_id][0] = min(run_bounds[r_id][0], ts_v - step)
                run_bounds[r_id][1] = max(run_bounds[r_id][1], ts_v + step)

        def _in_active_bounds(rid: int, ts_val: float) -> bool:
            b = run_bounds.get(rid)
            return bool(b and b[0] <= ts_val <= b[1])

        ticks = [t for t in all_ticks if int(t["id"]) in selected_tick_ids]
        probes = [
            p
            for p in all_probes
            if (p["tick_id"] is not None and int(p["tick_id"]) in selected_tick_ids)
            or _in_active_bounds(int(p["run_id"]), float(p["ts"]))
        ]
        ips = [i for i in all_ips if _in_active_bounds(int(i["run_id"]), float(i["ts"]))]
        streams = [s for s in all_streams if _in_active_bounds(int(s["run_id"]), float(s["ts"]))]
        speeds = [s for s in all_speeds if _in_active_bounds(int(s["run_id"]), float(s["ts"]))]
    else:
        ticks = list(all_ticks)
        probes = list(all_probes)
        ips = list(all_ips)
        streams = list(all_streams)
        speeds = list(all_speeds)

    # Map tick_id -> tick row before peak_only filtering
    tick_by_id = {int(t["id"]): t for t in ticks}

    def _probe_is_peak(p: sqlite3.Row) -> int:
        tid = p["tick_id"]
        if tid is not None and int(tid) in tick_by_id:
            return int(tick_by_id[int(tid)]["is_peak"])
        return is_peak_ts(float(p["ts"]), cfg, tz)

    if peak_only:
        ticks = [t for t in ticks if int(t["is_peak"]) == 1]
        tick_by_id = {int(t["id"]): t for t in ticks}
        probes = [p for p in probes if _probe_is_peak(p) == 1]
        ips = [i for i in ips if int(i["is_peak"]) == 1]
        streams = [s for s in streams if int(s["is_peak"]) == 1]
        speeds = [s for s in speeds if int(s["is_peak"]) == 1]

    # Active hours & peak hours strictly from observed daemon ticks
    active_sec = 0.0
    peak_sec = 0.0
    peak_dates: set[str] = set()
    sleep_gaps: list[dict[str, Any]] = []
    daemon_tick_count = 0
    peak_tick_count = 0

    for t in ticks:
        r_row = run_map[int(t["run_id"])]
        if r_row["kind"] == "daemon":
            step = float(r_row["tick_interval_sec"] or 300)
            active_sec += step
            daemon_tick_count += 1
            if int(t["is_peak"]) == 1:
                peak_sec += step
                peak_tick_count += 1
                peak_dates.add(local_date_str(float(t["ts"]), tz))
        gap_s = float(t["sleep_gap_sec"] or 0.0)
        if gap_s > 0:
            sleep_gaps.append(
                {
                    "run_id": int(t["run_id"]),
                    "ts": float(t["ts"]),
                    "local_ts": format_local_ts(float(t["ts"]), tz),
                    "gap_sec": round(gap_s, 1),
                    "gap_min": round(gap_s / 60.0, 1),
                }
            )

    active_hours = round(active_sec / 3600.0, 2)
    peak_hours = round(peak_sec / 3600.0, 2)
    peak_windows = len(peak_dates)

    # Probes grouped by tick
    probes_by_tick: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for p in probes:
        if p["tick_id"] is not None:
            probes_by_tick[int(p["tick_id"])].append(p)

    # Transit availability & consecutive drop streaks (reset on run change or sleep_gap > 0)
    transit_probes = [p for p in probes if p["target"] in TRANSIT_TARGETS]
    avail_basis = transit_probes if transit_probes else probes

    def _calc_avail(rows: list[sqlite3.Row]) -> float | None:
        if not rows:
            return None
        ok_n = sum(1 for r in rows if r["verdict"] == "ok")
        return round(100.0 * ok_n / len(rows), 2)

    avail_all_pct = _calc_avail(avail_basis)
    peak_avail_basis = [p for p in avail_basis if _probe_is_peak(p) == 1]
    offpeak_avail_basis = [p for p in avail_basis if _probe_is_peak(p) == 0]
    avail_peak_pct = _calc_avail(peak_avail_basis)
    avail_offpeak_pct = _calc_avail(offpeak_avail_basis)

    max_consec_drops = 0
    isolated_peak_drops = 0
    incidents: list[dict[str, Any]] = []

    ordered_ticks = sorted(ticks, key=lambda r: (int(r["run_id"]), int(r["seq_in_run"]), float(r["ts"])))
    cur_streak_ticks: list[sqlite3.Row] = []
    prev_run_id: int | None = None

    def _flush_streak() -> None:
        nonlocal max_consec_drops, isolated_peak_drops, cur_streak_ticks
        if not cur_streak_ticks:
            return
        n = len(cur_streak_ticks)
        max_consec_drops = max(max_consec_drops, n)
        has_peak = any(int(t["is_peak"]) == 1 for t in cur_streak_ticks)
        if n == 1 and has_peak:
            isolated_peak_drops += 1
        r0 = run_map[int(cur_streak_ticks[0]["run_id"])]
        step_min = float(r0["tick_interval_sec"] or 300) / 60.0
        incidents.append(
            {
                "run_id": int(cur_streak_ticks[0]["run_id"]),
                "start_ts": float(cur_streak_ticks[0]["ts"]),
                "end_ts": float(cur_streak_ticks[-1]["ts"]),
                "start_local": format_local_ts(float(cur_streak_ticks[0]["ts"]), tz),
                "end_local": format_local_ts(float(cur_streak_ticks[-1]["ts"]), tz),
                "ticks": n,
                "est_duration_min": round(n * step_min, 1),
                "is_peak": has_peak,
            }
        )
        cur_streak_ticks = []

    drop_tick_ids: set[int] = set()
    for t in ordered_ticks:
        rid = int(t["run_id"])
        gap = float(t["sleep_gap_sec"] or 0.0)
        if prev_run_id is not None and (rid != prev_run_id or gap > 0):
            _flush_streak()
        prev_run_id = rid

        t_probes = probes_by_tick.get(int(t["id"]), [])
        t_transit = [p for p in t_probes if p["target"] in TRANSIT_TARGETS]
        basis = t_transit if t_transit else t_probes
        is_drop = bool(basis) and all(p["verdict"] == "fail" for p in basis)
        if is_drop:
            drop_tick_ids.add(int(t["id"]))
            cur_streak_ticks.append(t)
        else:
            _flush_streak()
    _flush_streak()

    # AI & GitHub breakdown (ignore AI probe fails on transit-drop ticks; availability already penalizes)
    ai_endpoints: dict[str, dict[str, Any]] = {}
    ai_total = 0
    ai_ok = 0
    ai_geo_blocks = 0
    ai_waf_html = 0
    ai_gemini_fails = 0
    ai_429_warns = 0
    ai_other_fails = 0
    github_403_warns = 0

    for target in (*AI_TARGETS, "github"):
        t_rows = [p for p in probes if p["target"] == target]
        ok_n = sum(1 for p in t_rows if p["verdict"] == "ok")
        warn_n = sum(1 for p in t_rows if p["verdict"] == "warn")
        fail_n = sum(1 for p in t_rows if p["verdict"] == "fail")
        non_drop_fail_n = sum(
            1
            for p in t_rows
            if p["verdict"] == "fail"
            and not (p["tick_id"] is not None and int(p["tick_id"]) in drop_tick_ids)
        )
        ok_lat = [
            float(p["total_ms"])
            for p in t_rows
            if p["verdict"] == "ok" and p["total_ms"] is not None
        ]
        ai_endpoints[target] = {
            "total": len(t_rows),
            "ok": ok_n,
            "warn": warn_n,
            "fail": fail_n,
            "non_drop_fail": non_drop_fail_n,
            "p50_ms": round(percentile(ok_lat, 50), 1) if ok_lat else None,
        }
        if target == "github":
            github_403_warns += sum(
                1 for p in t_rows if p["verdict"] == "warn" and int(p["http_code"] or 0) == 403
            )
            continue

        for p in t_rows:
            code = int(p["http_code"] or 0)
            ct = (p["content_type"] or "").lower()
            v = p["verdict"]
            on_drop_tick = p["tick_id"] is not None and int(p["tick_id"]) in drop_tick_ids
            if v == "fail" and on_drop_tick:
                # Availability already penalizes this transit-drop tick
                continue
            ai_total += 1
            if v == "ok":
                ai_ok += 1
            elif v == "warn" and code == 429:
                ai_429_warns += 1
            elif v == "fail":
                if target in ("anthropic", "openai") and code == 403:
                    ai_geo_blocks += 1
                elif target == "gemini" and (code == 429 or "html" in ct):
                    ai_gemini_fails += 1
                elif "html" in ct:
                    ai_waf_html += 1
                else:
                    ai_other_fails += 1

    ai_ready_count = sum(
        1
        for t in AI_TARGETS
        if ai_endpoints[t]["ok"] > 0 and ai_endpoints[t]["non_drop_fail"] == 0
    )

    # IP & Geo stability (per-source aggregation + per-day max unique IPs) + collapsed Drift events
    forbidden_set = {
        str(c).upper() for c in cfg.get("forbidden_countries", DEFAULT_CONFIG["forbidden_countries"])
    }
    ips_by_source_day: dict[int, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    all_ips_union: set[str] = set()
    countries_by_source: dict[int, set[str]] = defaultdict(set)
    all_countries_union: set[str] = set()
    flaps = 0
    forbidden_hits = 0
    rule_splits = 0
    country_shifts = 0
    asn_shifts = 0
    drift_events: list[dict[str, Any]] = []
    open_drift_by_run: dict[int, dict[str, Any]] = {}

    for ic in ips:
        rid = int(ic["run_id"])
        r_row = run_map[rid]
        sid = int(r_row["source_id"])
        day_key = local_date_str(float(ic["ts"]), tz)

        if ic["ip1"]:
            ip_s = str(ic["ip1"])
            ips_by_source_day[sid][day_key].add(ip_s)
            all_ips_union.add(ip_s)
        if ic["ip2"]:
            ip_s = str(ic["ip2"])
            ips_by_source_day[sid][day_key].add(ip_s)
            all_ips_union.add(ip_s)
        if not ic["ip1"] and not ic["ip2"] and ic["cf_ip"]:
            ip_s = str(ic["cf_ip"])
            ips_by_source_day[sid][day_key].add(ip_s)
            all_ips_union.add(ip_s)

        c_main = (ic["country"] or ic["cf_loc"] or "").upper()
        if c_main:
            countries_by_source[sid].add(c_main)
            all_countries_union.add(c_main)
        c_ai = (ic["ai_loc"] or "").upper()
        if c_main in forbidden_set or c_ai in forbidden_set or (ic["cf_loc"] or "").upper() in forbidden_set:
            forbidden_hits += 1
        if int(ic["flapped"] or 0) == 1:
            flaps += 1
        if int(ic["rule_split"] or 0) == 1:
            rule_splits += 1

        anom = ic["anomaly"]
        if anom == "country_shift":
            country_shifts += 1
        elif anom == "asn_shift":
            asn_shifts += 1

        if anom:
            if rid in open_drift_by_run:
                ev = open_drift_by_run[rid]
                ev["count"] += 1
                ev["last_ts"] = float(ic["ts"])
                ev["last_local_ts"] = format_local_ts(float(ic["ts"]), tz, iso_short=True)
                if ic["country"] or ic["cf_loc"]:
                    ev["new_country"] = ic["country"] or ic["cf_loc"]
                if ic["asn_org"]:
                    ev["new_asn"] = ic["asn_org"]
                if anom == "country_shift":
                    ev["anomaly"] = "country_shift"
            else:
                msg = format_drift_warning(
                    float(ic["ts"]),
                    r_row["baseline_country"],
                    r_row["baseline_asn"],
                    ic["country"] or ic["cf_loc"],
                    ic["asn_org"],
                    tz,
                )
                ev = {
                    "run_id": rid,
                    "source": str(r_row["source_name"]),
                    "ts": float(ic["ts"]),
                    "last_ts": float(ic["ts"]),
                    "local_ts": format_local_ts(float(ic["ts"]), tz, iso_short=True),
                    "last_local_ts": format_local_ts(float(ic["ts"]), tz, iso_short=True),
                    "count": 1,
                    "anomaly": str(anom),
                    "baseline_country": r_row["baseline_country"],
                    "baseline_asn": r_row["baseline_asn"],
                    "new_country": ic["country"] or ic["cf_loc"],
                    "new_asn": ic["asn_org"],
                    "warning": msg,
                }
                drift_events.append(ev)
                open_drift_by_run[rid] = ev
        else:
            open_drift_by_run.pop(rid, None)

    # Combine per-source IP metrics: unique_ips = max daily distinct IPs per source;
    # countries = worst single source's country list (prevents cross-node false country-hop on group rollup).
    unique_ips_daily_max = 0
    for day_map in ips_by_source_day.values():
        for day_ips in day_map.values():
            if len(day_ips) > unique_ips_daily_max:
                unique_ips_daily_max = len(day_ips)

    worst_source_countries: list[str] = []
    worst_rank = (-1, -1)
    for c_set in countries_by_source.values():
        has_forb = 1 if any(c in forbidden_set for c in c_set) else 0
        rank = (has_forb, len(c_set))
        if rank > worst_rank:
            worst_rank = rank
            worst_source_countries = sorted(c_set)

    # Streaming & Idle tests
    slow_rows = [s for s in streams if s["kind"] == "slow_110s"]
    slow_ok = sum(1 for s in slow_rows if int(s["ok"]) == 1)
    slow_pct = round(100.0 * slow_ok / len(slow_rows), 1) if slow_rows else None
    slow_peak_fails = sum(
        1 for s in slow_rows if int(s["ok"]) == 0 and int(s["is_peak"]) == 1
    )
    slow_60s_cutoffs = sum(
        1
        for s in slow_rows
        if int(s["ok"]) == 0
        and s["duration_s"] is not None
        and 50.0 <= float(s["duration_s"]) <= 70.0
    )

    idle_rows = [s for s in streams if s["kind"] == "idle_65s"]
    idle_ok = sum(1 for s in idle_rows if int(s["ok"]) == 1)
    idle_fails = len(idle_rows) - idle_ok
    idle_pct = round(100.0 * idle_ok / len(idle_rows), 1) if idle_rows else None

    # Latency (Off-Peak vs Peak vs Overall on OK transit probes, fallback OK probes)
    ok_transit = [p for p in transit_probes if p["verdict"] == "ok" and p["total_ms"] is not None]
    lat_basis = ok_transit if ok_transit else [
        p for p in probes if p["verdict"] == "ok" and p["total_ms"] is not None
    ]

    def _lat_summary(rows: list[sqlite3.Row]) -> dict[str, Any]:
        totals = [float(p["total_ms"]) for p in rows if p["total_ms"] is not None]
        apps = [float(p["appconnect_ms"]) for p in rows if p["appconnect_ms"] is not None]
        ttfbs = [float(p["ttfb_ms"]) for p in rows if p["ttfb_ms"] is not None]
        p50_v = percentile(totals, 50)
        p95_v = percentile(totals, 95)
        jit_v = (p95_v - p50_v) if (p50_v is not None and p95_v is not None) else None
        return {
            "n": len(totals),
            "p50_ms": round(p50_v, 1) if p50_v is not None else None,
            "p95_ms": round(p95_v, 1) if p95_v is not None else None,
            "jitter_ms": round(max(0.0, jit_v), 1) if jit_v is not None else None,
            "appconnect_p50_ms": round(percentile(apps, 50), 1) if apps else None,
            "ttfb_p50_ms": round(percentile(ttfbs, 50), 1) if ttfbs else None,
        }

    overall_lat = _lat_summary(lat_basis)
    peak_lat = _lat_summary([p for p in lat_basis if _probe_is_peak(p) == 1])
    offpeak_lat = _lat_summary([p for p in lat_basis if _probe_is_peak(p) == 0])

    # Speed tests (exclude 'manual' from peak/off-peak medians; fallback to manual if none)
    auto_speeds = [s for s in speeds if s["trigger"] != "manual"]
    speed_basis = auto_speeds if auto_speeds else speeds
    speed_used_manual_fallback = (len(auto_speeds) == 0 and len(speeds) > 0)

    def _speed_summary(rows: list[sqlite3.Row]) -> dict[str, Any]:
        ok_mbps = [
            float(s["mbps"]) for s in rows if int(s["ok"]) == 1 and s["mbps"] is not None
        ]
        med = percentile(ok_mbps, 50)
        return {
            "n": len(rows),
            "ok": len(ok_mbps),
            "median_mbps": round(med, 2) if med is not None else None,
            "median_mbs": round(med / 8.0, 2) if med is not None else None,
        }

    overall_spd = _speed_summary(speed_basis)
    peak_spd = _speed_summary([s for s in speed_basis if int(s["is_peak"]) == 1])
    offpeak_spd = _speed_summary([s for s in speed_basis if int(s["is_peak"]) == 0])

    # Build stats dict for pure grade()
    stats: dict[str, Any] = {
        "active_hours": active_hours,
        "peak_hours": peak_hours,
        "peak_windows": peak_windows,
        "peak_ticks": peak_tick_count,
        "total_ticks": daemon_tick_count,
        "avail_all_pct": avail_all_pct,
        "avail_peak_pct": avail_peak_pct,
        "avail_offpeak_pct": avail_offpeak_pct,
        "max_consec_drops": max_consec_drops,
        "isolated_peak_drops": isolated_peak_drops,
        "ai_total": ai_total,
        "ai_ok": ai_ok,
        "ai_ready_count": ai_ready_count,
        "ai_geo_blocks": ai_geo_blocks,
        "ai_waf_html": ai_waf_html,
        "ai_gemini_fails": ai_gemini_fails,
        "ai_429_warns": ai_429_warns,
        "ai_other_fails": ai_other_fails,
        "github_403_warns": github_403_warns,
        "ip_checks_total": len(ips),
        "unique_ips": unique_ips_daily_max,
        "unique_ips_total": len(all_ips_union),
        "flaps": flaps,
        "countries": worst_source_countries,
        "all_countries": sorted(all_countries_union),
        "forbidden_hits": forbidden_hits,
        "rule_splits": rule_splits,
        "country_shifts": country_shifts,
        "asn_shifts": asn_shifts,
        "slow_total": len(slow_rows),
        "slow_ok": slow_ok,
        "slow_pass_pct": slow_pct,
        "slow_peak_fails": slow_peak_fails,
        "slow_60s_cutoffs": slow_60s_cutoffs,
        "idle_total": len(idle_rows),
        "idle_ok": idle_ok,
        "idle_pass_pct": idle_pct,
        "idle_fails": idle_fails,
        "peak_p50_ms": peak_lat["p50_ms"],
        "peak_p95_ms": peak_lat["p95_ms"],
        "peak_jitter_ms": peak_lat["jitter_ms"],
        "overall_p50_ms": overall_lat["p50_ms"],
        "overall_p95_ms": overall_lat["p95_ms"],
        "overall_jitter_ms": overall_lat["jitter_ms"],
        "peak_speed_median_mbps": peak_spd["median_mbps"],
        "overall_speed_median_mbps": overall_spd["median_mbps"],
        "speed_total": overall_spd["n"],
        "speed_ok": overall_spd["ok"],
        "speed_used_manual_fallback": speed_used_manual_fallback,
    }
    graded = grade(stats, cfg)

    # Daily trend grouped by local date
    day_buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "active_sec": 0.0,
            "peak_sec": 0.0,
            "avail_ok": 0,
            "avail_tot": 0,
            "lat": [],
            "slow_ok": 0,
            "slow_tot": 0,
            "idle_ok": 0,
            "idle_tot": 0,
            "spd_mbps": [],
            "ips": set(),
            "drifts": 0,
        }
    )
    for t in ticks:
        d = local_date_str(float(t["ts"]), tz)
        r_row = run_map[int(t["run_id"])]
        if r_row["kind"] == "daemon":
            step = float(r_row["tick_interval_sec"] or 300)
            day_buckets[d]["active_sec"] += step
            if int(t["is_peak"]) == 1:
                day_buckets[d]["peak_sec"] += step
    for p in avail_basis:
        d = local_date_str(float(p["ts"]), tz)
        day_buckets[d]["avail_tot"] += 1
        if p["verdict"] == "ok":
            day_buckets[d]["avail_ok"] += 1
            if p["total_ms"] is not None:
                day_buckets[d]["lat"].append(float(p["total_ms"]))
    for s in slow_rows:
        d = local_date_str(float(s["ts"]), tz)
        day_buckets[d]["slow_tot"] += 1
        if int(s["ok"]) == 1:
            day_buckets[d]["slow_ok"] += 1
    for s in idle_rows:
        d = local_date_str(float(s["ts"]), tz)
        day_buckets[d]["idle_tot"] += 1
        if int(s["ok"]) == 1:
            day_buckets[d]["idle_ok"] += 1
    for sp in speed_basis:
        if int(sp["ok"]) == 1 and sp["mbps"] is not None:
            d = local_date_str(float(sp["ts"]), tz)
            day_buckets[d]["spd_mbps"].append(float(sp["mbps"]))
    for ic in ips:
        d = local_date_str(float(ic["ts"]), tz)
        if ic["ip1"]:
            day_buckets[d]["ips"].add(str(ic["ip1"]))
        elif ic["cf_ip"]:
            day_buckets[d]["ips"].add(str(ic["cf_ip"]))
        if ic["anomaly"]:
            day_buckets[d]["drifts"] += 1

    daily_trend: list[dict[str, Any]] = []
    for day in sorted(day_buckets.keys()):
        b = day_buckets[day]
        av = round(100.0 * b["avail_ok"] / b["avail_tot"], 1) if b["avail_tot"] else None
        p50_d = percentile(b["lat"], 50)
        spd_d = percentile(b["spd_mbps"], 50)
        daily_trend.append(
            {
                "date": day,
                "active_hours": round(b["active_sec"] / 3600.0, 2),
                "peak_hours": round(b["peak_sec"] / 3600.0, 2),
                "avail_pct": av,
                "p50_ms": round(p50_d, 1) if p50_d is not None else None,
                "slow": f"{b['slow_ok']}/{b['slow_tot']}",
                "idle": f"{b['idle_ok']}/{b['idle_tot']}",
                "speed_mbps": round(spd_d, 1) if spd_d is not None else None,
                "unique_ips": len(b["ips"]),
                "drifts": b["drifts"],
            }
        )

    # Optional --by-ip breakdown
    by_ip_rows: list[dict[str, Any]] | None = None
    if by_ip:
        ips_by_run: dict[int, list[sqlite3.Row]] = defaultdict(list)
        for ic in ips:
            ips_by_run[int(ic["run_id"])].append(ic)

        def _ip_for_ts(rid: int, ts_val: float) -> tuple[str, str, str]:
            r_ips = ips_by_run.get(rid, [])
            chosen: sqlite3.Row | None = None
            for ic in r_ips:
                if float(ic["ts"]) <= ts_val:
                    chosen = ic
                else:
                    if chosen is None:
                        chosen = ic
                    break
            if chosen is None:
                return ("unknown", "-", "-")
            ip_s = str(chosen["ip1"] or chosen["cf_ip"] or "unknown")
            c_s = str(chosen["country"] or chosen["cf_loc"] or "-")
            a_s = str(chosen["asn_org"] or "-")
            return (ip_s, c_s, a_s)

        ip_agg: dict[str, dict[str, Any]] = {}
        for p in probes:
            ip_s, c_s, a_s = _ip_for_ts(int(p["run_id"]), float(p["ts"]))
            ent = ip_agg.setdefault(
                ip_s,
                {
                    "ip": ip_s,
                    "country": c_s,
                    "asn_org": a_s,
                    "probes": 0,
                    "avail_ok": 0,
                    "avail_tot": 0,
                    "ai_fails": 0,
                    "lat": [],
                },
            )
            ent["probes"] += 1
            if p["target"] in TRANSIT_TARGETS:
                ent["avail_tot"] += 1
                if p["verdict"] == "ok":
                    ent["avail_ok"] += 1
                    if p["total_ms"] is not None:
                        ent["lat"].append(float(p["total_ms"]))
            if p["target"] in AI_TARGETS and p["verdict"] == "fail":
                ent["ai_fails"] += 1

        by_ip_rows = []
        for ip_s in sorted(ip_agg.keys()):
            e = ip_agg[ip_s]
            av = round(100.0 * e["avail_ok"] / e["avail_tot"], 1) if e["avail_tot"] else None
            p50_ip = percentile(e["lat"], 50)
            by_ip_rows.append(
                {
                    "ip": e["ip"],
                    "country": e["country"],
                    "asn_org": e["asn_org"],
                    "probes": e["probes"],
                    "avail_pct": av,
                    "p50_ms": round(p50_ip, 1) if p50_ip is not None else None,
                    "ai_fails": e["ai_fails"],
                }
            )

    latest_ip = ips[-1] if ips else None
    latest_exit = None
    if latest_ip is not None:
        latest_exit = {
            "ip": latest_ip["ip1"] or latest_ip["cf_ip"],
            "country": latest_ip["country"] or latest_ip["cf_loc"],
            "asn_org": latest_ip["asn_org"],
            "colo": latest_ip["cf_colo"],
            "ts": float(latest_ip["ts"]),
        }

    return {
        "source": label,
        "window": window,
        "peak_only": peak_only,
        "runs_count": len(runs),
        "daemon_runs_count": sum(1 for r in runs if r["kind"] == "daemon"),
        "active_hours": active_hours,
        "peak_hours": peak_hours,
        "peak_windows": peak_windows,
        "sleep_gaps": sleep_gaps,
        "latest_exit": latest_exit,
        "stats": stats,
        "grade": graded,
        "off_peak": {
            "avail_pct": avail_offpeak_pct,
            "latency": offpeak_lat,
            "speed": offpeak_spd,
        },
        "peak": {
            "avail_pct": avail_peak_pct,
            "latency": peak_lat,
            "speed": peak_spd,
        },
        "overall_latency": overall_lat,
        "overall_speed": overall_spd,
        "ai_endpoints": ai_endpoints,
        "daily_trend": daily_trend,
        "incidents": incidents,
        "drift_events": drift_events,
        "by_ip": by_ip_rows,
    }


def _leaderboard_sort_key(rep: dict[str, Any]) -> tuple[Any, ...]:
    g = rep["grade"]
    v_rank = {"PASS": 0, "WARNING": 1, "PRELIMINARY": 2, "FAIL": 3}.get(g["verdict"], 4)
    hard_fail_rank = 1 if g.get("has_hard_fail") else 0
    st = rep["stats"]
    avail = st.get("avail_all_pct")
    avail_sort = -(float(avail)) if avail is not None else 1.0
    hrs = -(float(rep.get("active_hours", 0.0)))
    p50 = st.get("peak_p50_ms") or st.get("overall_p50_ms")
    p50_sort = float(p50) if p50 is not None else 1e9
    return (v_rank, hard_fail_rank, avail_sort, hrs, p50_sort, rep["source"])


def _format_compare_row(rep: dict[str, Any], cfg: dict[str, Any]) -> list[str]:
    st = rep["stats"]
    g = rep["grade"]
    min_p = int(cfg.get("min_peak_windows", 2))
    hrs = f"{rep['active_hours']:.1f}"
    peak = f"{rep['peak_windows']}/{min_p}"
    avail = f"{st['avail_all_pct']:.1f}%" if st.get("avail_all_pct") is not None else "-"
    ai = f"{st.get('ai_ready_count', 0)}/4" if st.get("ai_total", 0) > 0 else "-"

    u_ips = int(st.get("unique_ips", 0))
    if st.get("ip_checks_total", 0) == 0:
        ip_stab = "-"
    elif st.get("flaps", 0) > 0:
        ip_stab = f"FLAP({st['flaps']})"
    else:
        ip_stab = f"{u_ips} IP" if u_ips == 1 else f"{u_ips} IPs"

    s110 = f"{st['slow_pass_pct']:.0f}%" if st.get("slow_pass_pct") is not None else "-"
    i65 = f"{st['idle_pass_pct']:.0f}%" if st.get("idle_pass_pct") is not None else "-"
    p50 = st.get("peak_p50_ms") if st.get("peak_p50_ms") is not None else st.get("overall_p50_ms")
    p50_s = f"{p50:.0f}" if p50 is not None else "-"
    mbps = (
        st.get("peak_speed_median_mbps")
        if st.get("peak_speed_median_mbps") is not None
        else st.get("overall_speed_median_mbps")
    )
    mbps_s = f"{mbps:.1f}" if mbps is not None else "-"

    verdict = g["verdict"]
    if verdict == "PRELIMINARY" and g.get("coverage_note"):
        if g.get("has_hard_fail"):
            verdict = f"PRELIMINARY(FAIL! {g['coverage_note']})"
        else:
            verdict = f"PRELIMINARY({g['coverage_note']})"

    return [rep["source"], hrs, peak, avail, ai, ip_stab, s110, i65, p50_s, mbps_s, verdict]


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------


def _emit(payload: dict[str, Any], text_renderer: Callable[[], str], fmt: str) -> None:
    if fmt == "json":
        print(json_dumps_utf8(payload))
    else:
        print(text_renderer())


def cmd_check(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    tz, _ = parse_timezone(cfg.get("timezone"))
    proxy_url = args.proxy or cfg.get("proxy_url") or DEFAULT_CONFIG["proxy_url"]
    proxy_redacted = redact_proxy(proxy_url)

    source_name: str | None = None
    if args.source:
        try:
            source_name, _ = parse_source_name(args.source)
        except ValueError as exc:
            _emit({"ok": False, "error": str(exc)}, lambda: f"Error: {exc}", fmt)
            return EXIT_CONFLICT

    if args.save and not source_name:
        msg = "--save requires --source <name>."
        _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
        return EXIT_CONFLICT

    now_ts = _now_epoch()
    peak_flag = is_peak_ts(now_ts, cfg, tz)

    probe_rows, _ = run_tick_probes(proxy_url)
    ip_snap, _ = run_ip_check(proxy_url, confirm_drift=False)

    slow_res: dict[str, Any] | None = None
    idle_res: dict[str, Any] | None = None
    speed_res: dict[str, Any] | None = None

    if not args.quick:
        slow_res = run_slow_stream_test(proxy_url)
        idle_res = run_idle_stream_test(proxy_url)
        speed_res = run_speed_test(proxy_url, trigger="manual")

    saved_run_id: int | None = None
    if args.save and source_name:
        paths = state_paths(state_dir)
        conn = connect_db_rw(paths["db"])
        try:
            with tx_immediate(conn):
                src_row, _ = get_or_create_source_in_tx(conn, source_name, proxy_redacted, now_ts)
                src_id = int(src_row["id"])
                end_ts = _now_epoch()
                cur = conn.execute(
                    "INSERT INTO runs("
                    "source_id, kind, proxy_redacted, started_at, last_heartbeat_at, ended_at, "
                    "stop_reason, tick_interval_sec, pid, pid_create_time, split_from_run_id, excluded"
                    ") VALUES (?, 'check', ?, ?, ?, ?, 'stopped', ?, ?, NULL, NULL, 0)",
                    (
                        src_id,
                        proxy_redacted,
                        now_ts,
                        end_ts,
                        end_ts,
                        int(cfg.get("tick_interval_sec", 300)),
                        os.getpid(),
                    ),
                )
                saved_run_id = int(cur.lastrowid)

                tcur = conn.execute(
                    "INSERT INTO ticks(run_id, seq_in_run, ts, is_peak, sleep_gap_sec) "
                    "VALUES (?, 1, ?, ?, 0)",
                    (saved_run_id, now_ts, peak_flag),
                )
                tick_id = int(tcur.lastrowid)
                for pr in probe_rows:
                    conn.execute(
                        "INSERT INTO probes("
                        "tick_id, run_id, ts, target, http_code, content_type, "
                        "appconnect_ms, ttfb_ms, total_ms, bytes, curl_rc, verdict"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            tick_id,
                            saved_run_id,
                            pr["ts"],
                            pr["target"],
                            pr["http_code"],
                            pr["content_type"],
                            pr["appconnect_ms"],
                            pr["ttfb_ms"],
                            pr["total_ms"],
                            pr["bytes"],
                            pr["curl_rc"],
                            pr["verdict"],
                        ),
                    )
                conn.execute(
                    "INSERT INTO ip_checks("
                    "run_id, ts, is_peak, ip1, ip2, flapped, cf_ip, cf_loc, cf_colo, "
                    "ai_ip, ai_loc, rule_split, country, asn_org, anomaly"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        saved_run_id,
                        ip_snap["ts"],
                        peak_flag,
                        ip_snap["ip1"],
                        ip_snap["ip2"],
                        ip_snap["flapped"],
                        ip_snap["cf_ip"],
                        ip_snap["cf_loc"],
                        ip_snap["cf_colo"],
                        ip_snap["ai_ip"],
                        ip_snap["ai_loc"],
                        ip_snap["rule_split"],
                        ip_snap["country"],
                        ip_snap["asn_org"],
                        ip_snap["anomaly"],
                    ),
                )
                if not src_row["baseline_country"] and ip_snap["country"]:
                    conn.execute(
                        "UPDATE sources SET baseline_country = ?, baseline_asn = ?, updated_at = ? "
                        "WHERE id = ?",
                        (ip_snap["country"], ip_snap["asn_org"], end_ts, src_id),
                    )
                for st in (slow_res, idle_res):
                    if st is not None and not st.get("skipped"):
                        conn.execute(
                            "INSERT INTO stream_tests("
                            "run_id, ts, is_peak, kind, duration_s, bytes, ok, error"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                saved_run_id,
                                st["ts"],
                                peak_flag,
                                st["kind"],
                                st["duration_s"],
                                st["bytes"],
                                st["ok"],
                                st["error"],
                            ),
                        )
                if speed_res is not None:
                    conn.execute(
                        "INSERT INTO speed_tests("
                        "run_id, ts, is_peak, trigger, bytes, duration_s, mbps, ok, error"
                        ") VALUES (?, ?, ?, 'manual', ?, ?, ?, ?, ?)",
                        (
                            saved_run_id,
                            speed_res["ts"],
                            peak_flag,
                            speed_res["bytes"],
                            speed_res["duration_s"],
                            speed_res["mbps"],
                            speed_res["ok"],
                            speed_res["error"],
                        ),
                    )
        finally:
            conn.close()

    payload = {
        "ok": True,
        "mode": "quick" if args.quick else "full",
        "ts": now_ts,
        "local_ts": format_local_ts(now_ts, tz),
        "is_peak": bool(peak_flag),
        "proxy_redacted": proxy_redacted,
        "source": source_name,
        "saved_run_id": saved_run_id,
        "probes": probe_rows,
        "ip_check": ip_snap,
        "slow_110s": slow_res,
        "idle_65s": idle_res,
        "speed_test": speed_res,
    }

    def _render() -> str:
        lines = [
            f"Proxy Check ({'quick' if args.quick else 'full'}) @ {format_local_ts(now_ts, tz)}"
            + (" [PEAK]" if peak_flag else " [OFF-PEAK]"),
            f"Proxy: {proxy_redacted}"
            + (f"  Source: {source_name}" if source_name else "")
            + (f"  Saved run: #{saved_run_id}" if saved_run_id else ""),
            "",
        ]
        p_rows = [
            [
                p["target"],
                str(p["http_code"]),
                p["content_type"][:28] or "-",
                f"{p['appconnect_ms']:.0f}",
                f"{p['ttfb_ms']:.0f}",
                f"{p['total_ms']:.0f}",
                str(p["curl_rc"]),
                p["verdict"].upper(),
            ]
            for p in probe_rows
        ]
        lines.append(
            render_table(
                ["TARGET", "HTTP", "CONTENT-TYPE", "TLSms", "TTFBms", "TOTms", "RC", "VERDICT"],
                p_rows,
                ["left", "right", "left", "right", "right", "right", "right", "left"],
            )
        )
        lines.append("")
        lines.append(
            f"Exit IP: ip1={ip_snap['ip1'] or '-'} ip2={ip_snap['ip2'] or '-'} "
            f"flapped={'YES!' if ip_snap['flapped'] else 'no'}"
        )
        lines.append(
            f"Geo/ASN: country={ip_snap['country'] or '-'} asn={ip_snap['asn_org'] or '-'} "
            f"cf={ip_snap['cf_loc'] or '-'}/{ip_snap['cf_colo'] or '-'} "
            f"ai={ip_snap['ai_loc'] or '-'} rule_split={'YES!' if ip_snap['rule_split'] else 'no'}"
        )
        if slow_res is not None:
            lines.append(
                f"Slow Stream (110s): {'PASS' if slow_res['ok'] else 'FAIL'} "
                f"({slow_res['duration_s']}s, {slow_res['bytes']} bytes"
                + (f", {slow_res['error']}" if slow_res["error"] else "")
                + ")"
            )
        if idle_res is not None:
            idle_status = "SKIPPED" if idle_res.get("skipped") else ("PASS" if idle_res["ok"] else "FAIL")
            lines.append(
                f"Idle Tunnel (65s):  {idle_status} "
                f"({idle_res['duration_s']}s"
                + (f", {idle_res['error']}" if idle_res["error"] else "")
                + ")"
            )
        if speed_res is not None:
            mbs = f"{speed_res['mbps'] / 8.0:.2f} MB/s" if speed_res["mbps"] is not None else "-"
            mbps = f"{speed_res['mbps']:.1f} Mbps" if speed_res["mbps"] is not None else "-"
            lines.append(
                f"Speed Test (10MiB): {'PASS' if speed_res['ok'] else 'FAIL'} "
                f"({mbps} / {mbs}, {speed_res['duration_s']}s"
                + (f", {speed_res['error']}" if speed_res["error"] else "")
                + ")"
            )
        return "\n".join(lines)

    _emit(payload, _render, fmt)
    return EXIT_OK


def cmd_start(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    try:
        source_name, _ = parse_source_name(args.source)
        speed_hours = parse_speed_hours_arg(args.speed_hours)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)}, lambda: f"Error: {exc}", fmt)
        return EXIT_CONFLICT

    eff_cfg = dict(cfg)
    if speed_hours is not None:
        eff_cfg["speed_hours"] = speed_hours
    proxy_url = args.proxy or eff_cfg.get("proxy_url") or DEFAULT_CONFIG["proxy_url"]
    proxy_redacted = redact_proxy(proxy_url)
    tz, _ = parse_timezone(eff_cfg.get("timezone"))

    paths = state_paths(state_dir)
    conn = connect_db_rw(paths["db"])
    resume_summary: dict[str, Any] | None = None
    try:
        reconcile_active_runs(state_dir, conn)
        active = conn.execute(
            "SELECT r.id, r.pid, s.name AS source_name "
            "FROM runs r JOIN sources s ON s.id = r.source_id "
            "WHERE r.stop_reason = 'active' LIMIT 1"
        ).fetchone()
        if active is not None:
            cur_src = str(active["source_name"])
            if cur_src == source_name:
                msg = f"Source '{cur_src}' is already active (run #{active['id']}, PID {active['pid']})."
            else:
                msg = (
                    f"Source '{cur_src}' is currently active (run #{active['id']}, PID {active['pid']}). "
                    f"Use 'switch {source_name}' or 'stop' first."
                )
            _emit(
                {"ok": False, "error": "conflict_active_source", "active_source": cur_src, "message": msg},
                lambda: f"Error: {msg}",
                fmt,
            )
            return EXIT_CONFLICT

        existing = conn.execute(
            "SELECT * FROM sources WHERE name = ? AND archived = 0", (source_name,)
        ).fetchone()
        if existing is not None and not args.fresh:
            rep = compute_report_data(conn, [existing], eff_cfg, tz, label=source_name)
            resume_summary = {
                "resuming": True,
                "active_hours": rep["active_hours"],
                "runs_count": rep["runs_count"],
                "last_verdict": rep["grade"]["verdict"],
            }
    finally:
        conn.close()

    if args.foreground:
        return _run_daemon_core(
            state_dir, source_name, proxy_url, eff_cfg, fresh=bool(args.fresh)
        )

    ok, info = _spawn_detached_daemon(
        state_dir,
        source_name,
        proxy_url,
        fresh=bool(args.fresh),
        speed_hours_arg=args.speed_hours,
    )
    if not ok:
        _emit({"ok": False, "error": str(info)}, lambda: f"Error: {info}", fmt)
        return EXIT_ERROR

    assert isinstance(info, dict)
    payload = {
        "ok": True,
        "action": "resume" if resume_summary else ("start_fresh" if args.fresh else "start"),
        "source": source_name,
        "proxy_redacted": proxy_redacted,
        "pid": info.get("pid"),
        "run_id": info.get("run_id"),
        "resume_summary": resume_summary,
    }

    def _render() -> str:
        if resume_summary:
            return (
                f"Resuming {source_name} ({resume_summary['active_hours']:.1f}h over "
                f"{resume_summary['runs_count']} runs, last verdict {resume_summary['last_verdict']})\n"
                f"Daemon started: run #{info.get('run_id')} PID {info.get('pid')} via {proxy_redacted}"
            )
        prefix = "Started fresh" if args.fresh else "Started"
        return (
            f"{prefix} monitoring {source_name} "
            f"(run #{info.get('run_id')}, PID {info.get('pid')}, proxy {proxy_redacted})"
        )

    _emit(payload, _render, fmt)
    return EXIT_OK


def cmd_stop(args: argparse.Namespace, state_dir: Path, _cfg: dict[str, Any], fmt: str) -> int:
    res = _stop_daemon(state_dir, reason="stopped", timeout=float(args.timeout))
    if "error" in res:
        _emit({"ok": False, **res}, lambda: f"Error: {res['error']}", fmt)
        return EXIT_ERROR
    payload = {"ok": True, **res}

    def _render() -> str:
        if not res["was_running"]:
            return "Daemon is not running."
        note = " (forced terminate)" if res.get("forced") else ""
        return f"Stopped monitoring '{res['source']}' (run #{res['run_id']}){note}."

    _emit(payload, _render, fmt)
    return EXIT_OK


def cmd_switch(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    try:
        target_name, _ = parse_source_name(args.source)
        speed_hours = parse_speed_hours_arg(args.speed_hours)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)}, lambda: f"Error: {exc}", fmt)
        return EXIT_CONFLICT

    stop_res = _stop_daemon(state_dir, reason="switched", timeout=float(args.timeout))
    if "error" in stop_res:
        _emit({"ok": False, **stop_res}, lambda: f"Error: {stop_res['error']}", fmt)
        return EXIT_ERROR

    eff_cfg = dict(cfg)
    if speed_hours is not None:
        eff_cfg["speed_hours"] = speed_hours
    proxy_url = args.proxy or eff_cfg.get("proxy_url") or DEFAULT_CONFIG["proxy_url"]
    proxy_redacted = redact_proxy(proxy_url)

    ok, info = _spawn_detached_daemon(
        state_dir,
        target_name,
        proxy_url,
        fresh=False,
        speed_hours_arg=args.speed_hours,
    )
    if not ok:
        _emit({"ok": False, "error": str(info), "stopped": stop_res}, lambda: f"Error: {info}", fmt)
        return EXIT_ERROR

    assert isinstance(info, dict)
    payload = {
        "ok": True,
        "action": "switch",
        "previous": stop_res.get("source"),
        "previous_run_id": stop_res.get("run_id"),
        "source": target_name,
        "run_id": info.get("run_id"),
        "pid": info.get("pid"),
        "proxy_redacted": proxy_redacted,
    }

    def _render() -> str:
        prev = f"Switched from '{stop_res['source']}' (run #{stop_res['run_id']}) to " if stop_res.get("was_running") else "Started "
        return (
            f"{prev}'{target_name}' "
            f"(run #{info.get('run_id')}, PID {info.get('pid')}, proxy {proxy_redacted})"
        )

    _emit(payload, _render, fmt)
    return EXIT_OK


def cmd_resume(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    paths = state_paths(state_dir)
    if not paths["db"].exists():
        msg = "No monitoring database found. Use 'start <source>' first."
        _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
        return EXIT_CONFLICT

    conn = connect_db_rw(paths["db"])
    target_source: str | None = None
    try:
        reconcile_active_runs(state_dir, conn)
        active = conn.execute(
            "SELECT r.id, s.name AS source_name FROM runs r JOIN sources s ON s.id = r.source_id "
            "WHERE r.stop_reason = 'active' LIMIT 1"
        ).fetchone()
        if active is not None:
            msg = (
                f"Source '{active['source_name']}' is currently active (run #{active['id']}). "
                "Use 'switch <source>' or 'stop' first."
            )
            _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
            return EXIT_CONFLICT

        if args.source:
            try:
                norm, _ = parse_source_name(args.source)
            except ValueError as exc:
                _emit({"ok": False, "error": str(exc)}, lambda: f"Error: {exc}", fmt)
                return EXIT_CONFLICT
            row = conn.execute(
                "SELECT name FROM sources WHERE name = ? AND archived = 0", (norm,)
            ).fetchone()
            if row is None:
                msg = f"Source '{norm}' not found. Use 'start {norm}' to create it."
                _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
                return EXIT_CONFLICT
            target_source = str(row["name"])
        else:
            row = conn.execute(
                "SELECT s.name "
                "FROM runs r JOIN sources s ON s.id = r.source_id "
                "WHERE r.kind = 'daemon' AND r.stop_reason IN ('stopped', 'switched', 'crashed') "
                "AND s.archived = 0 "
                "ORDER BY COALESCE(r.ended_at, r.last_heartbeat_at) DESC LIMIT 1"
            ).fetchone()
            if row is None:
                msg = "No previously stopped or switched source found. Use 'start <source>'."
                _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
                return EXIT_CONFLICT
            target_source = str(row["name"])
    finally:
        conn.close()

    start_ns = argparse.Namespace(
        source=target_source,
        fresh=False,
        foreground=False,
        proxy=args.proxy,
        speed_hours=args.speed_hours,
    )
    return cmd_start(start_ns, state_dir, cfg, fmt)


def cmd_status(_args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    paths = state_paths(state_dir)
    tz, _ = parse_timezone(cfg.get("timezone"))
    now_ts = _now_epoch()

    if not paths["db"].exists():
        payload = {
            "ok": True,
            "daemon_alive": False,
            "state_dir": str(state_dir),
            "db_exists": False,
            "active_run": None,
            "latest_exit": None,
            "drift_warning": None,
            "counts": {},
        }
        _emit(
            payload,
            lambda: f"Daemon: stopped (database not initialized at {paths['db']})",
            fmt,
        )
        return EXIT_OK

    # Read-only probe first; only reconcile via RW if active run is actually dead
    ro_conn = connect_db_ro(paths["db"])
    need_reconcile = False
    try:
        active_check = ro_conn.execute(
            "SELECT pid, pid_create_time FROM runs WHERE stop_reason = 'active'"
        ).fetchall()
        for r in active_check:
            if not is_pid_alive(r["pid"], r["pid_create_time"]):
                need_reconcile = True
                break
    finally:
        ro_conn.close()

    reconciled: list[dict[str, Any]] = []
    if need_reconcile:
        reconciled = reconcile_active_runs(state_dir)

    conn = connect_db_ro(paths["db"])
    try:
        active = conn.execute(
            "SELECT r.*, s.name AS source_name, s.baseline_country, s.baseline_asn "
            "FROM runs r JOIN sources s ON s.id = r.source_id "
            "WHERE r.stop_reason = 'active' LIMIT 1"
        ).fetchone()

        daemon_alive = bool(
            active is not None and is_pid_alive(active["pid"], active["pid_create_time"])
        )

        counts = {
            tbl: int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            for tbl in ("sources", "runs", "ticks", "probes", "ip_checks", "stream_tests", "speed_tests")
        }

        target_run = active
        if target_run is None:
            target_run = conn.execute(
                "SELECT r.*, s.name AS source_name, s.baseline_country, s.baseline_asn "
                "FROM runs r JOIN sources s ON s.id = r.source_id "
                "ORDER BY r.started_at DESC LIMIT 1"
            ).fetchone()

        latest_exit: dict[str, Any] | None = None
        drift_warning: str | None = None
        sleep_gap_count = 0
        last_tick_ts: float | None = None

        if target_run is not None:
            rid = int(target_run["id"])
            last_ic = conn.execute(
                "SELECT * FROM ip_checks WHERE run_id = ? ORDER BY ts DESC LIMIT 1", (rid,)
            ).fetchone()
            if last_ic is not None:
                latest_exit = {
                    "ip": last_ic["ip1"] or last_ic["cf_ip"],
                    "country": last_ic["country"] or last_ic["cf_loc"],
                    "asn_org": last_ic["asn_org"],
                    "colo": last_ic["cf_colo"],
                    "flapped": bool(last_ic["flapped"]),
                    "rule_split": bool(last_ic["rule_split"]),
                    "anomaly": last_ic["anomaly"],
                    "ts": float(last_ic["ts"]),
                    "local_ts": format_local_ts(float(last_ic["ts"]), tz),
                }
            drift_row = conn.execute(
                "SELECT * FROM ip_checks WHERE run_id = ? AND anomaly IS NOT NULL ORDER BY ts ASC LIMIT 1",
                (rid,),
            ).fetchone()
            if drift_row is not None:
                drift_warning = format_drift_warning(
                    float(drift_row["ts"]),
                    target_run["baseline_country"],
                    target_run["baseline_asn"],
                    drift_row["country"] or drift_row["cf_loc"],
                    drift_row["asn_org"],
                    tz,
                )
            sleep_gap_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM ticks WHERE run_id = ? AND sleep_gap_sec > 0", (rid,)
                ).fetchone()[0]
            )
            lt = conn.execute(
                "SELECT MAX(ts) FROM ticks WHERE run_id = ?", (rid,)
            ).fetchone()[0]
            last_tick_ts = float(lt) if lt is not None else None

        active_info = None
        if active is not None:
            uptime_sec = max(0.0, now_ts - float(active["started_at"]))
            active_info = {
                "run_id": int(active["id"]),
                "source": str(active["source_name"]),
                "pid": active["pid"],
                "proxy_redacted": active["proxy_redacted"],
                "started_at": float(active["started_at"]),
                "started_local": format_local_ts(float(active["started_at"]), tz),
                "uptime_sec": round(uptime_sec, 1),
                "uptime_hours": round(uptime_sec / 3600.0, 2),
                "last_tick_local": format_local_ts(last_tick_ts, tz),
                "sleep_gaps": sleep_gap_count,
            }

        payload = {
            "ok": True,
            "daemon_alive": daemon_alive,
            "state_dir": str(state_dir),
            "db_exists": True,
            "reconciled_crashed": reconciled,
            "active_run": active_info,
            "latest_exit": latest_exit,
            "drift_warning": drift_warning,
            "counts": counts,
        }

        def _render() -> str:
            lines: list[str] = []
            if active_info and daemon_alive:
                lines.append(
                    f"Daemon: RUNNING (PID {active_info['pid']}, uptime {active_info['uptime_hours']:.2f}h)"
                )
                lines.append(
                    f"Source: {active_info['source']}  (run #{active_info['run_id']}, started {active_info['started_local']})"
                )
                lines.append(
                    f"Proxy:  {active_info['proxy_redacted']}  |  Last tick: {active_info['last_tick_local']}  |  Sleep gaps: {active_info['sleep_gaps']}"
                )
            else:
                lines.append("Daemon: STOPPED")
                if target_run is not None:
                    lines.append(
                        f"Last run: #{target_run['id']} ({target_run['source_name']}, "
                        f"{target_run['stop_reason']}, ended {format_local_ts(target_run['ended_at'], tz)})"
                    )
            if reconciled:
                lines.append(
                    "Reconciled crashed run(s): "
                    + ", ".join(f"#{r['run_id']}({r['source']})" for r in reconciled)
                )
            if latest_exit:
                lines.append(
                    f"Latest exit: {latest_exit['ip'] or '-'}  "
                    f"({latest_exit['country'] or '-'} / {latest_exit['asn_org'] or '-'}, "
                    f"colo={latest_exit['colo'] or '-'}) @ {latest_exit['local_ts']}"
                )
            if drift_warning:
                lines.append(drift_warning)
            lines.append(
                "DB rows: "
                + ", ".join(f"{k}={v}" for k, v in counts.items())
            )
            return "\n".join(lines)

        _emit(payload, _render, fmt)
        return EXIT_OK
    finally:
        conn.close()


def cmd_sources(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    paths = state_paths(state_dir)
    tz, _ = parse_timezone(cfg.get("timezone"))
    if not paths["db"].exists():
        _emit(
            {"ok": True, "sources": [], "message": "No monitoring database found."},
            lambda: "No sources tracked yet (database not initialized).",
            fmt,
        )
        return EXIT_OK

    conn = connect_db_ro(paths["db"])
    try:
        where = "" if args.all else "WHERE archived = 0"
        rows = conn.execute(f"SELECT * FROM sources {where} ORDER BY name ASC").fetchall()
        active_row = conn.execute(
            "SELECT source_id FROM runs WHERE stop_reason = 'active' LIMIT 1"
        ).fetchone()
        active_sid = int(active_row["source_id"]) if active_row else None

        items: list[dict[str, Any]] = []
        for s in rows:
            rep = compute_report_data(conn, [s], cfg, tz, label=str(s["name"]))
            le = rep.get("latest_exit") or {}
            exit_str = (
                f"{le.get('ip') or '-'} ({le.get('country') or '-'})"
                if le
                else (f"{s['baseline_country'] or '-'}" if s["baseline_country"] else "-")
            )
            items.append(
                {
                    "id": int(s["id"]),
                    "name": str(s["name"]),
                    "group_name": s["group_name"],
                    "active": int(s["id"]) == active_sid,
                    "archived": bool(s["archived"]),
                    "active_hours": rep["active_hours"],
                    "peak_hours": rep["peak_hours"],
                    "peak_windows": rep["peak_windows"],
                    "runs": rep["runs_count"],
                    "latest_exit": le or None,
                    "latest_exit_display": exit_str,
                    "baseline_country": s["baseline_country"],
                    "baseline_asn": s["baseline_asn"],
                    "verdict": rep["grade"]["verdict"],
                    "drift_count": len(rep["drift_events"]),
                }
            )

        payload = {"ok": True, "sources": items}

        def _render() -> str:
            if not items:
                return "No sources found."
            table_rows = []
            for it in items:
                tag = "*" if it["active"] else ("~" if it["archived"] else " ")
                verdict = it["verdict"] + (" ⚠DRIFT" if it["drift_count"] > 0 else "")
                table_rows.append(
                    [
                        f"{tag} {it['name']}",
                        f"{it['active_hours']:.1f}h",
                        f"{it['peak_hours']:.1f}h ({it['peak_windows']}d)",
                        str(it["runs"]),
                        it["latest_exit_display"],
                        verdict,
                    ]
                )
            return render_table(
                ["SOURCE", "ACTIVE", "PEAK", "RUNS", "LATEST EXIT", "VERDICT"],
                table_rows,
                ["left", "right", "right", "right", "left", "left"],
            )

        _emit(payload, _render, fmt)
        return EXIT_OK
    finally:
        conn.close()


def cmd_runs(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    paths = state_paths(state_dir)
    tz, _ = parse_timezone(cfg.get("timezone"))
    if not paths["db"].exists():
        _emit(
            {"ok": True, "runs": [], "message": "No monitoring database found."},
            lambda: "No runs recorded yet (database not initialized).",
            fmt,
        )
        return EXIT_OK

    conn = connect_db_ro(paths["db"])
    try:
        where_clauses: list[str] = []
        params: list[Any] = []
        if args.source:
            kind, matched = resolve_source_targets(conn, args.source, include_archived_exact=True)
            if kind == "none":
                msg = f"No source or group matching '{args.source}'."
                _emit({"ok": False, "error": msg, "runs": []}, lambda: f"Error: {msg}", fmt)
                return EXIT_ERROR
            sids = [int(r["id"]) for r in matched]
            ph = ",".join("?" for _ in sids)
            where_clauses.append(f"r.source_id IN ({ph})")
            params.extend(sids)

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        limit = max(1, int(args.limit))
        params.append(limit)
        rows = conn.execute(
            f"SELECT r.*, s.name AS source_name "
            f"FROM runs r JOIN sources s ON s.id = r.source_id "
            f"{where_sql} ORDER BY r.started_at DESC LIMIT ?",
            tuple(params),
        ).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            rid = int(r["id"])
            tick_cnt = int(
                conn.execute("SELECT COUNT(*) FROM ticks WHERE run_id = ?", (rid,)).fetchone()[0]
            )
            active_h = (
                round((tick_cnt * float(r["tick_interval_sec"] or 300)) / 3600.0, 2)
                if r["kind"] == "daemon"
                else 0.0
            )
            drift_row = conn.execute(
                "SELECT ts, anomaly, country, asn_org FROM ip_checks "
                "WHERE run_id = ? AND anomaly IS NOT NULL ORDER BY ts ASC LIMIT 1",
                (rid,),
            ).fetchone()
            drift_info = (
                f"⚠ {drift_row['anomaly']}@{format_local_ts(float(drift_row['ts']), tz, iso_short=True)}"
                if drift_row
                else "-"
            )
            items.append(
                {
                    "id": rid,
                    "source": str(r["source_name"]),
                    "kind": str(r["kind"]),
                    "proxy_redacted": str(r["proxy_redacted"]),
                    "started_at": float(r["started_at"]),
                    "started_local": format_local_ts(float(r["started_at"]), tz),
                    "ended_at": float(r["ended_at"]) if r["ended_at"] is not None else None,
                    "ended_local": format_local_ts(r["ended_at"], tz),
                    "stop_reason": str(r["stop_reason"]),
                    "active_hours": active_h,
                    "ticks": tick_cnt,
                    "drift": drift_info,
                    "has_drift": drift_row is not None,
                    "split_from_run_id": r["split_from_run_id"],
                    "excluded": bool(r["excluded"]),
                }
            )

        payload = {"ok": True, "runs": items}

        def _render() -> str:
            if not items:
                return "No runs found."
            t_rows = [
                [
                    str(it["id"]),
                    it["source"],
                    it["started_local"],
                    it["ended_local"],
                    it["stop_reason"],
                    f"{it['active_hours']:.2f}h",
                    it["drift"],
                    "YES" if it["excluded"] else "no",
                ]
                for it in items
            ]
            return render_table(
                ["ID", "SOURCE", "STARTED", "ENDED", "STATUS", "ACTIVE", "DRIFT", "EXCLUDED"],
                t_rows,
                ["right", "left", "left", "left", "left", "right", "left", "left"],
            )

        _emit(payload, _render, fmt)
        return EXIT_OK
    finally:
        conn.close()


def _render_report_text(rep: dict[str, Any], cfg: dict[str, Any], node_reps: list[dict[str, Any]] | None = None) -> str:
    g = rep["grade"]
    st = rep["stats"]
    lines: list[str] = []
    header_tag = " [PEAK ONLY]" if rep["peak_only"] else ""
    lines.append(
        f"=== Proxy Monitor Report: {rep['source']} (window={rep['window']}{header_tag}) ==="
    )
    lines.append(
        f"Verdict: {g['verdict']}"
        + (f" ({g['coverage_note']})" if g.get("coverage_note") else "")
        + (f"  [raw={g['raw_verdict']}]" if g.get("is_preliminary") and g.get("has_hard_fail") else "")
    )
    lines.append(
        f"Coverage: active={rep['active_hours']:.2f}h  peak={rep['peak_hours']:.2f}h "
        f"({rep['peak_windows']}/{cfg.get('min_peak_windows', 2)} peak windows)  "
        f"runs={rep['runs_count']} (daemon={rep['daemon_runs_count']})  "
        f"sleep_gaps={len(rep['sleep_gaps'])}"
    )

    if rep.get("latest_exit"):
        le = rep["latest_exit"]
        lines.append(
            f"Latest Exit: {le.get('ip') or '-'} ({le.get('country') or '-'} / {le.get('asn_org') or '-'}, colo={le.get('colo') or '-'})"
        )

    if g["reasons"]:
        lines.append("")
        lines.append("Verdict Reasons:")
        for r in g["reasons"]:
            lines.append(f"  - {r}")

    lines.append("")
    dim_rows = []
    for dname, dval in g["dimensions"].items():
        default_msg = "No samples yet" if dval["level"] == "N/A" else "All thresholds met"
        dim_rows.append([dname, dval["level"], "; ".join(dval["reasons"]) or default_msg])
    lines.append(render_table(["DIMENSION", "LEVEL", "DETAILS"], dim_rows))

    # Off-peak vs Peak stats
    lines.append("")
    op = rep.get("off_peak", {})
    pk = rep.get("peak", {})

    def _fmt_seg(label: str, seg: dict[str, Any]) -> list[str]:
        lat = seg.get("latency", {})
        spd = seg.get("speed", {})
        av = f"{seg['avail_pct']:.2f}%" if seg.get("avail_pct") is not None else "-"
        p50 = f"{lat['p50_ms']:.0f}" if lat.get("p50_ms") is not None else "-"
        p95 = f"{lat['p95_ms']:.0f}" if lat.get("p95_ms") is not None else "-"
        jit = f"{lat['jitter_ms']:.0f}" if lat.get("jitter_ms") is not None else "-"
        if spd.get("median_mbps") is not None:
            spd_s = f"{spd['median_mbps']:.1f} Mbps ({spd['median_mbs']:.2f} MB/s, n={spd['ok']})"
        else:
            spd_s = f"- (n={spd.get('n', 0)})"
        return [label, av, p50, p95, jit, spd_s]

    lines.append("Off-Peak vs Peak:")
    lines.append(
        render_table(
            ["PERIOD", "AVAIL", "P50ms", "P95ms", "JITTERms", "SPEED MEDIAN"],
            [_fmt_seg("Off-Peak", op), _fmt_seg("Peak", pk)],
            ["left", "right", "right", "right", "right", "left"],
        )
    )
    if st.get("speed_used_manual_fallback"):
        lines.append("  (Note: speed median used manual check tests; no scheduled/startup tests yet.)")

    # AI Endpoints
    if rep.get("ai_endpoints"):
        lines.append("")
        ai_rows = []
        for t, d in rep["ai_endpoints"].items():
            ai_rows.append(
                [
                    t,
                    str(d["total"]),
                    str(d["ok"]),
                    str(d["warn"]),
                    str(d["fail"]),
                    f"{d['p50_ms']:.0f}" if d["p50_ms"] is not None else "-",
                ]
            )
        lines.append("Endpoints:")
        lines.append(
            render_table(
                ["TARGET", "TOTAL", "OK", "WARN", "FAIL", "P50ms"],
                ai_rows,
                ["left", "right", "right", "right", "right", "right"],
            )
        )

    # Streaming summary
    lines.append("")
    s_pct = f"{st['slow_pass_pct']:.1f}%" if st.get("slow_pass_pct") is not None else "-"
    i_pct = f"{st['idle_pass_pct']:.1f}%" if st.get("idle_pass_pct") is not None else "-"
    lines.append(
        f"Long-Lived: slow_110s={st.get('slow_ok', 0)}/{st.get('slow_total', 0)} ({s_pct})  "
        f"idle_65s={st.get('idle_ok', 0)}/{st.get('idle_total', 0)} ({i_pct})"
    )

    # Daily trend
    if rep.get("daily_trend"):
        lines.append("")
        lines.append("Daily Trend:")
        d_rows = [
            [
                d["date"],
                f"{d['active_hours']:.1f}h",
                f"{d['peak_hours']:.1f}h",
                f"{d['avail_pct']:.1f}%" if d["avail_pct"] is not None else "-",
                f"{d['p50_ms']:.0f}" if d["p50_ms"] is not None else "-",
                d["slow"],
                d["idle"],
                f"{d['speed_mbps']:.1f}" if d["speed_mbps"] is not None else "-",
                str(d["unique_ips"]),
                str(d["drifts"]),
            ]
            for d in rep["daily_trend"]
        ]
        lines.append(
            render_table(
                ["DATE", "ACTIVE", "PEAK", "AVAIL", "P50ms", "SLOW", "IDLE", "Mbps", "IPs", "DRIFT"],
                d_rows,
                ["left", "right", "right", "right", "right", "right", "right", "right", "right", "right"],
            )
        )

    # Incidents
    if rep.get("incidents"):
        lines.append("")
        lines.append(f"Incidents ({len(rep['incidents'])}):")
        for inc in rep["incidents"][:10]:
            pk_s = " [PEAK]" if inc["is_peak"] else ""
            lines.append(
                f"  - run #{inc['run_id']}: {inc['start_local']} .. {inc['end_local']} "
                f"({inc['ticks']} tick(s), ~{inc['est_duration_min']:.0f}m){pk_s}"
            )

    # Sleep gaps
    if rep.get("sleep_gaps"):
        lines.append("")
        lines.append(f"Host-Sleep Gaps ({len(rep['sleep_gaps'])} — excluded from outages):")
        for sg in rep["sleep_gaps"][:10]:
            lines.append(f"  - run #{sg['run_id']} @ {sg['local_ts']}: gap {sg['gap_min']:.1f} min")

    # Drift events
    if rep.get("drift_events"):
        lines.append("")
        lines.append(f"Drift Events ({len(rep['drift_events'])}):")
        for de in rep["drift_events"]:
            extra = (
                f" ({de['count']} checks, until {de['last_local_ts']})"
                if int(de.get("count", 1)) > 1
                else ""
            )
            lines.append(f"  - {de['warning']}{extra}")

    # By-IP breakdown
    if rep.get("by_ip") is not None:
        lines.append("")
        lines.append("Breakdown by Exit IP:")
        if rep["by_ip"]:
            ip_rows = [
                [
                    r["ip"],
                    r["country"],
                    r["asn_org"][:32],
                    str(r["probes"]),
                    f"{r['avail_pct']:.1f}%" if r["avail_pct"] is not None else "-",
                    f"{r['p50_ms']:.0f}" if r["p50_ms"] is not None else "-",
                    str(r["ai_fails"]),
                ]
                for r in rep["by_ip"]
            ]
            lines.append(
                render_table(
                    ["EXIT IP", "CTRY", "ASN/ORG", "PROBES", "AVAIL", "P50ms", "AI_FAIL"],
                    ip_rows,
                    ["left", "left", "left", "right", "right", "right", "right"],
                )
            )
        else:
            lines.append("  (no probe data)")

    # Per-node rows for group rollup
    if node_reps:
        lines.append("")
        lines.append("Per-Node Breakdown:")
        n_rows = [_format_compare_row(nr, cfg) for nr in node_reps]
        lines.append(
            render_table(
                ["SOURCE", "HRS", "PEAK", "AVAIL", "AI", "IP-STAB", "STREAM110", "IDLE65", "P50ms", "Mbps", "VERDICT"],
                n_rows,
                ["left", "right", "right", "right", "right", "left", "right", "right", "right", "right", "left"],
            )
        )

    return "\n".join(lines)


def _parse_window_args(args: argparse.Namespace) -> tuple[str, float | None, float | None]:
    last_sec = None
    active_last_sec = None
    window = "all"
    if getattr(args, "last", None):
        last_sec = parse_duration_sec(args.last)
        window = f"last:{args.last}"
    elif getattr(args, "active_last", None):
        active_last_sec = parse_duration_sec(args.active_last)
        window = f"active-last:{args.active_last}"
    return window, last_sec, active_last_sec


def cmd_report(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    paths = state_paths(state_dir)
    tz, _ = parse_timezone(cfg.get("timezone"))
    if not paths["db"].exists():
        msg = f"No monitoring database found at {paths['db']}. Run 'start <source>' or 'check --save' first."
        _emit({"ok": False, "error": "no_database", "message": msg}, lambda: msg, fmt)
        return EXIT_ERROR

    try:
        window, last_sec, active_last_sec = _parse_window_args(args)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)}, lambda: f"Error: {exc}", fmt)
        return EXIT_CONFLICT

    conn = connect_db_ro(paths["db"])
    try:
        if args.run is not None:
            r_row = conn.execute(
                "SELECT r.*, s.name AS source_name FROM runs r JOIN sources s ON s.id = r.source_id WHERE r.id = ?",
                (int(args.run),),
            ).fetchone()
            if r_row is None:
                msg = f"Run #{args.run} not found."
                _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
                return EXIT_ERROR
            s_row = conn.execute("SELECT * FROM sources WHERE id = ?", (r_row["source_id"],)).fetchone()
            rep = compute_report_data(
                conn,
                [s_row],
                cfg,
                tz,
                label=f"{r_row['source_name']} (run #{r_row['id']})",
                window=f"run:{r_row['id']}",
                run_id=int(r_row["id"]),
                peak_only=bool(args.peak_only),
                by_ip=bool(args.by_ip),
            )
            payload = {"ok": True, "kind": "run", "report": rep}
            _emit(payload, lambda: _render_report_text(rep, cfg), fmt)
            return EXIT_OK

        target = args.source
        if not target:
            active = conn.execute(
                "SELECT s.name FROM runs r JOIN sources s ON s.id = r.source_id "
                "WHERE r.stop_reason = 'active' LIMIT 1"
            ).fetchone()
            if active:
                target = str(active["name"])
            else:
                latest = conn.execute(
                    "SELECT name FROM sources WHERE archived = 0 ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
                if latest:
                    target = str(latest["name"])
                else:
                    msg = "No sources found in database."
                    _emit({"ok": False, "error": msg}, lambda: msg, fmt)
                    return EXIT_ERROR

        match_kind, matched_rows = resolve_source_targets(
            conn, target, include_archived_exact=True
        )
        if match_kind == "none":
            msg = f"Source or group '{target}' not found."
            _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
            return EXIT_ERROR

        if match_kind == "group":
            rollup = compute_report_data(
                conn,
                matched_rows,
                cfg,
                tz,
                label=f"{target} (group rollup: {len(matched_rows)} nodes)",
                window=window,
                last_sec=last_sec,
                active_last_sec=active_last_sec,
                peak_only=bool(args.peak_only),
                by_ip=bool(args.by_ip),
            )
            node_reps = [
                compute_report_data(
                    conn,
                    [sr],
                    cfg,
                    tz,
                    label=str(sr["name"]),
                    window=window,
                    last_sec=last_sec,
                    active_last_sec=active_last_sec,
                    peak_only=bool(args.peak_only),
                    by_ip=False,
                )
                for sr in matched_rows
            ]
            node_reps.sort(key=_leaderboard_sort_key)
            payload = {"ok": True, "kind": "group", "report": rollup, "nodes": node_reps}
            _emit(payload, lambda: _render_report_text(rollup, cfg, node_reps=node_reps), fmt)
            return EXIT_OK

        sr = matched_rows[0]
        rep = compute_report_data(
            conn,
            [sr],
            cfg,
            tz,
            label=str(sr["name"]),
            window=window,
            last_sec=last_sec,
            active_last_sec=active_last_sec,
            peak_only=bool(args.peak_only),
            by_ip=bool(args.by_ip),
        )
        payload = {"ok": True, "kind": "source", "report": rep}
        _emit(payload, lambda: _render_report_text(rep, cfg), fmt)
        return EXIT_OK
    finally:
        conn.close()


def cmd_compare(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    paths = state_paths(state_dir)
    tz, _ = parse_timezone(cfg.get("timezone"))
    if not paths["db"].exists():
        msg = f"No monitoring database found at {paths['db']}."
        _emit({"ok": False, "error": "no_database", "message": msg}, lambda: msg, fmt)
        return EXIT_ERROR

    try:
        window, last_sec, active_last_sec = _parse_window_args(args)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)}, lambda: f"Error: {exc}", fmt)
        return EXIT_CONFLICT

    conn = connect_db_ro(paths["db"])
    try:
        selected_rows: list[sqlite3.Row] = []
        seen_ids: set[int] = set()

        if not args.sources:
            selected_rows = list(
                conn.execute("SELECT * FROM sources WHERE archived = 0 ORDER BY name ASC").fetchall()
            )
        else:
            for q in args.sources:
                kind, rows = resolve_source_targets(conn, q, include_archived_exact=True)
                if kind == "none":
                    msg = f"Source or group '{q}' not found."
                    _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
                    return EXIT_ERROR
                for r in rows:
                    rid = int(r["id"])
                    if rid not in seen_ids:
                        seen_ids.add(rid)
                        selected_rows.append(r)

        if not selected_rows:
            msg = "No sources available to compare."
            _emit({"ok": True, "leaderboard": [], "winner": None, "message": msg}, lambda: msg, fmt)
            return EXIT_OK

        reps = [
            compute_report_data(
                conn,
                [sr],
                cfg,
                tz,
                label=str(sr["name"]),
                window=window,
                last_sec=last_sec,
                active_last_sec=active_last_sec,
                peak_only=bool(args.peak_only),
            )
            for sr in selected_rows
        ]
        reps.sort(key=_leaderboard_sort_key)

        top = reps[0]
        top_g = top["grade"]
        top_st = top["stats"]
        av_s = f"{top_st['avail_all_pct']:.1f}% avail" if top_st.get("avail_all_pct") is not None else "n/a avail"
        p50_v = top_st.get("peak_p50_ms") or top_st.get("overall_p50_ms")
        p50_s = f"{p50_v:.0f}ms P50" if p50_v is not None else "n/a P50"

        if top_g["verdict"] in ("PASS", "WARNING"):
            winner_line = (
                f"Winner: {top['source']} ({top_g['verdict']}) because highest grade with "
                f"{av_s}, {p50_s}, {top['active_hours']:.1f}h active."
            )
            winner_name: str | None = top["source"]
        elif top_g["verdict"] == "PRELIMINARY" and not top_g.get("has_hard_fail"):
            winner_line = (
                f"Winner (provisional): {top['source']} (PRELIMINARY — {top_g['coverage_note']}) "
                f"because leading on {av_s}, {p50_s}; collect full coverage before committing."
            )
            winner_name = top["source"]
        else:
            winner_line = (
                f"Winner: none — all compared source(s) have FAIL indicators (least severe: {top['source']})."
            )
            winner_name = None

        caveats: list[str] = []
        for r in reps:
            if r["grade"]["is_preliminary"]:
                caveats.append(f"{r['source']}: PRELIMINARY ({r['grade']['coverage_note']})")
            if r["sleep_gaps"]:
                caveats.append(f"{r['source']}: {len(r['sleep_gaps'])} host-sleep gap(s) excluded")
            if r["drift_events"]:
                caveats.append(f"{r['source']}: {len(r['drift_events'])} exit drift event(s) detected")

        payload = {
            "ok": True,
            "window": window,
            "peak_only": bool(args.peak_only),
            "winner": winner_name,
            "winner_summary": winner_line,
            "caveats": caveats,
            "leaderboard": reps,
        }

        def _render() -> str:
            t_rows = [_format_compare_row(r, cfg) for r in reps]
            lines = [
                render_table(
                    ["SOURCE", "HRS", "PEAK", "AVAIL", "AI", "IP-STAB", "STREAM110", "IDLE65", "P50ms", "Mbps", "VERDICT"],
                    t_rows,
                    ["left", "right", "right", "right", "right", "left", "right", "right", "right", "right", "left"],
                ),
                "",
                winner_line,
            ]
            if caveats:
                lines.append("Caveats:")
                for c in caveats:
                    lines.append(f"  - {c}")
            return "\n".join(lines)

        _emit(payload, _render, fmt)
        return EXIT_OK
    finally:
        conn.close()


def _refresh_source_baseline(
    conn: sqlite3.Connection,
    source_id: int,
    now_ts: float,
) -> None:
    """Recalculate source baseline_country/asn from earliest remaining ip_check and refresh anomalies."""
    rows = conn.execute(
        "SELECT ic.id, ic.country, ic.cf_loc, ic.asn_org "
        "FROM ip_checks ic JOIN runs r ON r.id = ic.run_id "
        "WHERE r.source_id = ? AND r.excluded = 0 "
        "ORDER BY ic.ts ASC",
        (source_id,),
    ).fetchall()
    b_country: str | None = None
    b_asn: str | None = None
    for r in rows:
        c = r["country"] or r["cf_loc"]
        if c:
            b_country = c
            b_asn = r["asn_org"]
            break
    conn.execute(
        "UPDATE sources SET baseline_country = ?, baseline_asn = ?, updated_at = ? WHERE id = ?",
        (b_country, b_asn, now_ts, source_id),
    )
    for r in rows:
        c = r["country"] or r["cf_loc"]
        new_anom = _detect_shift(c, r["asn_org"], b_country, b_asn)
        conn.execute("UPDATE ip_checks SET anomaly = ? WHERE id = ?", (new_anom, r["id"]))


def _refresh_moved_ip_anomalies(
    conn: sqlite3.Connection,
    run_id: int,
    dest_source_id: int,
    now_ts: float,
) -> None:
    """Re-evaluate drift anomalies on moved ip_checks against destination baseline."""
    _refresh_source_baseline(conn, dest_source_id, now_ts)


def cmd_reassign(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    tz, _ = parse_timezone(cfg.get("timezone"))
    if bool(args.run is not None) == bool(args.since is not None):
        msg = "Specify exactly one of --run ID or --since TIMESTAMP."
        _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
        return EXIT_CONFLICT

    try:
        dest_name, _ = parse_source_name(args.to)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)}, lambda: f"Error: {exc}", fmt)
        return EXIT_CONFLICT

    paths = state_paths(state_dir)
    if not paths["db"].exists():
        msg = f"No monitoring database found at {paths['db']}."
        _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
        return EXIT_ERROR

    conn = connect_db_rw(paths["db"])
    try:
        reconcile_active_runs(state_dir, conn)
        now_ts = _now_epoch()

        # Mode 1: --run ID
        if args.run is not None:
            rid = int(args.run)
            run_row = conn.execute(
                "SELECT r.*, s.name AS source_name FROM runs r JOIN sources s ON s.id = r.source_id WHERE r.id = ?",
                (rid,),
            ).fetchone()
            if run_row is None:
                msg = f"Run #{rid} not found."
                _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
                return EXIT_ERROR
            if run_row["stop_reason"] == "active":
                msg = (
                    f"Cannot reassign active run #{rid} ({run_row['source_name']}). "
                    "Please stop or switch first."
                )
                _emit({"ok": False, "error": "active_run", "message": msg}, lambda: f"Error: {msg}", fmt)
                return EXIT_CONFLICT

            with tx_immediate(conn):
                dst_src, _ = get_or_create_source_in_tx(
                    conn, dest_name, str(run_row["proxy_redacted"]), now_ts
                )
                old_src_id = int(run_row["source_id"])
                conn.execute("UPDATE runs SET source_id = ? WHERE id = ?", (dst_src["id"], rid))
                _refresh_source_baseline(conn, old_src_id, now_ts)
                _refresh_moved_ip_anomalies(conn, rid, int(dst_src["id"]), now_ts)

            payload = {
                "ok": True,
                "mode": "run",
                "run_id": rid,
                "from_source": str(run_row["source_name"]),
                "to_source": dest_name,
            }
            _emit(
                payload,
                lambda: f"Reassigned run #{rid} from '{run_row['source_name']}' to '{dest_name}'.",
                fmt,
            )
            return EXIT_OK

        # Mode 2: --since TIMESTAMP (atomic split + reassign in single BEGIN IMMEDIATE)
        try:
            since_ts = parse_since_ts(args.since, tz, now_ts=now_ts)
        except ValueError as exc:
            _emit({"ok": False, "error": str(exc)}, lambda: f"Error: {exc}", fmt)
            return EXIT_CONFLICT

        source_filter_ids: list[int] | None = None
        if args.source:
            kind, matched = resolve_source_targets(conn, args.source, include_archived_exact=True)
            if kind == "none":
                msg = f"Source '{args.source}' not found."
                _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
                return EXIT_ERROR
            source_filter_ids = [int(r["id"]) for r in matched]

        # Refuse if an active run spans since_ts (and matches --source filter if provided)
        active_row = conn.execute(
            "SELECT r.*, s.name AS source_name FROM runs r JOIN sources s ON s.id = r.source_id "
            "WHERE r.stop_reason = 'active' LIMIT 1"
        ).fetchone()
        if active_row is not None and float(active_row["started_at"]) <= since_ts:
            if source_filter_ids is None or int(active_row["source_id"]) in source_filter_ids:
                msg = (
                    f"Cannot split/reassign while run #{active_row['id']} ({active_row['source_name']}) is active. "
                    "Please stop or switch first."
                )
                _emit({"ok": False, "error": "active_run", "message": msg}, lambda: f"Error: {msg}", fmt)
                return EXIT_CONFLICT

        with tx_immediate(conn):
            src_where = ""
            q_params: list[Any] = []
            if source_filter_ids is not None:
                ph = ",".join("?" for _ in source_filter_ids)
                src_where = f"AND r.source_id IN ({ph})"
                q_params.extend(source_filter_ids)

            # Find ONLY the single completed run whose [started_at, ended_at] spans since_ts
            spanning_runs = conn.execute(
                f"SELECT r.*, s.name AS source_name "
                f"FROM runs r JOIN sources s ON s.id = r.source_id "
                f"WHERE r.stop_reason != 'active' {src_where} "
                f"AND r.started_at <= ? "
                f"AND COALESCE(r.ended_at, r.last_heartbeat_at) >= ? "
                f"ORDER BY CASE WHEN r.kind = 'daemon' THEN 0 ELSE 1 END, r.started_at DESC",
                tuple(q_params + [since_ts, since_ts]),
            ).fetchall()

            if not spanning_runs:
                raise LookupError(
                    f"No run spans {format_local_ts(since_ts, tz)}; use --run to reassign a specific run."
                )

            daemon_spanning = [r for r in spanning_runs if r["kind"] == "daemon"]
            if len(daemon_spanning) > 1:
                raise RuntimeError(
                    f"Multiple daemon runs span {format_local_ts(since_ts, tz)}; specify --source or use --run."
                )
            r = daemon_spanning[0] if daemon_spanning else spanning_runs[0]

            proxy_for_dest = str(r["proxy_redacted"])
            dst_src, _ = get_or_create_source_in_tx(conn, dest_name, proxy_for_dest, now_ts)
            dst_id = int(dst_src["id"])

            split_runs: list[dict[str, Any]] = []
            reassigned_whole: list[int] = []

            rid = int(r["id"])
            r_start = float(r["started_at"])
            r_end = float(r["ended_at"] if r["ended_at"] is not None else r["last_heartbeat_at"])

            if since_ts == r_start:
                # Boundary equals run start -> reassign this whole single run cleanly
                old_src_id = int(r["source_id"])
                conn.execute("UPDATE runs SET source_id = ? WHERE id = ?", (dst_id, rid))
                _refresh_source_baseline(conn, old_src_id, now_ts)
                _refresh_moved_ip_anomalies(conn, rid, dst_id, now_ts)
                reassigned_whole.append(rid)
            else:
                # Split ONLY this single run into R_old (< since_ts) and R_new (>= since_ts)
                moved_tick_rows = conn.execute(
                    "SELECT id FROM ticks WHERE run_id = ? AND ts >= ? ORDER BY seq_in_run ASC, ts ASC",
                    (rid, since_ts),
                ).fetchall()
                moved_tick_ids = [int(t["id"]) for t in moved_tick_rows]

                cur_new = conn.execute(
                    "INSERT INTO runs("
                    "source_id, kind, proxy_redacted, started_at, last_heartbeat_at, ended_at, "
                    "stop_reason, tick_interval_sec, pid, pid_create_time, split_from_run_id, excluded"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        dst_id,
                        r["kind"],
                        r["proxy_redacted"],
                        since_ts,
                        r["last_heartbeat_at"],
                        r_end,
                        r["stop_reason"],
                        r["tick_interval_sec"],
                        r["pid"],
                        r["pid_create_time"],
                        rid,
                        r["excluded"],
                    ),
                )
                new_rid = int(cur_new.lastrowid)

                # Cap original run
                prev_hb = conn.execute(
                    "SELECT MAX(ts) FROM ("
                    "SELECT ts FROM ticks WHERE run_id = ? AND ts < ? "
                    "UNION ALL SELECT ts FROM ip_checks WHERE run_id = ? AND ts < ? "
                    "UNION ALL SELECT ts FROM probes WHERE run_id = ? AND ts < ?"
                    ")",
                    (rid, since_ts, rid, since_ts, rid, since_ts),
                ).fetchone()[0]
                old_hb = float(prev_hb) if prev_hb is not None else min(float(r["last_heartbeat_at"]), since_ts)
                conn.execute(
                    "UPDATE runs SET ended_at = ?, last_heartbeat_at = ? WHERE id = ?",
                    (since_ts, old_hb, rid),
                )

                # Move ticks >= since_ts and renumber seq_in_run cleanly (tick 1 sleep_gap_sec=0)
                moved_counts = {"ticks": 0, "probes": 0, "ip_checks": 0, "stream_tests": 0, "speed_tests": 0}
                if moved_tick_ids:
                    tph = ",".join("?" for _ in moved_tick_ids)
                    conn.execute(
                        f"UPDATE ticks SET run_id = ? WHERE id IN ({tph})",
                        tuple([new_rid] + moved_tick_ids),
                    )
                    for idx, tid in enumerate(moved_tick_ids, start=1):
                        if idx == 1:
                            conn.execute(
                                "UPDATE ticks SET seq_in_run = 1, sleep_gap_sec = 0 WHERE id = ?",
                                (tid,),
                            )
                        else:
                            conn.execute(
                                "UPDATE ticks SET seq_in_run = ? WHERE id = ?",
                                (idx, tid),
                            )
                    moved_counts["ticks"] = len(moved_tick_ids)

                    # Keep probe->tick_id FK consistent: move all probes attached to moved ticks
                    p_cur = conn.execute(
                        f"UPDATE probes SET run_id = ? WHERE tick_id IN ({tph})",
                        tuple([new_rid] + moved_tick_ids),
                    )
                    moved_counts["probes"] += p_cur.rowcount

                # Move any standalone probes (tick_id IS NULL) >= since_ts
                p_free = conn.execute(
                    "UPDATE probes SET run_id = ? WHERE run_id = ? AND tick_id IS NULL AND ts >= ?",
                    (new_rid, rid, since_ts),
                )
                moved_counts["probes"] += p_free.rowcount

                for tbl in ("ip_checks", "stream_tests", "speed_tests"):
                    c = conn.execute(
                        f"UPDATE {tbl} SET run_id = ? WHERE run_id = ? AND ts >= ?",
                        (new_rid, rid, since_ts),
                    )
                    moved_counts[tbl] = c.rowcount

                _refresh_source_baseline(conn, int(r["source_id"]), now_ts)
                _refresh_moved_ip_anomalies(conn, new_rid, dst_id, now_ts)
                split_runs.append(
                    {
                        "from_run_id": rid,
                        "new_run_id": new_rid,
                        "from_source": str(r["source_name"]),
                        "to_source": dest_name,
                        "moved": moved_counts,
                    }
                )

        payload = {
            "ok": True,
            "mode": "since",
            "since_ts": since_ts,
            "since_local": format_local_ts(since_ts, tz),
            "to_source": dest_name,
            "split_runs": split_runs,
            "reassigned_runs": reassigned_whole,
        }

        def _render() -> str:
            lines = [f"Reassigned traffic since {format_local_ts(since_ts, tz)} → '{dest_name}':"]
            for sr in split_runs:
                m = sr["moved"]
                lines.append(
                    f"  - Split run #{sr['from_run_id']} ({sr['from_source']}) → new run #{sr['new_run_id']} "
                    f"(moved ticks={m['ticks']}, probes={m['probes']}, ip={m['ip_checks']}, "
                    f"stream={m['stream_tests']}, speed={m['speed_tests']})"
                )
            if reassigned_whole:
                lines.append(
                    "  - Reassigned full run(s): " + ", ".join(f"#{i}" for i in reassigned_whole)
                )
            return "\n".join(lines)

        _emit(payload, _render, fmt)
        return EXIT_OK
    except RuntimeError as exc:
        _emit({"ok": False, "error": str(exc)}, lambda: f"Error: {exc}", fmt)
        return EXIT_CONFLICT
    except LookupError as exc:
        _emit({"ok": False, "error": str(exc)}, lambda: f"Error: {exc}", fmt)
        return EXIT_ERROR
    finally:
        conn.close()


def cmd_prune(args: argparse.Namespace, state_dir: Path, _cfg: dict[str, Any], fmt: str) -> int:
    paths = state_paths(state_dir)
    if not paths["db"].exists():
        msg = f"No monitoring database found at {paths['db']}."
        _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
        return EXIT_ERROR

    rid = int(args.run)
    conn = connect_db_rw(paths["db"])
    try:
        reconcile_active_runs(state_dir, conn)
        run_row = conn.execute(
            "SELECT r.*, s.name AS source_name FROM runs r JOIN sources s ON s.id = r.source_id WHERE r.id = ?",
            (rid,),
        ).fetchone()
        if run_row is None:
            msg = f"Run #{rid} not found."
            _emit({"ok": False, "error": msg}, lambda: f"Error: {msg}", fmt)
            return EXIT_ERROR
        if run_row["stop_reason"] == "active":
            msg = f"Cannot prune active run #{rid} ({run_row['source_name']}). Stop or switch first."
            _emit({"ok": False, "error": "active_run", "message": msg}, lambda: f"Error: {msg}", fmt)
            return EXIT_CONFLICT

        with tx_immediate(conn):
            if args.purge:
                conn.execute("DELETE FROM runs WHERE id = ?", (rid,))
                action = "purged"
            else:
                conn.execute("UPDATE runs SET excluded = 1 WHERE id = ?", (rid,))
                action = "excluded"

        payload = {
            "ok": True,
            "run_id": rid,
            "source": str(run_row["source_name"]),
            "action": action,
        }
        _emit(
            payload,
            lambda: f"Run #{rid} ({run_row['source_name']}) {action}.",
            fmt,
        )
        return EXIT_OK
    finally:
        conn.close()


def cmd_config(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any], fmt: str) -> int:
    paths = state_paths(state_dir)
    cfg_path = paths["config"]

    if args.config_action == "init":
        if cfg_path.exists() and not args.force:
            msg = f"Config already exists at {cfg_path} (use --force to overwrite)."
            _emit({"ok": True, "created": False, "path": str(cfg_path), "message": msg}, lambda: msg, fmt)
            return EXIT_OK
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json_dumps_utf8(DEFAULT_CONFIG) + "\n", encoding="utf-8")
        payload = {"ok": True, "created": True, "path": str(cfg_path)}
        _emit(payload, lambda: f"Created default config at {cfg_path}", fmt)
        return EXIT_OK

    # config show (always redact proxy_url!)
    redacted_cfg = dict(cfg)
    redacted_cfg["proxy_url"] = redact_proxy(str(cfg.get("proxy_url") or ""))
    payload = {
        "ok": True,
        "path": str(cfg_path),
        "exists": cfg_path.exists(),
        "config": redacted_cfg,
    }
    _emit(
        payload,
        lambda: f"Config ({cfg_path}, exists={cfg_path.exists()}):\n{json_dumps_utf8(redacted_cfg)}",
        fmt,
    )
    return EXIT_OK


def cmd_doctor(
    _args: argparse.Namespace,
    state_dir: Path,
    cfg: dict[str, Any],
    unknown_keys: list[str],
    fmt: str,
) -> int:
    paths = state_paths(state_dir)
    checks: list[dict[str, Any]] = []
    warnings: list[str] = []
    ok_all = True

    # 1. Python version
    checks.append(
        {"name": "python", "ok": True, "detail": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"}
    )

    # 2. curl binary
    curl_bin = resolve_curl_bin()
    if curl_bin:
        checks.append({"name": "curl", "ok": True, "detail": curl_bin})
    else:
        ok_all = False
        checks.append({"name": "curl", "ok": False, "detail": "curl.exe / curl not found in PATH"})

    # 3. Timezone & peak window validation
    try:
        _, tz_label = parse_timezone(cfg.get("timezone"))
        parse_peak_window(str(cfg.get("peak_window")))
        checks.append(
            {"name": "timezone_peak", "ok": True, "detail": f"{tz_label} / peak {cfg.get('peak_window')}"}
        )
    except ValueError as exc:
        ok_all = False
        checks.append({"name": "timezone_peak", "ok": False, "detail": str(exc)})

    # 4. Unknown config keys -> warn (never crash)
    if unknown_keys:
        w = f"Unknown config.json key(s) ignored: {', '.join(unknown_keys)}"
        warnings.append(w)
        checks.append({"name": "config_keys", "ok": True, "detail": f"WARN: {w}"})
    else:
        checks.append({"name": "config_keys", "ok": True, "detail": "All config keys recognized"})

    # 5. Proxy TCP reachability
    proxy_url = str(cfg.get("proxy_url") or "")
    tcp_ok, tcp_msg = check_proxy_tcp(proxy_url)
    if not tcp_ok:
        warnings.append(f"Proxy unreachable: {tcp_msg}")
    checks.append(
        {"name": "proxy_tcp", "ok": tcp_ok, "detail": f"{redact_proxy(proxy_url)} ({tcp_msg})"}
    )

    # 6. SQLite WAL integrity & crash reconciliation
    reconciled: list[dict[str, Any]] = []
    if paths["db"].exists():
        try:
            reconciled = reconcile_active_runs(state_dir)
            conn = connect_db_ro(paths["db"])
            try:
                jm = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                ic = conn.execute("PRAGMA quick_check;").fetchone()[0]
            finally:
                conn.close()
            db_ok = str(ic).lower() == "ok"
            if not db_ok:
                ok_all = False
            checks.append(
                {"name": "sqlite_wal", "ok": db_ok, "detail": f"journal_mode={jm}, quick_check={ic}"}
            )
            if reconciled:
                warnings.append(f"Reconciled {len(reconciled)} crashed active run(s)")
        except Exception as exc:
            ok_all = False
            checks.append({"name": "sqlite_wal", "ok": False, "detail": str(exc)})
    else:
        checks.append(
            {"name": "sqlite_wal", "ok": True, "detail": f"Not initialized yet ({paths['db']})"}
        )

    payload = {
        "ok": ok_all,
        "state_dir": str(state_dir),
        "checks": checks,
        "warnings": warnings,
        "reconciled_crashed": reconciled,
    }

    def _render() -> str:
        rows = [[c["name"], "OK" if c["ok"] else "FAIL", c["detail"]] for c in checks]
        lines = [
            f"Proxy Monitor Doctor (state_dir={state_dir})",
            "",
            render_table(["CHECK", "STATUS", "DETAIL"], rows),
        ]
        if warnings:
            lines.append("")
            lines.append("Warnings:")
            for w in warnings:
                lines.append(f"  - {w}")
        return "\n".join(lines)

    _emit(payload, _render, fmt)
    return EXIT_OK if ok_all else EXIT_ERROR


def cmd_internal_daemon(args: argparse.Namespace, state_dir: Path, cfg: dict[str, Any]) -> int:
    eff_cfg = dict(cfg)
    if args.speed_hours is not None:
        eff_cfg["speed_hours"] = parse_speed_hours_arg(args.speed_hours)
    proxy_url = os.environ.pop(RUNTIME_PROXY_ENV, None) or eff_cfg.get("proxy_url") or DEFAULT_CONFIG["proxy_url"]
    return _run_daemon_core(state_dir, args.source, str(proxy_url), eff_cfg, fresh=bool(args.fresh))


# ---------------------------------------------------------------------------
# Argument Parser & Entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--state-dir",
        default=argparse.SUPPRESS,
        help="Override state directory (default: ~/.proxy-monitor)",
    )
    common.add_argument(
        "--format",
        choices=("text", "json"),
        default=argparse.SUPPRESS,
        help="Output format (text or json)",
    )
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Shortcut for --format json",
    )

    parser = argparse.ArgumentParser(
        prog="proxy_monitor.py",
        description="Proxy quality & AI-coding readiness monitor (SQLite WAL, zero-dep stdlib).",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Override state directory (default: ~/.proxy-monitor)",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format: text (default) or json",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Shortcut for --format json",
    )

    sub = parser.add_subparsers(
        dest="command",
        required=True,
        metavar="{check,start,switch,resume,stop,status,sources,runs,report,compare,reassign,prune,config,doctor}",
    )

    # check
    p_check = sub.add_parser("check", parents=[common], help="Run an immediate check on the proxy")
    p_check.add_argument("--quick", action="store_true", help="Skip 110s stream, 65s idle, and 10 MiB speed tests")
    p_check.add_argument("--proxy", default=None, help="Override proxy URL")
    p_check.add_argument("--source", default=None, help="Source label (required with --save)")
    p_check.add_argument("--save", action="store_true", help="Save check result to SQLite DB")

    # start
    p_start = sub.add_parser("start", parents=[common], help="Start (or auto-resume) continuous monitoring for a source")
    p_start.add_argument("source", help="Source name (e.g. ele/美高专3)")
    p_start.add_argument("--fresh", action="store_true", help="Archive existing data for this source and start clean")
    p_start.add_argument("--foreground", action="store_true", help="Run daemon in foreground instead of detaching")
    p_start.add_argument("--proxy", default=None, help="Override proxy URL")
    p_start.add_argument("--speed-hours", default=None, help="Comma-separated local hours for 10 MiB speed tests (e.g. 10,15,21 or '')")

    # switch
    p_switch = sub.add_parser("switch", parents=[common], help="Atomically stop current source and start target source")
    p_switch.add_argument("source", help="Target source name")
    p_switch.add_argument("--proxy", default=None, help="Override proxy URL")
    p_switch.add_argument("--speed-hours", default=None, help="Override scheduled speed test hours")
    p_switch.add_argument("--timeout", type=float, default=15.0, help="Graceful stop timeout in seconds")

    # resume
    p_resume = sub.add_parser("resume", parents=[common], help="Resume a stopped/switched source (default: most recent)")
    p_resume.add_argument("source", nargs="?", default=None, help="Source name to resume (omit for last stopped/switched)")
    p_resume.add_argument("--proxy", default=None, help="Override proxy URL")
    p_resume.add_argument("--speed-hours", default=None, help="Override scheduled speed test hours")

    # stop
    p_stop = sub.add_parser("stop", parents=[common], help="Gracefully stop the background monitoring daemon")
    p_stop.add_argument("--timeout", type=float, default=15.0, help="Graceful stop timeout in seconds before OS terminate")

    # status
    sub.add_parser("status", parents=[common], help="Show live daemon state, exit IP, drift warnings, and DB counts")

    # sources
    p_sources = sub.add_parser("sources", parents=[common], help="List tracked sources with active hours, peak coverage, and verdicts")
    p_sources.add_argument("--all", action="store_true", help="Include archived sources")

    # runs
    p_runs = sub.add_parser("runs", parents=[common], help="List run segments with timestamps, stop reasons, and drift flags")
    p_runs.add_argument("--source", default=None, help="Filter by source name or group prefix")
    p_runs.add_argument("--limit", type=int, default=20, help="Maximum runs to display (default: 20)")

    # report
    p_report = sub.add_parser("report", parents=[common], help="Read-only quality report & grading for a source, group, or run")
    p_report.add_argument("source", nargs="?", default=None, help="Source name or group prefix (default: active/latest)")
    win_grp = p_report.add_mutually_exclusive_group()
    win_grp.add_argument("--all", action="store_true", help="All accumulated active runs (default)")
    win_grp.add_argument("--last", default=None, help="Calendar time window, e.g. 24h, 6h, 7d")
    win_grp.add_argument("--active-last", default=None, help="Most recent active duration across runs, e.g. 24h")
    win_grp.add_argument("--run", type=int, default=None, help="Report on a single run ID")
    p_report.add_argument("--peak-only", action="store_true", help="Restrict statistics to peak window ticks/tests only")
    p_report.add_argument("--by-ip", action="store_true", help="Include per-exit-IP breakdown")

    # compare
    p_cmp = sub.add_parser("compare", parents=[common], help="Compare sources or a group's nodes side-by-side")
    p_cmp.add_argument("sources", nargs="*", help="Source names or a group prefix (empty = all active sources)")
    cmp_win = p_cmp.add_mutually_exclusive_group()
    cmp_win.add_argument("--all", action="store_true", help="All accumulated active runs (default)")
    cmp_win.add_argument("--last", default=None, help="Calendar window, e.g. 24h")
    cmp_win.add_argument("--active-last", default=None, help="Most recent active duration, e.g. 24h")
    p_cmp.add_argument("--peak-only", action="store_true", help="Compare peak window only")

    # reassign
    p_reas = sub.add_parser("reassign", parents=[common], help="Reassign a run or split a run from --since to another source")
    reas_grp = p_reas.add_mutually_exclusive_group(required=True)
    reas_grp.add_argument("--run", type=int, default=None, help="Whole run ID to reassign")
    reas_grp.add_argument("--since", default=None, help="Split and reassign rows at/after this local or ISO timestamp")
    p_reas.add_argument("--to", required=True, help="Destination source name")
    p_reas.add_argument("--source", default=None, help="Optional source filter when using --since")

    # prune
    p_prune = sub.add_parser("prune", parents=[common], help="Exclude (or --purge hard-delete) a run from statistics")
    p_prune.add_argument("--run", type=int, required=True, help="Run ID to prune")
    p_prune.add_argument("--purge", action="store_true", help="Hard-delete the run and its child rows permanently")

    # config
    p_cfg = sub.add_parser("config", parents=[common], help="Initialize or inspect redacted config.json")
    p_cfg.add_argument("config_action", choices=("init", "show"), help="init or show")
    p_cfg.add_argument("--force", action="store_true", help="Overwrite existing config.json (for init)")

    # doctor
    sub.add_parser("doctor", parents=[common], help="Verify curl, proxy TCP reachability, config keys, and SQLite WAL integrity")

    # internal hidden daemon subcommand
    p_daemon = sub.add_parser("_daemon", parents=[common])
    p_daemon.add_argument("source")
    p_daemon.add_argument("--fresh", action="store_true")
    p_daemon.add_argument("--speed-hours", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_CONFLICT
        return code

    fmt = "json" if getattr(args, "json", False) else getattr(args, "format", "text")
    state_dir = get_state_dir(getattr(args, "state_dir", None))

    try:
        cfg, unknown_keys = load_config(state_dir)
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, lambda: f"Config error: {exc}", fmt)
        return EXIT_ERROR

    cmd = args.command
    try:
        if cmd == "check":
            return cmd_check(args, state_dir, cfg, fmt)
        if cmd == "start":
            return cmd_start(args, state_dir, cfg, fmt)
        if cmd == "switch":
            return cmd_switch(args, state_dir, cfg, fmt)
        if cmd == "resume":
            return cmd_resume(args, state_dir, cfg, fmt)
        if cmd == "stop":
            return cmd_stop(args, state_dir, cfg, fmt)
        if cmd == "status":
            return cmd_status(args, state_dir, cfg, fmt)
        if cmd == "sources":
            return cmd_sources(args, state_dir, cfg, fmt)
        if cmd == "runs":
            return cmd_runs(args, state_dir, cfg, fmt)
        if cmd == "report":
            return cmd_report(args, state_dir, cfg, fmt)
        if cmd == "compare":
            return cmd_compare(args, state_dir, cfg, fmt)
        if cmd == "reassign":
            return cmd_reassign(args, state_dir, cfg, fmt)
        if cmd == "prune":
            return cmd_prune(args, state_dir, cfg, fmt)
        if cmd == "config":
            return cmd_config(args, state_dir, cfg, fmt)
        if cmd == "doctor":
            return cmd_doctor(args, state_dir, cfg, unknown_keys, fmt)
        if cmd == "_daemon":
            return cmd_internal_daemon(args, state_dir, cfg)
    except Exception as exc:
        safe_err = _redact_text_creds(f"{type(exc).__name__}: {exc}")
        _emit({"ok": False, "error": safe_err}, lambda: f"Error: {safe_err}", fmt)
        return EXIT_ERROR

    return EXIT_CONFLICT


if __name__ == "__main__":
    sys.exit(main())
