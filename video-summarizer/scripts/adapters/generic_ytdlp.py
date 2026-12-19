from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import yt_dlp

from adapters.base import BaseAdapter
from common import FetchOptions, FetchResult, clean_vtt_or_srt, is_bilibili_url


class GenericYtDlpAdapter(BaseAdapter):
    name = "generic"

    def can_handle(self, url: str) -> bool:
        return True

    def _base_ydl_opts(self, opts: FetchOptions, url: str = "") -> dict:
        ydl_opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
        }
        if opts.cookies:
            ydl_opts["cookiefile"] = opts.cookies
        if opts.cookies_from_browser:
            ydl_opts["cookiesfrombrowser"] = (opts.cookies_from_browser,)
        if opts.proxy is not None:
            ydl_opts["proxy"] = opts.proxy
        elif is_bilibili_url(url):
            # Explicitly disable env proxy for domestic Bilibili fallback requests.
            ydl_opts["proxy"] = ""
        return ydl_opts

    def fetch(self, url: str, opts: FetchOptions) -> FetchResult:
        out_dir = Path(opts.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        warnings: list[str] = []

        # 1. Try subtitles if not --force-audio
        if not opts.force_audio:
            # Only read and remove files created by this probe.
            prefix = f"sub-{uuid4().hex}"

            def subtitle_files() -> list[Path]:
                return sorted([*out_dir.glob(f"{prefix}*.vtt"), *out_dir.glob(f"{prefix}*.srt")])

            sub_opts = self._base_ydl_opts(opts, url)
            sub_opts.update(
                {
                    "skip_download": True,
                    "writesubtitles": True,
                    "writeautomaticsub": True,
                    "subtitleslangs": opts.lang,
                    "outtmpl": str(out_dir / f"{prefix}.%(ext)s"),
                }
            )
            try:
                with yt_dlp.YoutubeDL(sub_opts) as ydl:
                    info = ydl.extract_info(url, download=True) or {}
                sub_files = subtitle_files()
                if sub_files:
                    raw = sub_files[0].read_text(encoding="utf-8", errors="replace")
                    cleaned = clean_vtt_or_srt(raw)
                    if cleaned.strip():
                        sub_path = out_dir / "subtitle.txt"
                        sub_path.write_text(cleaned, encoding="utf-8")
                        return FetchResult(
                            site=str(info.get("extractor_key") or self.name).lower(),
                            url=url,
                            title=str(info.get("title") or "").strip(),
                            author=str(info.get("uploader") or info.get("channel") or "").strip(),
                            duration_sec=int(info.get("duration") or 0),
                            description=str(info.get("description") or "").strip(),
                            content_type="subtitle",
                            subtitle_path=str(sub_path),
                            subtitle_source="generic_ytdlp",
                            warnings=warnings,
                        )
            except Exception as exc:
                warnings.append(f"Generic subtitle probe failed, falling back to audio: {exc}")
            finally:
                # yt-dlp can write some tracks before extraction fails.
                for sf in subtitle_files():
                    try:
                        sf.unlink(missing_ok=True)
                    except OSError as exc:
                        warnings.append(f"Could not remove temporary subtitle {sf}: {exc}")

        # 2. Download audio
        dl_opts = self._base_ydl_opts(opts, url)
        audio_fmt = (
            "worstaudio[abr>=24]/worstaudio/bestaudio/best"
            if opts.compress_audio
            else "worstaudio[ext=m4a]/bestaudio[ext=m4a]/worstaudio/bestaudio/best"
        )
        dl_opts.update(
            {
                "format": audio_fmt,
                "outtmpl": str(out_dir / "audio.%(ext)s"),
            }
        )
        with yt_dlp.YoutubeDL(dl_opts) as ydl:
            info = ydl.extract_info(url, download=True) or {}
            audio_file = ydl.prepare_filename(info)

        audio_path = Path(audio_file)
        if not audio_path.exists():
            matches = sorted(out_dir.glob("audio.*"))
            if not matches:
                raise RuntimeError("yt-dlp finished but no media file was created")
            audio_path = matches[0]

        raw_size = audio_path.stat().st_size
        return FetchResult(
            site=str(info.get("extractor_key") or self.name).lower(),
            url=url,
            title=str(info.get("title") or "").strip(),
            author=str(info.get("uploader") or info.get("channel") or "").strip(),
            duration_sec=int(info.get("duration") or 0),
            description=str(info.get("description") or "").strip(),
            content_type="audio",
            audio_path=str(audio_path),
            audio_size_bytes=raw_size,
            audio_original_size_bytes=raw_size,
            warnings=warnings,
        )
