from __future__ import annotations

from pathlib import Path
import re
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import yt_dlp

from adapters.base import BaseAdapter
from common import (
    FetchOptions,
    FetchResult,
    build_ytdlp_outtmpl,
    clean_vtt_or_srt,
    format_ts,
    isolated_cookiefile,
    pick_preferred_lang,
)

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

    def _base_ydl_opts(self, opts: FetchOptions, *, cookiefile: str | None = None) -> dict:
        ydl_opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "cachedir": False,
        }
        if cookiefile:
            ydl_opts["cookiefile"] = cookiefile
        if opts.cookies_from_browser:
            ydl_opts["cookiesfrombrowser"] = (opts.cookies_from_browser,)
        if opts.proxy is not None:
            ydl_opts["proxy"] = opts.proxy
        return ydl_opts

    def _try_transcript_api(
        self,
        video_id: str,
        langs: list[str],
        proxy: str | None,
    ) -> tuple[str, str] | None:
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
            transcript_list = api.list(video_id)
        except (TypeError, AttributeError):
            # Fallback for older 0.6.x signature
            proxies = {"http": proxy, "https": proxy} if proxy else None
            transcript_list = YouTubeTranscriptApi.list_transcripts(  # type: ignore[attr-defined]
                video_id, proxies=proxies
            )

        all_tracks = list(transcript_list)
        if not all_tracks:
            return None

        manual_tracks = [t for t in all_tracks if not getattr(t, "is_generated", False)]
        auto_tracks = [t for t in all_tracks if getattr(t, "is_generated", False)]

        chosen = None
        # 1. Preferred manual subtitle
        if manual_tracks:
            code = pick_preferred_lang([t.language_code for t in manual_tracks], langs)
            if code:
                chosen = next((t for t in manual_tracks if t.language_code == code), None)
        # 2. Preferred auto-generated subtitle
        if chosen is None and auto_tracks:
            code = pick_preferred_lang([t.language_code for t in auto_tracks], langs)
            if code:
                chosen = next((t for t in auto_tracks if t.language_code == code), None)
        # 3. Any manual subtitle
        if chosen is None and manual_tracks:
            chosen = manual_tracks[0]
        # 4. Any auto-generated subtitle
        if chosen is None and auto_tracks:
            chosen = auto_tracks[0]

        if chosen is None:
            return None

        fetched = chosen.fetch()
        snippets = fetched.snippets if hasattr(fetched, "snippets") else fetched
        lines: list[str] = []
        for item in snippets:
            text = (item.text if hasattr(item, "text") else item["text"]).replace("\n", " ").strip()
            start = float(item.start if hasattr(item, "start") else item["start"])
            if text:
                lines.append(f"[{format_ts(start)}] {text}")
        if not lines:
            return None

        kind = "auto" if getattr(chosen, "is_generated", False) else "manual"
        return "\n".join(lines), f"youtube_transcript_api:{kind}:{chosen.language_code}"

    def _pick_ytdlp_sub_track(
        self,
        info: dict,
        langs: list[str],
    ) -> tuple[str, bool] | None:
        manual_keys = [k for k in (info.get("subtitles") or {}).keys() if k != "live_chat"]
        auto_keys = [k for k in (info.get("automatic_captions") or {}).keys() if k != "live_chat"]

        # 1. Preferred manual subtitle
        code = pick_preferred_lang(manual_keys, langs)
        if code:
            return code, False
        # 2. Preferred auto-generated subtitle
        code = pick_preferred_lang(auto_keys, langs)
        if code:
            return code, True
        # 3. Any manual subtitle
        if manual_keys:
            return manual_keys[0], False
        # 4. Any auto-generated subtitle (prefer original video language / *-orig over arbitrary auto-translations)
        if auto_keys:
            video_lang = str(info.get("language") or "").strip()
            if video_lang:
                orig_match = pick_preferred_lang(auto_keys, [video_lang])
                if orig_match:
                    return orig_match, True
            for key in auto_keys:
                if key.endswith("-orig"):
                    return key, True
            return auto_keys[0], True
        return None

    def _try_ytdlp_subtitles(
        self,
        url: str,
        info: dict,
        opts: FetchOptions,
        out_dir: Path,
    ) -> tuple[str, str] | None:
        picked = self._pick_ytdlp_sub_track(info, opts.lang)
        if not picked:
            return None
        chosen_lang, is_auto = picked

        probe_prefix = f"yt_sub_{uuid4().hex[:8]}"

        def probe_files() -> list[Path]:
            return sorted(
                p
                for p in out_dir.glob(f"{probe_prefix}.*")
                if p.is_file() and p.suffix.lower() in {".vtt", ".srt"}
            )

        with isolated_cookiefile(opts.cookies, out_dir) as cookie_copy:
            sub_opts = self._base_ydl_opts(opts, cookiefile=cookie_copy)
            sub_opts.update(
                {
                    "skip_download": True,
                    "writesubtitles": not is_auto,
                    "writeautomaticsub": is_auto,
                    "subtitleslangs": [chosen_lang],
                    "subtitlesformat": "vtt/srt/best",
                    "outtmpl": build_ytdlp_outtmpl(out_dir, f"{probe_prefix}.%(ext)s"),
                }
            )
            try:
                with yt_dlp.YoutubeDL(sub_opts) as ydl:
                    ydl.extract_info(url, download=True)

                sub_files = probe_files()
                if not sub_files:
                    return None

                for sf in sub_files:
                    raw = sf.read_text(encoding="utf-8", errors="replace")
                    cleaned = clean_vtt_or_srt(raw)
                    if cleaned.strip():
                        kind = "auto" if is_auto else "manual"
                        return cleaned, f"youtube_ytdlp:{kind}:{chosen_lang}"
                return None
            finally:
                for sf in out_dir.glob(f"{probe_prefix}.*"):
                    if sf.is_file():
                        sf.unlink(missing_ok=True)

    def fetch(self, url: str, opts: FetchOptions) -> FetchResult:
        out_dir = Path(opts.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        warnings: list[str] = []

        # Extract metadata without downloading first
        with isolated_cookiefile(opts.cookies, out_dir) as cookie_copy:
            info_opts = self._base_ydl_opts(opts, cookiefile=cookie_copy)
            info_opts["skip_download"] = True
            with yt_dlp.YoutubeDL(info_opts) as ydl:
                info = ydl.extract_info(url, download=False) or {}

        title = str(info.get("title") or "").strip()
        author = str(info.get("uploader") or info.get("channel") or "").strip()
        duration_sec = int(info.get("duration") or 0)
        description = str(info.get("description") or "").strip()
        video_id = str(info.get("id") or self._extract_video_id(url) or "")

        # 1. Try fast cascading subtitle extraction first unless --force-audio
        if not opts.force_audio:
            if video_id:
                try:
                    api_res = self._try_transcript_api(video_id, opts.lang, opts.proxy)
                    if api_res:
                        transcript, source = api_res
                        sub_path = out_dir / f"subtitle_{uuid4().hex[:8]}.txt"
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
                            subtitle_source=source,
                            warnings=warnings,
                        )
                except Exception as exc:
                    warnings.append(
                        f"YouTube transcript API unavailable, trying yt-dlp subtitles: {exc}"
                    )

            # 1b. Secondary subtitle fallback via yt-dlp (supports cookies & auto-captions)
            try:
                ydl_res = self._try_ytdlp_subtitles(url, info, opts, out_dir)
                if ydl_res:
                    transcript, source = ydl_res
                    sub_path = out_dir / f"subtitle_{uuid4().hex[:8]}.txt"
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
                        subtitle_source=source,
                        warnings=warnings,
                    )
            except Exception as exc:
                warnings.append(
                    f"YouTube yt-dlp subtitle fallback failed, falling back to audio: {exc}"
                )

        # 2. Download smallest speech-friendly audio stream via yt-dlp
        dl_prefix = f"audio_dl_{uuid4().hex[:8]}"
        audio_fmt = (
            "worstaudio[abr>=24]/worstaudio/bestaudio/best"
            if opts.compress_audio
            else "worstaudio[ext=m4a]/bestaudio[ext=m4a]/worstaudio/bestaudio/best"
        )
        with isolated_cookiefile(opts.cookies, out_dir) as cookie_copy:
            dl_opts = self._base_ydl_opts(opts, cookiefile=cookie_copy)
            dl_opts.update(
                {
                    "format": audio_fmt,
                    "outtmpl": build_ytdlp_outtmpl(out_dir, f"{dl_prefix}.%(ext)s"),
                }
            )
            with yt_dlp.YoutubeDL(dl_opts) as ydl:
                dl_info = ydl.extract_info(url, download=True) or {}
                audio_file = ydl.prepare_filename(dl_info)

        audio_path: Path | None = None
        if audio_file:
            candidate = Path(audio_file)
            if (
                candidate.is_file()
                and candidate.parent.resolve() == out_dir.resolve()
                and candidate.name.startswith(f"{dl_prefix}.")
            ):
                audio_path = candidate

        if audio_path is None:
            matches = sorted(
                p
                for p in out_dir.glob(f"{dl_prefix}.*")
                if p.is_file() and p.suffix.lower() not in {".part", ".ytdl"}
            )
            if not matches:
                raise RuntimeError("yt-dlp finished but no audio file was created")
            audio_path = matches[0]

        raw_size = audio_path.stat().st_size
        return FetchResult(
            site=self.name,
            url=url,
            title=title,
            author=author,
            duration_sec=duration_sec,
            description=description,
            content_type="audio",
            audio_path=str(audio_path),
            audio_size_bytes=raw_size,
            audio_original_size_bytes=raw_size,
            warnings=warnings,
        )
