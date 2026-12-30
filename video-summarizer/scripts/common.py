from __future__ import annotations

from collections.abc import Iterator
import contextlib
from dataclasses import asdict, dataclass, field
import html
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Literal
from uuid import uuid4

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class UnavailablePageError(RuntimeError):
    """Raised when a requested multi-part video page is invalid or unavailable."""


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


_TS_LINE_RE = re.compile(
    r"^(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*"
    r"(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})"
    r"(?:[ \t]+(?:[A-Za-z][A-Za-z0-9_-]*:[^\s]+(?:[ \t]+[A-Za-z][A-Za-z0-9_-]*:[^\s]+)*))?$"
)
_TAG_RE = re.compile(r"<[^>]+>")


def _parse_cue_timing_line(stripped: str) -> str | None:
    if stripped.count("-->") != 1:
        return None
    m = _TS_LINE_RE.fullmatch(stripped)
    if not m:
        return None
    start_h = int(m.group(1) or 0)
    start_m = int(m.group(2))
    start_s = int(m.group(3))
    start_ms = int(m.group(4))
    end_h = int(m.group(5) or 0)
    end_m = int(m.group(6))
    end_s = int(m.group(7))
    end_ms = int(m.group(8))
    if start_m >= 60 or start_s >= 60 or end_m >= 60 or end_s >= 60:
        return None
    start_total_ms = ((start_h * 3600 + start_m * 60 + start_s) * 1000) + start_ms
    end_total_ms = ((end_h * 3600 + end_m * 60 + end_s) * 1000) + end_ms
    if end_total_ms < start_total_ms:
        return None
    return format_ts(start_h * 3600 + start_m * 60 + start_s)


def clean_vtt_or_srt(raw_text: str) -> str:
    """Convert VTT/SRT subtitle content into clean deduplicated [MM:SS] lines."""
    lines = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    current_ts: str | None = None
    in_ignored_block = False
    last_text = ""

    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            current_ts = None
            in_ignored_block = False
            continue
        if in_ignored_block:
            continue
        if current_ts is None:
            if (
                stripped.startswith("WEBVTT")
                or stripped.startswith("Kind:")
                or stripped.startswith("Language:")
            ):
                continue
            if stripped in ("NOTE", "STYLE", "REGION") or stripped.startswith(
                ("NOTE ", "NOTE\t", "NOTE:", "STYLE ", "STYLE\t", "REGION ", "REGION\t")
            ):
                in_ignored_block = True
                continue
        if stripped.isdigit() and i + 1 < len(lines) and "-->" in lines[i + 1]:
            current_ts = None
            continue

        cue_ts = _parse_cue_timing_line(stripped)
        if cue_ts is not None:
            current_ts = cue_ts
            continue

        if "-->" in stripped:
            current_ts = None
            continue

        if current_ts is None:
            continue

        cleaned = html.unescape(_TAG_RE.sub("", stripped)).strip()
        if not cleaned or cleaned == last_text:
            continue
        out.append(f"[{current_ts}] {cleaned}")
        last_text = cleaned

    return "\n".join(out)


def build_ytdlp_outtmpl(out_dir: Path, filename_template: str) -> str:
    """Build a yt-dlp output template under out_dir without template or env-var injection."""
    resolved = str(out_dir.resolve())
    # Encode '%' first to '%%', then '$' to an even-'%' yt-dlp placeholder pair so
    # ntpath.expandvars() preserves '%' pair parity regardless of '$' and '%VAR%' ordering.
    escaped = resolved.replace("%", "%%").replace(
        "$", "%(__ytdlp_literal_dollar__|$)s%(__ytdlp_noop__|)s"
    )
    return os.path.join(escaped, filename_template)


def _is_safe_cookie_dir(path: Path) -> bool:
    resolved_str = str(path)
    return (
        "$" not in resolved_str
        and "%" not in resolved_str
        and not resolved_str.startswith("~")
    )


def _cookie_fallback_temp_dirs() -> list[Path]:
    raw_candidates: list[str] = []
    try:
        raw_candidates.append(tempfile.gettempdir())
    except Exception:
        pass
    if os.name == "nt":
        user_temp = os.path.expanduser(r"~\AppData\Local\Temp")
        if user_temp and not user_temp.startswith("~"):
            raw_candidates.append(user_temp)
        sys_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR")
        if sys_root:
            raw_candidates.append(os.path.join(sys_root, "Temp"))
        sys_drive = os.environ.get("SYSTEMDRIVE") or (
            os.path.splitdrive(sys_root)[0] if sys_root else ""
        )
        if sys_drive:
            drive_root = sys_drive.rstrip("\\/") + os.sep
            raw_candidates.extend(
                [os.path.join(drive_root, "temp"), os.path.join(drive_root, "tmp")]
            )
        raw_candidates.extend([os.sep + "temp", os.sep + "tmp"])
    else:
        raw_candidates.extend(["/tmp", "/var/tmp", "/usr/tmp"])
    home_dir = os.path.expanduser("~")
    if home_dir and not home_dir.startswith("~"):
        raw_candidates.append(home_dir)

    dirs: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_candidates:
        if not raw:
            continue
        try:
            resolved = Path(raw).resolve()
        except (OSError, ValueError):
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        dirs.append(resolved)
    return dirs


def _write_temp_cookie_file(directory: Path, data: bytes) -> Path:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=str(directory),
            prefix="cookies_tmp_",
            suffix=".txt",
            mode="wb",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
        return tmp_path
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


@contextlib.contextmanager
def isolated_cookiefile(cookies_path: str | None, out_dir: Path) -> Iterator[str | None]:
    """Copy caller cookies into an isolated temp file so yt-dlp never writes back to the original."""
    if not cookies_path:
        yield None
        return

    src = Path(cookies_path)
    data = src.read_bytes()
    resolved_out = out_dir.resolve()
    resolved_out.mkdir(parents=True, exist_ok=True)

    tmp_cookie: Path | None = None
    try:
        if _is_safe_cookie_dir(resolved_out):
            tmp_cookie = _write_temp_cookie_file(resolved_out, data)
        else:
            for cand in _cookie_fallback_temp_dirs():
                if not _is_safe_cookie_dir(cand) or not cand.is_dir():
                    continue
                try:
                    tmp_cookie = _write_temp_cookie_file(cand, data)
                    break
                except OSError:
                    continue
            if tmp_cookie is None:
                raise RuntimeError(
                    "Could not create isolated cookiefile: no writable temp directory "
                    "without '$' or '%' is available"
                )
        yield str(tmp_cookie)
    finally:
        if tmp_cookie is not None:
            try:
                tmp_cookie.unlink(missing_ok=True)
            except OSError:
                pass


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
    if audio_path.stem.startswith("audio_dl_"):
        final_out = audio_path.with_suffix(".mp3")
        if final_out != audio_path and final_out.exists():
            final_out = audio_path.with_name(f"{audio_path.stem}_{uuid4().hex[:4]}.mp3")
    else:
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
