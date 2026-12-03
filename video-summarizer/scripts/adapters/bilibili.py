from __future__ import annotations

from pathlib import Path
import re
from urllib.parse import parse_qs, urlparse

import httpx

from adapters.base import BaseAdapter
from common import (
    FetchOptions,
    FetchResult,
    clean_bilibili_subtitle_json,
    default_headers,
)

_BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_AV_RE = re.compile(r"/video/av(\d+)", re.IGNORECASE)


class BilibiliAdapter(BaseAdapter):
    name = "bilibili"

    def can_handle(self, url: str) -> bool:
        lower = url.lower().strip()
        if "bilibili.com" in lower or "b23.tv" in lower:
            return True
        if _BV_RE.fullmatch(url.strip()):
            return True
        return False

    def _resolve_url(self, client: httpx.Client, url: str) -> str:
        stripped = url.strip()
        if _BV_RE.fullmatch(stripped):
            return f"https://www.bilibili.com/video/{stripped}/"
        if "b23.tv" in stripped.lower():
            resp = client.get(stripped, follow_redirects=True)
            return str(resp.url)
        return stripped

    def _parse_ids(self, url: str) -> tuple[str | None, int | None, int]:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        page_num = int(qs.get("p", ["1"])[0] or 1)

        bv_match = _BV_RE.search(url)
        if bv_match:
            return bv_match.group(1), None, page_num

        av_match = _AV_RE.search(url)
        if av_match:
            return None, int(av_match.group(1)), page_num

        raise ValueError(f"Could not extract BV/av ID from Bilibili URL: {url}")

    def _pick_subtitle(self, sub_list: list[dict]) -> dict | None:
        if not sub_list:
            return None
        preferred = ("zh-cn", "zh-hans", "ai-zh", "zh-hk", "zh-tw", "en-us", "en", "ai-en")
        for lang in preferred:
            for item in sub_list:
                if str(item.get("lan", "")).lower() == lang and item.get("subtitle_url"):
                    return item
        for item in sub_list:
            if item.get("subtitle_url"):
                return item
        return None

    def fetch(self, url: str, opts: FetchOptions) -> FetchResult:
        out_dir = Path(opts.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        warnings: list[str] = []

        client_kwargs: dict = {
            "headers": default_headers("https://www.bilibili.com/"),
            "timeout": 30.0,
            "follow_redirects": True,
        }
        if opts.proxy:
            client_kwargs["proxy"] = opts.proxy

        with httpx.Client(**client_kwargs) as client:
            resolved_url = self._resolve_url(client, url)
            bvid, aid, page_num = self._parse_ids(resolved_url)

            params: dict[str, str | int] = {"bvid": bvid} if bvid else {"aid": aid}  # type: ignore[dict-item]
            view_resp = client.get(
                "https://api.bilibili.com/x/web-interface/view",
                params=params,
            )
            view_resp.raise_for_status()
            view_json = view_resp.json()
            if view_json.get("code") != 0:
                raise RuntimeError(f"Bilibili view API error: {view_json.get('message')}")

            data = view_json["data"]
            bvid = data.get("bvid") or bvid
            title = str(data.get("title", "")).strip()
            author = str(data.get("owner", {}).get("name", "")).strip()
            description = str(data.get("desc", "")).strip()

            pages = data.get("pages") or []
            if pages and 1 <= page_num <= len(pages):
                page_info = pages[page_num - 1]
                cid = int(page_info["cid"])
                duration_sec = int(page_info.get("duration") or data.get("duration") or 0)
                if len(pages) > 1 and page_info.get("part"):
                    title = f"{title} [P{page_num}: {page_info['part']}]"
            else:
                cid = int(data["cid"])
                duration_sec = int(data.get("duration") or 0)

            referer = f"https://www.bilibili.com/video/{bvid}/"

            # 1. Try public subtitle first unless --force-audio
            if not opts.force_audio:
                sub_list = data.get("subtitle", {}).get("list") or []
                picked = self._pick_subtitle(sub_list)
                if picked:
                    sub_url = str(picked["subtitle_url"])
                    if sub_url.startswith("//"):
                        sub_url = "https:" + sub_url
                    try:
                        sub_resp = client.get(sub_url, headers=default_headers(referer))
                        sub_resp.raise_for_status()
                        cleaned = clean_bilibili_subtitle_json(sub_resp.json())
                        if cleaned.strip():
                            sub_path = out_dir / "subtitle.txt"
                            sub_path.write_text(cleaned, encoding="utf-8")
                            return FetchResult(
                                site=self.name,
                                url=resolved_url,
                                title=title,
                                author=author,
                                duration_sec=duration_sec,
                                description=description,
                                content_type="subtitle",
                                subtitle_path=str(sub_path),
                                warnings=warnings,
                            )
                    except Exception as exc:
                        warnings.append(f"Subtitle download failed, falling back to audio: {exc}")

            # 2. Fetch lowest-bandwidth DASH audio stream (small & fast)
            play_resp = client.get(
                "https://api.bilibili.com/x/player/playurl",
                params={"bvid": bvid, "cid": cid, "fnval": 16},
                headers=default_headers(referer),
            )
            play_resp.raise_for_status()
            play_json = play_resp.json()
            if play_json.get("code") != 0:
                raise RuntimeError(f"Bilibili playurl API error: {play_json.get('message')}")

            audios = play_json.get("data", {}).get("dash", {}).get("audio") or []
            if not audios:
                raise RuntimeError("No DASH audio stream returned by Bilibili playurl API")

            best_small = sorted(audios, key=lambda a: int(a.get("bandwidth", 0)))[0]
            audio_urls = [best_small["baseUrl"]] + list(best_small.get("backupUrl") or [])
            audio_path = out_dir / "audio.m4a"

            last_err: Exception | None = None
            for candidate in audio_urls:
                try:
                    with client.stream(
                        "GET", candidate, headers=default_headers(referer), timeout=120.0
                    ) as stream:
                        stream.raise_for_status()
                        with audio_path.open("wb") as f:
                            for chunk in stream.iter_bytes(chunk_size=65536):
                                f.write(chunk)
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc

            if last_err is not None:
                raise RuntimeError(f"Failed to download Bilibili audio stream: {last_err}") from last_err

            return FetchResult(
                site=self.name,
                url=resolved_url,
                title=title,
                author=author,
                duration_sec=duration_sec,
                description=description,
                content_type="audio",
                audio_path=str(audio_path),
                audio_size_bytes=audio_path.stat().st_size,
                warnings=warnings,
            )
