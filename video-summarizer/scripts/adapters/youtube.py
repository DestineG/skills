from __future__ import annotations

from pathlib import Path
import re
from urllib.parse import parse_qs, urlparse

import yt_dlp

from adapters.base import BaseAdapter
from common import FetchOptions, FetchResult, format_ts

_YT_ID_RE = re.compile(r"^[0-9A-Za-z_-]{11}$")


class YouTubeAdapter(BaseAdapter):
    name = "youtube"

    def can_handle(self, url: str) -> bool:
        lower = url.lower().strip()
        return any(
            host in lower
            for host in ("youtube.com/", "youtu.be/", "music.youtube.com/")
        )

    def _extract_video_id(self, url: str) -> str | None:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if "youtu.be" in host:
            vid = parsed.path.lstrip("/").split("/")[0]
            return vid if _YT_ID_RE.match(vid) else None
        qs = parse_qs(parsed.query)
        if "v" in qs and _YT_ID_RE.match(qs["v"][0]):
            return qs["v"][0]
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "live", "embed") and _YT_ID_RE.match(parts[1]):
            return parts[1]
        return None

    def _base_ydl_opts(self, opts: FetchOptions) -> dict:
        ydl_opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
        }
        if opts.cookies:
            ydl_opts["cookiefile"] = opts.cookies
        if opts.cookies_from_browser:
            ydl_opts["cookiesfrombrowser"] = (opts.cookies_from_browser,)
        if opts.proxy:
            ydl_opts["proxy"] = opts.proxy
        return ydl_opts

    def _try_transcript_api(self, video_id: str, langs: list[str], proxy: str | None) -> str | None:
        try:
            from youtube_transcript_api import YouTubeTranscriptApi
        except Exception:
            return None

        try:
            # Support youtube-transcript-api >= 1.0.0
            api_kwargs: dict = {}
            if proxy:
                from youtube_transcript_api.proxies import GenericProxyConfig

                api_kwargs["proxy_config"] = GenericProxyConfig(
                    http_url=proxy, https_url=proxy
                )
            api = YouTubeTranscriptApi(**api_kwargs)
            fetched = api.fetch(video_id, languages=langs)
            snippets = fetched.snippets if hasattr(fetched, "snippets") else fetched
        except TypeError:
            # Fallback for older 0.6.x signature
            proxies = {"http": proxy, "https": proxy} if proxy else None
            snippets = YouTubeTranscriptApi.get_transcript(  # type: ignore[attr-defined]
                video_id, languages=langs, proxies=proxies
            )

        lines: list[str] = []
        for item in snippets:
            text = (item.text if hasattr(item, "text") else item["text"]).replace("\n", " ").strip()
            start = float(item.start if hasattr(item, "start") else item["start"])
            if text:
                lines.append(f"[{format_ts(start)}] {text}")
        return "\n".join(lines) if lines else None

    def fetch(self, url: str, opts: FetchOptions) -> FetchResult:
        out_dir = Path(opts.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        warnings: list[str] = []

        # Extract metadata without downloading first
        info_opts = self._base_ydl_opts(opts)
        info_opts["skip_download"] = True
        with yt_dlp.YoutubeDL(info_opts) as ydl:
            info = ydl.extract_info(url, download=False) or {}

        title = str(info.get("title") or "").strip()
        author = str(info.get("uploader") or info.get("channel") or "").strip()
        duration_sec = int(info.get("duration") or 0)
        description = str(info.get("description") or "").strip()
        video_id = str(info.get("id") or self._extract_video_id(url) or "")

        # 1. Try fast subtitle extraction first unless --force-audio
        if not opts.force_audio and video_id:
            try:
                transcript = self._try_transcript_api(video_id, opts.lang, opts.proxy)
                if transcript:
                    sub_path = out_dir / "subtitle.txt"
                    sub_path.write_text(transcript, encoding="utf-8")
                    return FetchResult(
                        site=self.name,
                        url=url,
                        title=title,
                        author=author,
                        duration_sec=duration_sec,
                        description=description,
                        content_type="subtitle",
                        subtitle_path=str(sub_path),
                        warnings=warnings,
                    )
            except Exception as exc:
                warnings.append(f"YouTube transcript API unavailable, falling back to audio: {exc}")

        # 2. Download compact audio stream via yt-dlp
        dl_opts = self._base_ydl_opts(opts)
        dl_opts.update(
            {
                "format": "worstaudio[ext=m4a]/bestaudio[ext=m4a]/worstaudio/bestaudio/best",
                "outtmpl": str(out_dir / "audio.%(ext)s"),
            }
        )
        with yt_dlp.YoutubeDL(dl_opts) as ydl:
            dl_info = ydl.extract_info(url, download=True) or {}
            audio_file = ydl.prepare_filename(dl_info)

        audio_path = Path(audio_file)
        if not audio_path.exists():
            matches = sorted(out_dir.glob("audio.*"))
            if not matches:
                raise RuntimeError("yt-dlp finished but no audio file was created")
            audio_path = matches[0]

        return FetchResult(
            site=self.name,
            url=url,
            title=title,
            author=author,
            duration_sec=duration_sec,
            description=description,
            content_type="audio",
            audio_path=str(audio_path),
            audio_size_bytes=audio_path.stat().st_size,
            warnings=warnings,
        )
