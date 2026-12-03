from __future__ import annotations

from dataclasses import asdict, dataclass, field
import html
import re
from typing import Literal

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class FetchOptions:
    out_dir: str
    force_audio: bool = False
    cookies: str | None = None
    cookies_from_browser: str | None = None
    proxy: str | None = None
    lang: list[str] = field(default_factory=lambda: ["zh-Hans", "zh-CN", "zh", "en"])


@dataclass
class FetchResult:
    site: str
    url: str
    title: str
    author: str
    duration_sec: int
    description: str
    content_type: Literal["subtitle", "audio"]
    subtitle_path: str | None = None
    audio_path: str | None = None
    audio_size_bytes: int | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def default_headers(referer: str | None = None) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT}
    if referer:
        headers["Referer"] = referer
    return headers


def format_ts(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def clean_bilibili_subtitle_json(data: dict) -> str:
    lines: list[str] = []
    for item in data.get("body", []):
        text = str(item.get("content", "")).strip()
        if not text:
            continue
        ts = format_ts(float(item.get("from", 0.0)))
        lines.append(f"[{ts}] {text}")
    return "\n".join(lines)


_TS_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})"
)
_TAG_RE = re.compile(r"<[^>]+>")


def clean_vtt_or_srt(raw_text: str) -> str:
    """Convert VTT/SRT subtitle content into clean deduplicated [MM:SS] lines."""
    lines = raw_text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    current_ts: str | None = None
    last_text = ""

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("WEBVTT") or stripped.startswith("Kind:") or stripped.startswith("Language:"):
            continue
        if stripped.isdigit():
            continue

        m = _TS_RE.search(stripped)
        if m:
            h = int(m.group(1) or 0)
            mi = int(m.group(2))
            s = int(m.group(3))
            current_ts = format_ts(h * 3600 + mi * 60 + s)
            continue

        cleaned = html.unescape(_TAG_RE.sub("", stripped)).strip()
        if not cleaned or cleaned == last_text:
            continue
        if current_ts:
            out.append(f"[{current_ts}] {cleaned}")
        else:
            out.append(cleaned)
        last_text = cleaned

    return "\n".join(out)
