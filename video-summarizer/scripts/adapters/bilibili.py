from __future__ import annotations

import hashlib
import http.cookiejar
import os
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, quote, urlencode, urlparse
from uuid import uuid4
import warnings as _py_warnings

import httpx

from adapters.base import BaseAdapter
from common import (
    FetchOptions,
    FetchResult,
    UnavailablePageError,
    clean_bilibili_subtitle_json,
    default_headers,
    is_bilibili_url,
    normalize_lang,
    pick_preferred_lang,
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


def _select_bilibili_subtitle(
    valid_tracks: list[dict],
    preferred_langs: list[str] | None = None,
) -> dict | None:
    """Select the best Bilibili subtitle, ranking all matching manual regional variants before AI fallbacks."""
    if not valid_tracks:
        return None

    manual_tracks: list[tuple[str, dict]] = []
    ai_tracks: list[tuple[str, dict]] = []
    for item in valid_tracks:
        norm_lan = normalize_lang(str(item.get("lan", "")))
        if norm_lan.startswith("ai-"):
            ai_tracks.append((norm_lan[3:], item))
        else:
            manual_tracks.append((norm_lan, item))

    def _match_pool(pool: list[tuple[str, dict]], langs: list[str]) -> dict | None:
        codes = [code for code, _ in pool if code]
        if not codes:
            return None
        chosen = pick_preferred_lang(codes, langs)
        if chosen is None:
            return None
        return next((item for code, item in pool if code == chosen), None)

    requested: list[str] = []
    for lang in preferred_langs or []:
        norm = normalize_lang(lang)
        if norm and norm not in requested:
            requested.append(norm)

    explicit_ai_primaries = {
        norm[3:].split("-", 1)[0]
        for norm in requested
        if norm.startswith("ai-") and len(norm) > 3
    }

    # Build ordered selection steps preserving explicit ai-* requests at their exact position,
    # while grouping manual language-family variants ahead of implicit AI fallback for that family.
    steps: list[tuple[str, list[str]]] = []
    scheduled_families: set[str] = set()
    for norm in requested:
        if norm.startswith("ai-"):
            base = norm[3:]
            if base:
                steps.append(("ai", [base]))
            continue
        primary = norm.split("-", 1)[0]
        if primary in scheduled_families:
            continue
        scheduled_families.add(primary)
        family_prefs = [
            cand
            for cand in requested
            if not cand.startswith("ai-") and cand.split("-", 1)[0] == primary
        ]
        steps.append(("manual", family_prefs))
        if primary not in explicit_ai_primaries:
            steps.append(("ai", [primary]))

    # Default language-family fallback order (manual regional variants before AI)
    steps.extend(
        [
            ("manual", ["zh-cn", "zh-hans", "zh-hk", "zh-tw", "zh-hant", "zh"]),
            ("ai", ["zh"]),
            ("manual", ["en-us", "en"]),
            ("ai", ["en"]),
        ]
    )

    for kind, langs in steps:
        pool = manual_tracks if kind == "manual" else ai_tracks
        picked = _match_pool(pool, langs)
        if picked is not None:
            return picked

    if manual_tracks:
        return manual_tracks[0][1]
    return valid_tracks[0]


def _parse_positive_int(raw_value: object) -> int | None:
    if isinstance(raw_value, bool) or raw_value is None:
        return None
    try:
        parsed = int(raw_value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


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
        raw_page = qs.get("p", ["1"])[0]

        bv_match = _BV_RE.search(url)
        av_match = None if bv_match else _AV_RE.search(url)
        if not bv_match and not av_match:
            raise ValueError(f"Could not extract BV/av ID from Bilibili URL: {url}")

        try:
            page_num = int(raw_page) if raw_page else 1
        except ValueError as exc:
            raise UnavailablePageError(f"Invalid Bilibili page number p={raw_page!r}") from exc
        if page_num <= 0:
            raise UnavailablePageError(f"Invalid Bilibili page number p={page_num}")

        if bv_match:
            return bv_match.group(1), None, page_num
        return None, int(av_match.group(1)), page_num

    def _load_cookies(self, opts: FetchOptions, warnings: list[str]) -> tuple[httpx.Cookies, bool]:
        cookies = httpx.Cookies()
        has_sessdata = False

        if opts.cookies:
            try:
                jar = http.cookiejar.MozillaCookieJar(opts.cookies)
                with _py_warnings.catch_warnings():
                    _py_warnings.simplefilter("ignore", UserWarning)
                    jar.load(ignore_discard=True, ignore_expires=True)
                for c in jar:
                    if not c.domain or "bilibili.com" in c.domain:
                        cookies.set(c.name, c.value, domain=c.domain or ".bilibili.com", path=c.path or "/")
                        if c.name == "SESSDATA" and c.value:
                            has_sessdata = True
            except Exception as exc:
                warnings.append(
                    f"Could not load cookies file ({type(exc).__name__}); continuing without cookies."
                )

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
        return _select_bilibili_subtitle(valid, preferred_langs)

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
        sub_path = out_dir / f"subtitle_{uuid4().hex[:8]}.txt"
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

            view_default_cid = _parse_positive_int(data.get("cid"))

            if page_num is None or page_num <= 0:
                raise UnavailablePageError(f"Invalid Bilibili page number p={page_num}")

            raw_pages = data.get("pages")
            page_entries = raw_pages if isinstance(raw_pages, list) else []
            page_info: dict | None = None
            has_explicit_page_nums = False
            for item in page_entries:
                if not isinstance(item, dict):
                    continue
                raw_page_idx = item.get("page")
                if raw_page_idx is not None:
                    has_explicit_page_nums = True
                    if isinstance(raw_page_idx, bool):
                        continue
                    try:
                        if int(raw_page_idx) == page_num:
                            page_info = item
                            break
                    except (TypeError, ValueError):
                        continue
            if page_info is None and not has_explicit_page_nums and 1 <= page_num <= len(page_entries):
                candidate = page_entries[page_num - 1]
                if isinstance(candidate, dict):
                    page_info = candidate

            valid_page_count = sum(
                1
                for item in page_entries
                if isinstance(item, dict) and _parse_positive_int(item.get("cid")) is not None
            )
            selected_page_cid = (
                _parse_positive_int(page_info.get("cid")) if page_info is not None else None
            )

            def _cid_belongs_to_other_page(candidate_cid: int) -> bool:
                for idx, item in enumerate(page_entries):
                    if not isinstance(item, dict):
                        continue
                    item_cid = _parse_positive_int(item.get("cid"))
                    if item_cid != candidate_cid:
                        continue
                    raw_p = item.get("page")
                    if raw_p is not None and not isinstance(raw_p, bool):
                        try:
                            if int(raw_p) != page_num:
                                return True
                            continue
                        except (TypeError, ValueError):
                            pass
                    if not has_explicit_page_nums and (idx + 1) != page_num:
                        return True
                return False

            if page_info is not None and selected_page_cid is not None:
                cid = selected_page_cid
                duration_sec = int(page_info.get("duration") or data.get("duration") or 0)
                if len(page_entries) > 1 and page_info.get("part"):
                    title = f"{title} [P{page_num}: {page_info['part']}]"
            elif page_num > 1:
                raise UnavailablePageError(
                    f"Requested Bilibili page p={page_num} is unavailable (available pages: {valid_page_count})"
                )
            elif view_default_cid is not None and not _cid_belongs_to_other_page(view_default_cid):
                cid = view_default_cid
                duration_sec = int(data.get("duration") or 0)
            else:
                raise UnavailablePageError(
                    f"Requested Bilibili page p={page_num} is unavailable (available pages: {valid_page_count})"
                )

            referer = f"https://www.bilibili.com/video/{bvid}/" if bvid else "https://www.bilibili.com/"

            # 1. Try subtitles first unless --force-audio
            if not opts.force_audio:
                candidates: list[dict] = []

                # 1a. Collect WBI-signed /x/player/wbi/v2 tracks (includes AI subtitles when logged in)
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
                            wbi_data = wbi_json.get("data")
                            wbi_sub_obj = (
                                wbi_data.get("subtitle") if isinstance(wbi_data, dict) else None
                            )
                            raw_wbi_subs = (
                                wbi_sub_obj.get("subtitles")
                                if isinstance(wbi_sub_obj, dict)
                                else None
                            )
                            wbi_subs = raw_wbi_subs if isinstance(raw_wbi_subs, list) else []
                            for item in wbi_subs:
                                if (
                                    isinstance(item, dict)
                                    and str(item.get("subtitle_url") or "").strip()
                                ):
                                    candidates.append({**item, "_source_prefix": "bilibili_wbi"})
                except Exception as exc:
                    warnings.append(f"Bilibili WBI subtitle probe failed, continuing fallback: {exc}")

                # 1b. Collect public subtitle list from /x/web-interface/view (scoped to selected cid)
                subtitle_obj = (
                    data.get("subtitle") if isinstance(data.get("subtitle"), dict) else {}
                )
                raw_sub_list = subtitle_obj.get("list")
                sub_list = raw_sub_list if isinstance(raw_sub_list, list) else []
                selected_cid: int | None = cid
                for item in sub_list:
                    if not isinstance(item, dict):
                        continue
                    raw_item_cid = item.get("cid")
                    if raw_item_cid is not None:
                        try:
                            item_cid = int(raw_item_cid)
                        except (TypeError, ValueError):
                            continue
                        if selected_cid is not None and item_cid != selected_cid:
                            continue
                    elif selected_cid is not None and selected_cid != view_default_cid:
                        continue
                    if str(item.get("subtitle_url") or "").strip():
                        candidates.append({**item, "_source_prefix": "bilibili_view"})

                # 1c. Rank eligible tracks from BOTH WBI and public view together
                remaining = list(candidates)
                tried_urls: set[str] = set()
                while remaining:
                    picked = self._pick_subtitle(remaining, opts.lang)
                    if not picked:
                        break
                    remaining = [item for item in remaining if item is not picked]
                    sub_url = str(picked.get("subtitle_url") or "").strip()
                    norm_url = "https:" + sub_url if sub_url.startswith("//") else sub_url
                    if norm_url in tried_urls:
                        continue
                    tried_urls.add(norm_url)
                    try:
                        sub_path = self._download_subtitle(client, picked, referer, out_dir)
                        if sub_path:
                            lan = str(picked.get("lan", "")).strip()
                            source_prefix = str(picked.get("_source_prefix") or "bilibili_view")
                            return FetchResult(
                                site=self.name,
                                url=resolved_url,
                                title=title,
                                author=author,
                                duration_sec=duration_sec,
                                description=description,
                                content_type="subtitle",
                                subtitle_path=str(sub_path),
                                subtitle_source=f"{source_prefix}:{lan}" if lan else source_prefix,
                                warnings=warnings,
                            )
                    except Exception as exc:
                        warnings.append(f"Subtitle download failed, continuing fallback: {exc}")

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
            audio_path = out_dir / f"audio_dl_{uuid4().hex[:8]}.m4a"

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
                audio_path.unlink(missing_ok=True)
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
