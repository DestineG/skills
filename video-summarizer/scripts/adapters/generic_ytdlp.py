from __future__ import annotations

from pathlib import Path
import re
from uuid import uuid4

import yt_dlp

from adapters.base import BaseAdapter
from common import (
    FetchOptions,
    FetchResult,
    build_ytdlp_outtmpl,
    clean_vtt_or_srt,
    is_bilibili_url,
    isolated_cookiefile,
    normalize_lang,
)


def _build_subtitleslangs(preferred_langs: list[str]) -> list[str]:
    """Build deduplicated yt-dlp regex selectors (exact then primary-subtag prefix)."""
    exact_patterns: list[str] = []
    prefix_patterns: list[str] = []
    seen: set[str] = set()

    def _add(target: list[str], pattern: str) -> None:
        if pattern and pattern not in seen:
            seen.add(pattern)
            target.append(pattern)

    for raw in preferred_langs:
        norm = normalize_lang(raw)
        if not norm or norm.startswith("-"):
            continue
        exact_pat = "[-_]".join(re.escape(part) for part in norm.split("-") if part)
        _add(exact_patterns, exact_pat)
        primary = norm.split("-", 1)[0]
        if primary:
            _add(prefix_patterns, f"{re.escape(primary)}(?:[-_].*)?")

    return exact_patterns + prefix_patterns


def _extract_sub_lang(path: Path, prefix: str) -> str:
    lead = f"{prefix}."
    stem = path.stem
    if stem.startswith(lead):
        return stem[len(lead):]
    return ""


def _order_subtitle_files(
    sub_files: list[Path],
    prefix: str,
    preferred_langs: list[str],
) -> list[Path]:
    norm_prefs = [norm for p in preferred_langs if (norm := normalize_lang(p))]

    def rank(path: Path) -> tuple[int, int, str]:
        lang = normalize_lang(_extract_sub_lang(path, prefix))
        if lang:
            # 1. Exact normalized matches in preference order
            for idx, pref in enumerate(norm_prefs):
                if lang == pref:
                    return (0, idx, path.name)
            # 2. Prefix / primary-subtag matches in preference order
            cand_primary = lang.split("-", 1)[0]
            for idx, pref in enumerate(norm_prefs):
                pref_primary = pref.split("-", 1)[0]
                if (
                    lang.startswith(pref + "-")
                    or pref.startswith(lang + "-")
                    or cand_primary == pref_primary
                ):
                    return (1, idx, path.name)
        # 3. Remaining tracks as deterministic fallback
        return (2, len(norm_prefs), path.name)

    return sorted(sub_files, key=rank)


class GenericYtDlpAdapter(BaseAdapter):
    name = "generic"

    def can_handle(self, url: str) -> bool:
        return True

    def _base_ydl_opts(
        self,
        opts: FetchOptions,
        url: str = "",
        *,
        cookiefile: str | None = None,
    ) -> dict:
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
            sub_prefix = f"gen_sub_{uuid4().hex[:8]}"

            def subtitle_files() -> list[Path]:
                return sorted(
                    p
                    for p in out_dir.glob(f"{sub_prefix}.*")
                    if p.is_file() and p.suffix.lower() in {".vtt", ".srt"}
                )

            try:
                with isolated_cookiefile(opts.cookies, out_dir) as cookie_copy:
                    sub_opts = self._base_ydl_opts(opts, url, cookiefile=cookie_copy)
                    sub_opts.update(
                        {
                            "skip_download": True,
                            "writesubtitles": True,
                            "writeautomaticsub": True,
                            "subtitleslangs": _build_subtitleslangs(opts.lang),
                            "subtitlesformat": "vtt/srt/best",
                            "outtmpl": build_ytdlp_outtmpl(out_dir, f"{sub_prefix}.%(ext)s"),
                        }
                    )
                    with yt_dlp.YoutubeDL(sub_opts) as ydl:
                        info = ydl.extract_info(url, download=True) or {}
                for sf in _order_subtitle_files(subtitle_files(), sub_prefix, opts.lang):
                    raw = sf.read_text(encoding="utf-8", errors="replace")
                    cleaned = clean_vtt_or_srt(raw)
                    if cleaned.strip():
                        sub_path = out_dir / f"subtitle_{uuid4().hex[:8]}.txt"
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
                for sf in sorted(out_dir.glob(f"{sub_prefix}.*")):
                    if not sf.is_file():
                        continue
                    try:
                        sf.unlink(missing_ok=True)
                    except OSError as exc:
                        warnings.append(f"Could not remove temporary subtitle {sf}: {exc}")

        # 2. Download audio
        dl_prefix = f"audio_dl_{uuid4().hex[:8]}"
        audio_fmt = (
            "worstaudio[abr>=24]/worstaudio/bestaudio/best"
            if opts.compress_audio
            else "worstaudio[ext=m4a]/bestaudio[ext=m4a]/worstaudio/bestaudio/best"
        )
        with isolated_cookiefile(opts.cookies, out_dir) as cookie_copy:
            dl_opts = self._base_ydl_opts(opts, url, cookiefile=cookie_copy)
            dl_opts.update(
                {
                    "format": audio_fmt,
                    "outtmpl": build_ytdlp_outtmpl(out_dir, f"{dl_prefix}.%(ext)s"),
                }
            )
            with yt_dlp.YoutubeDL(dl_opts) as ydl:
                info = ydl.extract_info(url, download=True) or {}
                audio_file = ydl.prepare_filename(info)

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
