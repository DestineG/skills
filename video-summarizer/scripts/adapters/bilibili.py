from __future__ import annotations

import hashlib
import http.cookiejar
import os
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, quote, urlencode, urlparse

import httpx

from adapters.base import BaseAdapter
from common import (
    FetchOptions,
    FetchResult,
    clean_bilibili_subtitle_json,
    default_headers,
    is_bilibili_url,
    normalize_lang,
)

_BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_AV_RE = re.compile(r"/video/av(\d+)", re.IGNORECASE)

# Standard Bilibili WBI mixin key index table
_WBI_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]


class BilibiliAdapter(BaseAdapter):
    name = "bilibili"

    def can_handle(self, url: str) -> bool:
        if is_bilibili_url(url):
            return True
        if _BV_RE.fullmatch(url.strip()):
            return True
        return False

    def _resolve_url(self, client: httpx.Client, url: str) -> str:
        stripped = url.strip()
        if _BV_RE.fullmatch(stripped):
            return f"https://www.bilibili.com/video/{stripped}/"
        if any(host in stripped.lower() for host in ("b23.tv", "bili2233.cn", "b22.top")):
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

    def _load_cookies(self, opts: FetchOptions, warnings: list[str]) -> tuple[httpx.Cookies, bool]:
        cookies = httpx.Cookies()
        has_sessdata = False

        if opts.cookies:
            try:
                jar = http.cookiejar.MozillaCookieJar(opts.cookies)
                jar.load(ignore_discard=True, ignore_expires=True)
                for c in jar:
                    if not c.domain or "bilibili.com" in c.domain:
                        cookies.set(c.name, c.value, domain=c.domain or ".bilibili.com", path=c.path or "/")
                        if c.name == "SESSDATA" and c.value:
                            has_sessdata = True
            except Exception as exc:
                warnings.append(f"Failed to load Bilibili cookies file '{opts.cookies}': {exc}")

        if opts.cookies_from_browser:
            try:
                from yt_dlp.cookies import extract_cookies_from_browser

                jar = extract_cookies_from_browser(opts.cookies_from_browser)
                for c in jar:
                    if c.domain and "bilibili.com" in c.domain:
                        cookies.set(c.name, c.value, domain=c.domain, path=c.path or "/")
                        if c.name == "SESSDATA" and c.value:
                            has_sessdata = True
            except Exception as exc:
                warnings.append(
                    f"Failed to extract Bilibili cookies from browser '{opts.cookies_from_browser}' "
                    f"(on Windows Chrome/Edge v20 encryption may block direct reads; use BILIBILI_SESSDATA or --cookies): {exc}"
                )

        env_sessdata = os.environ.get("BILIBILI_SESSDATA", "").strip()
        if env_sessdata:
            if env_sessdata.lower().startswith("sessdata="):
                env_sessdata = env_sessdata.split("=", 1)[1].strip()
            if env_sessdata:
                cookies.set("SESSDATA", env_sessdata, domain=".bilibili.com", path="/")
                has_sessdata = True

        return cookies, has_sessdata

    def _get_wbi_mixin_key(self, client: httpx.Client) -> tuple[str | None, bool]:
        resp = client.get("https://api.bilibili.com/x/web-interface/nav")
        resp.raise_for_status()
        nav_json = resp.json()
        data = nav_json.get("data") or {}
        is_login = bool(data.get("isLogin"))
        wbi_img = data.get("wbi_img") or {}
        img_url = str(wbi_img.get("img_url") or "")
        sub_url = str(wbi_img.get("sub_url") or "")
        if not img_url or not sub_url:
            return None, is_login

        img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
        sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
        raw = img_key + sub_key
        mixin_key = "".join(raw[i] for i in _WBI_MIXIN_KEY_ENC_TAB if i < len(raw))[:32]
        return (mixin_key if len(mixin_key) == 32 else None), is_login

    def _sign_wbi_params(self, params: dict[str, str | int], mixin_key: str) -> dict[str, str]:
        filtered: dict[str, str] = {
            k: "".join(ch for ch in str(v) if ch not in "!'()*")
            for k, v in params.items()
        }
        filtered["wts"] = str(int(time.time()))
        query = urlencode(sorted(filtered.items()), quote_via=quote)
        filtered["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
        return filtered

    def _pick_subtitle(self, sub_list: list[dict], preferred_langs: list[str] | None = None) -> dict | None:
        valid = [item for item in (sub_list or []) if str(item.get("subtitle_url") or "").strip()]
        if not valid:
            return None

        ordered_prefs: list[str] = []
        for lang in preferred_langs or []:
            norm = normalize_lang(lang)
            if norm and norm not in ordered_prefs:
                ordered_prefs.append(norm)
            if norm.startswith("zh") and "ai-zh" not in ordered_prefs:
                ordered_prefs.append("ai-zh")
            elif norm.startswith("en") and "ai-en" not in ordered_prefs:
                ordered_prefs.append("ai-en")

        for fallback in ("zh-cn", "zh-hans", "ai-zh", "zh-hk", "zh-tw", "zh-hant", "en-us", "en", "ai-en"):
            if fallback not in ordered_prefs:
                ordered_prefs.append(fallback)

        for lang in ordered_prefs:
            for item in valid:
                if normalize_lang(str(item.get("lan", ""))) == lang:
                    return item

        return valid[0]

    def _download_subtitle(
        self,
        client: httpx.Client,
        picked: dict,
        referer: str,
        out_dir: Path,
    ) -> Path | None:
        sub_url = str(picked["subtitle_url"]).strip()
        if sub_url.startswith("//"):
            sub_url = "https:" + sub_url
        sub_resp = client.get(sub_url, headers=default_headers(referer))
        sub_resp.raise_for_status()
        cleaned = clean_bilibili_subtitle_json(sub_resp.json())
        if not cleaned.strip():
            return None
        sub_path = out_dir / "subtitle.txt"
        sub_path.write_text(cleaned, encoding="utf-8")
        return sub_path

    def fetch(self, url: str, opts: FetchOptions) -> FetchResult:
        out_dir = Path(opts.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        warnings: list[str] = []

        cookies, has_sessdata = self._load_cookies(opts, warnings)

        client_kwargs: dict = {
            "headers": default_headers("https://www.bilibili.com/"),
            "timeout": 30.0,
            "follow_redirects": True,
            "cookies": cookies,
        }
        if opts.proxy:
            client_kwargs["proxy"] = opts.proxy
        else:
            # Force direct connection for domestic Bilibili endpoints so system proxy env vars are bypassed.
            client_kwargs["trust_env"] = False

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
            aid = data.get("aid") or aid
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

            referer = f"https://www.bilibili.com/video/{bvid}/" if bvid else "https://www.bilibili.com/"

            # 1. Try subtitles first unless --force-audio
            if not opts.force_audio:
                # 1a. Primary: WBI-signed /x/player/wbi/v2 (returns AI subtitles ai-zh/ai-en when logged in)
                try:
                    mixin_key, is_login = self._get_wbi_mixin_key(client)
                    if has_sessdata and not is_login:
                        warnings.append(
                            "Provided Bilibili cookie/SESSDATA appears expired or not logged in (isLogin=false); "
                            "falling back gracefully."
                        )
                    if mixin_key:
                        wbi_params: dict[str, str | int] = {"cid": cid}
                        if bvid:
                            wbi_params["bvid"] = bvid
                        elif aid:
                            wbi_params["aid"] = aid
                        signed = self._sign_wbi_params(wbi_params, mixin_key)
                        wbi_resp = client.get(
                            "https://api.bilibili.com/x/player/wbi/v2",
                            params=signed,
                            headers=default_headers(referer),
                        )
                        wbi_resp.raise_for_status()
                        wbi_json = wbi_resp.json()
                        if wbi_json.get("code") == 0:
                            wbi_subs = (
                                wbi_json.get("data", {}).get("subtitle", {}).get("subtitles") or []
                            )
                            picked = self._pick_subtitle(wbi_subs, opts.lang)
                            if picked:
                                sub_path = self._download_subtitle(client, picked, referer, out_dir)
                                if sub_path:
                                    lan = str(picked.get("lan", "")).strip()
                                    return FetchResult(
                                        site=self.name,
                                        url=resolved_url,
                                        title=title,
                                        author=author,
                                        duration_sec=duration_sec,
                                        description=description,
                                        content_type="subtitle",
                                        subtitle_path=str(sub_path),
                                        subtitle_source=f"bilibili_wbi:{lan}" if lan else "bilibili_wbi",
                                        warnings=warnings,
                                    )
                except Exception as exc:
                    warnings.append(f"Bilibili WBI subtitle probe failed, continuing fallback: {exc}")

                # 1b. Secondary: public subtitle list from /x/web-interface/view
                sub_list = data.get("subtitle", {}).get("list") or []
                picked = self._pick_subtitle(sub_list, opts.lang)
                if picked:
                    try:
                        sub_path = self._download_subtitle(client, picked, referer, out_dir)
                        if sub_path:
                            lan = str(picked.get("lan", "")).strip()
                            return FetchResult(
                                site=self.name,
                                url=resolved_url,
                                title=title,
                                author=author,
                                duration_sec=duration_sec,
                                description=description,
                                content_type="subtitle",
                                subtitle_path=str(sub_path),
                                subtitle_source=f"bilibili_view:{lan}" if lan else "bilibili_view",
                                warnings=warnings,
                            )
                    except Exception as exc:
                        warnings.append(f"Subtitle download failed, falling back to audio: {exc}")

                if not has_sessdata:
                    warnings.append(
                        "No public subtitle available; optional BILIBILI_SESSDATA or --cookies can unlock "
                        "Bilibili AI subtitles (ai-zh). Falling back to audio."
                    )

            # 2. Fetch lowest-bandwidth DASH audio stream (small & fast)
            play_params: dict[str, str | int] = {"cid": cid, "fnval": 16}
            if bvid:
                play_params["bvid"] = bvid
            elif aid:
                play_params["aid"] = aid
            play_resp = client.get(
                "https://api.bilibili.com/x/player/playurl",
                params=play_params,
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

            raw_size = audio_path.stat().st_size
            return FetchResult(
                site=self.name,
                url=resolved_url,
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
