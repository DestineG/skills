from __future__ import annotations

from dataclasses import asdict, dataclass, field
import html
import os
from pathlib import Path
import re
import subprocess
import tempfile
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
    compress_audio: bool = True
    audio_bitrate: str = "24k"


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
    subtitle_source: str | None = None
    audio_path: str | None = None
    audio_size_bytes: int | None = None
    audio_original_size_bytes: int | None = None
    audio_compressed: bool = False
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

    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("WEBVTT") or stripped.startswith("Kind:") or stripped.startswith("Language:"):
            continue
        if stripped.isdigit() and i + 1 < len(lines) and _TS_RE.match(lines[i + 1].lstrip()):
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


def is_bilibili_url(url: str) -> bool:
    lower = url.lower().strip()
    return any(host in lower for host in ("bilibili.com", "b23.tv", "bili2233.cn", "b22.top"))


def normalize_lang(code: str) -> str:
    return code.strip().lower().replace("_", "-")


def pick_preferred_lang(available: list[str], preferred: list[str]) -> str | None:
    """Pick the best language code from `available` matching `preferred` (exact then prefix)."""
    if not available:
        return None

    norm_map: list[tuple[str, str]] = [(code, normalize_lang(code)) for code in available if code]

    # 1. Exact normalized matches in preference order
    for pref in preferred:
        pref_norm = normalize_lang(pref)
        if not pref_norm:
            continue
        for orig, norm in norm_map:
            if norm == pref_norm:
                return orig

    # 2. Prefix / primary-subtag matches (e.g. "en" -> "en-US", "zh-Hans" -> "zh-CN"/"zh")
    for pref in preferred:
        pref_norm = normalize_lang(pref)
        if not pref_norm:
            continue
        pref_primary = pref_norm.split("-", 1)[0]
        for orig, norm in norm_map:
            cand_primary = norm.split("-", 1)[0]
            if norm.startswith(pref_norm + "-") or pref_norm.startswith(norm + "-") or cand_primary == pref_primary:
                return orig

    return None


def compress_audio_to_speech_mp3(
    audio_path: Path,
    bitrate: str = "24k",
    sample_rate: int = 16000,
) -> tuple[Path, int, int, bool, list[str]]:
    """Transcode audio to 16kHz mono low-bitrate MP3 without trimming silence (preserves timestamps)."""
    warnings: list[str] = []
    orig_size = audio_path.stat().st_size
    final_out = audio_path.with_name("audio.mp3")

    try:
        import imageio_ffmpeg

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        warnings.append(f"imageio-ffmpeg unavailable, keeping original audio: {exc}")
        return audio_path, orig_size, orig_size, False, warnings

    cmd = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(audio_path),
        "-vn",
        "-ar",
        str(sample_rate),
        "-ac",
        "1",
        "-b:a",
        bitrate,
        "-f",
        "mp3",
    ]

    tmp_out = None
    try:
        # Close the temporary file before ffmpeg opens it on Windows.
        with tempfile.NamedTemporaryFile(dir=audio_path.parent, suffix=".mp3", delete=False) as tmp:
            tmp_out = Path(tmp.name)
        proc = subprocess.run([*cmd, str(tmp_out)], capture_output=True, text=True, check=False)
        if proc.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size == 0:
            err_msg = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            raise RuntimeError(err_msg)

        new_size = tmp_out.stat().st_size
        os.replace(tmp_out, final_out)
        tmp_out = None
    except Exception as exc:
        warnings.append(f"Audio compression failed, keeping original audio: {exc}")
        return audio_path, orig_size, orig_size, False, warnings
    finally:
        if tmp_out is not None:
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError as exc:
                warnings.append(f"Could not remove temporary audio {tmp_out}: {exc}")

    if audio_path != final_out:
        try:
            audio_path.unlink(missing_ok=True)
        except OSError as exc:
            warnings.append(f"Could not remove original audio {audio_path}: {exc}")
    return final_out, orig_size, new_size, True, warnings
