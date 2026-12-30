import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

import pytest

import common
import fetch
from adapters import bilibili, generic_ytdlp, youtube
from common import (
    FetchOptions,
    FetchResult,
    UnavailablePageError,
    build_ytdlp_outtmpl,
    isolated_cookiefile,
)


URL = "https://example.test/video"
YT_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@pytest.mark.parametrize("failure", [False, True])
def test_cli_writes_utf8_json_on_cp936_streams(tmp_path, monkeypatch, failure):
    title = "中文・こんにちは 🎥 𠮷"

    def fake_fetch(url, opts):
        if failure:
            raise RuntimeError(title)
        return FetchResult("generic", url, title, "作者", 10, "", "subtitle")

    monkeypatch.setattr(fetch.ADAPTER_BY_NAME["generic"], "fetch", fake_fetch)
    monkeypatch.setattr(sys, "argv", ["fetch.py", URL, "--site", "generic", "--out-dir", str(tmp_path)])
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp936", write_through=True)
    stderr = io.TextIOWrapper(io.BytesIO(), encoding="gbk", write_through=True)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    assert fetch.main() == (1 if failure else 0)
    output, unused = (stderr, stdout) if failure else (stdout, stderr)
    raw = output.buffer.getvalue()
    assert title.encode("utf-8") in raw
    assert json.loads(raw.decode("utf-8"))["error" if failure else "title"] == title
    assert unused.buffer.getvalue() == b""
    assert stdout.errors == stderr.errors == "replace"


@pytest.mark.parametrize("mode", ["empty", "failed", "valid"])
def test_generic_cleans_all_temporary_subtitles(tmp_path, monkeypatch, mode):
    other_track = tmp_path / "sub.other.srt"
    existing_audio = tmp_path / "audio.mp3"
    existing_audio.write_bytes(b"unrelated-audio")
    existing_sub = tmp_path / "subtitle.txt"
    existing_sub.write_text("preexisting-subtitle", encoding="utf-8")

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
            self._audio_path: Path | None = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            if self.options.get("skip_download"):
                other_track.write_text("keep", encoding="utf-8")
                content = "00:01.000 --> 00:02.000\n42" if mode == "valid" else ""
                for ext in ("en.vtt", "zh.srt"):
                    path = Path(self.options["outtmpl"] % {"ext": ext})
                    path.write_text(content, encoding="utf-8")
                if mode == "failed":
                    raise RuntimeError("interrupted probe")
            else:
                self._audio_path = Path(self.options["outtmpl"] % {"ext": "m4a"})
                self._audio_path.write_bytes(b"audio")
            return {"title": "test"}

        def prepare_filename(self, info):
            return str(self._audio_path)

    monkeypatch.setattr(generic_ytdlp.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    result = generic_ytdlp.GenericYtDlpAdapter().fetch(URL, FetchOptions(out_dir=str(tmp_path)))

    assert other_track.read_text(encoding="utf-8") == "keep"
    assert existing_audio.read_bytes() == b"unrelated-audio"
    assert existing_sub.read_text(encoding="utf-8") == "preexisting-subtitle"
    if mode == "valid":
        assert result.content_type == "subtitle"
        sub_file = Path(result.subtitle_path)
        assert sub_file.parent == tmp_path
        assert sub_file.name.startswith("subtitle_") and sub_file.suffix == ".txt"
        assert sub_file.read_text(encoding="utf-8") == "[00:01] 42"
        assert set(tmp_path.iterdir()) == {other_track, existing_audio, existing_sub, sub_file}
    else:
        assert result.content_type == "audio"
        downloaded = Path(result.audio_path)
        assert downloaded.parent == tmp_path
        assert downloaded.name.startswith("audio_dl_")
        assert set(tmp_path.iterdir()) == {other_track, existing_audio, existing_sub, downloaded}
        if mode == "failed":
            assert "interrupted probe" in result.warnings[0]
        else:
            assert not result.warnings


@pytest.mark.parametrize("mode", ["valid", "empty", "failed"])
def test_youtube_ytdlp_subtitles_unique_prefix_preserves_existing_files(tmp_path, monkeypatch, mode):
    pre_vtt = tmp_path / "yt_sub.vtt"
    pre_en = tmp_path / "yt_sub.en.vtt"
    pre_other = tmp_path / "yt_sub_keep.srt"
    pre_vtt.write_text("00:00.000 --> 00:01.000\nstale vtt", encoding="utf-8")
    pre_en.write_text("00:00.000 --> 00:01.000\nstale en", encoding="utf-8")
    pre_other.write_text("00:00.000 --> 00:01.000\nkeep me", encoding="utf-8")

    seen_outtmpls: list[str] = []

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            outtmpl = self.options["outtmpl"]
            seen_outtmpls.append(outtmpl)
            path = Path(outtmpl % {"ext": "en.vtt"})
            if mode == "valid":
                path.write_text("WEBVTT\n\n00:05.000 --> 00:06.000\nfresh cue", encoding="utf-8")
            else:
                path.write_text("WEBVTT\n\n", encoding="utf-8")
            if mode == "failed":
                raise RuntimeError("yt-dlp sub failure")
            return {}

    monkeypatch.setattr(youtube.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    adapter = youtube.YouTubeAdapter()
    info = {"subtitles": {"en": [{"ext": "vtt"}]}}
    opts = FetchOptions(out_dir=str(tmp_path), lang=["en"])

    if mode == "failed":
        with pytest.raises(RuntimeError, match="yt-dlp sub failure"):
            adapter._try_ytdlp_subtitles(YT_URL, info, opts, tmp_path)
    else:
        res = adapter._try_ytdlp_subtitles(YT_URL, info, opts, tmp_path)
        if mode == "valid":
            assert res == ("[00:05] fresh cue", "youtube_ytdlp:manual:en")
        else:
            assert res is None

    assert len(seen_outtmpls) == 1
    assert Path(seen_outtmpls[0]).name.startswith("yt_sub_")
    assert pre_vtt.read_text(encoding="utf-8") == "00:00.000 --> 00:01.000\nstale vtt"
    assert pre_en.read_text(encoding="utf-8") == "00:00.000 --> 00:01.000\nstale en"
    assert pre_other.read_text(encoding="utf-8") == "00:00.000 --> 00:01.000\nkeep me"
    assert set(tmp_path.iterdir()) == {pre_vtt, pre_en, pre_other}


@pytest.mark.parametrize("adapter_name", ["youtube", "generic"])
@pytest.mark.parametrize("download_succeeds", [True, False])
def test_audio_download_unique_prefix_never_touches_existing_audio(
    tmp_path, monkeypatch, adapter_name, download_succeeds
):
    existing_mp3 = tmp_path / "audio.mp3"
    existing_m4a = tmp_path / "audio.m4a"
    existing_mp3.write_bytes(b"preexisting-mp3")
    existing_m4a.write_bytes(b"preexisting-m4a")

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
            self._created: Path | None = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            if not download:
                return {"id": "dQw4w9WgXcQ", "title": "demo", "duration": 10}
            if download_succeeds:
                self._created = Path(self.options["outtmpl"] % {"ext": "webm"})
                self._created.write_bytes(b"fresh-download")
            return {"id": "dQw4w9WgXcQ", "title": "demo", "duration": 10}

        def prepare_filename(self, info):
            if self._created is not None:
                return str(self._created)
            # Even if yt-dlp returns a path matching a pre-existing unrelated audio file,
            # the adapter must never accept or delete it.
            return str(existing_m4a)

    opts = FetchOptions(out_dir=str(tmp_path), force_audio=True)
    if adapter_name == "youtube":
        monkeypatch.setattr(youtube.yt_dlp, "YoutubeDL", FakeYoutubeDL)
        adapter = youtube.YouTubeAdapter()
        target_url = YT_URL
    else:
        monkeypatch.setattr(generic_ytdlp.yt_dlp, "YoutubeDL", FakeYoutubeDL)
        adapter = generic_ytdlp.GenericYtDlpAdapter()
        target_url = URL

    if download_succeeds:
        result = adapter.fetch(target_url, opts)
        assert result.content_type == "audio"
        downloaded = Path(result.audio_path)
        assert downloaded.parent == tmp_path
        assert downloaded.name.startswith("audio_dl_")
        assert downloaded.read_bytes() == b"fresh-download"
        assert set(tmp_path.iterdir()) == {existing_mp3, existing_m4a, downloaded}
    else:
        with pytest.raises(RuntimeError):
            adapter.fetch(target_url, opts)
        assert set(tmp_path.iterdir()) == {existing_mp3, existing_m4a}

    assert existing_mp3.read_bytes() == b"preexisting-mp3"
    assert existing_m4a.read_bytes() == b"preexisting-m4a"


@pytest.mark.parametrize(
    "tracks,langs,expected",
    [
        (
            {
                "en.vtt": "WEBVTT\n\n00:01.000 --> 00:02.000\nEnglish line",
                "zh-Hans.vtt": "WEBVTT\n\n00:01.000 --> 00:02.000\n中文优先",
            },
            ["zh-Hans", "zh-CN", "zh", "en"],
            "[00:01] 中文优先",
        ),
        (
            {
                "en.vtt": "WEBVTT\n\n00:01.000 --> 00:02.000\nEnglish fallback",
                "zh-Hans.vtt": "WEBVTT\n\n",
                "zh-CN.srt": "1\n00:00:02,000 --> 00:00:03,000\n简体中文",
            },
            ["zh-Hans", "zh-CN", "zh", "en"],
            "[00:02] 简体中文",
        ),
        (
            {
                "en.vtt": "WEBVTT\n\n00:03.000 --> 00:04.000\nEnglish after empty zh",
                "zh-Hans.vtt": "WEBVTT\n\nKind: captions\nLanguage: zh-Hans\n",
            },
            ["zh-Hans", "zh-CN", "zh", "en"],
            "[00:03] English after empty zh",
        ),
    ],
)
def test_generic_subtitles_honor_lang_preference_and_skip_empty_track(
    tmp_path, monkeypatch, tracks, langs, expected
):
    unrelated = tmp_path / "gen_sub.vtt"
    unrelated.write_text("00:00.000 --> 00:01.000\nunrelated", encoding="utf-8")

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            for ext, body in tracks.items():
                path = Path(self.options["outtmpl"] % {"ext": ext})
                path.write_text(body, encoding="utf-8")
            return {"title": "multi-lang"}

    monkeypatch.setattr(generic_ytdlp.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    result = generic_ytdlp.GenericYtDlpAdapter().fetch(
        URL, FetchOptions(out_dir=str(tmp_path), lang=langs)
    )

    assert result.content_type == "subtitle"
    sub_file = Path(result.subtitle_path)
    assert sub_file.parent == tmp_path
    assert sub_file.name.startswith("subtitle_") and sub_file.suffix == ".txt"
    assert sub_file.read_text(encoding="utf-8") == expected
    assert unrelated.read_text(encoding="utf-8") == "00:00.000 --> 00:01.000\nunrelated"
    assert set(tmp_path.iterdir()) == {unrelated, sub_file}


def test_generic_subtitles_format_and_primary_subtag_matching(tmp_path, monkeypatch):
    from yt_dlp.utils import orderedSet_from_options

    captured_opts: dict = {}
    matched_langs: list[str] = []

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
            captured_opts.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            available = ("fr", "en-US", "de")
            requested = orderedSet_from_options(
                self.options["subtitleslangs"],
                {"all": available},
                use_regex=True,
            )
            matched_langs.extend(requested)
            for lang in requested:
                path = Path(self.options["outtmpl"] % {"ext": f"{lang}.vtt"})
                path.write_text(
                    f"WEBVTT\n\n00:01.000 --> 00:02.000\nMatched {lang}",
                    encoding="utf-8",
                )
            return {"title": "subtag-demo"}

    monkeypatch.setattr(generic_ytdlp.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    result = generic_ytdlp.GenericYtDlpAdapter().fetch(
        URL, FetchOptions(out_dir=str(tmp_path), lang=["en"])
    )

    assert captured_opts["subtitlesformat"] == "vtt/srt/best"
    assert matched_langs == ["en-US"]
    assert result.content_type == "subtitle"
    assert Path(result.subtitle_path).read_text(encoding="utf-8") == "[00:01] Matched en-US"


def test_cli_audio_download_and_compress_preserves_preexisting_audio_mp3(tmp_path, monkeypatch):
    import subprocess
    import imageio_ffmpeg

    existing_mp3 = tmp_path / "audio.mp3"
    existing_mp3.write_bytes(b"keep-my-preexisting-mp3")

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
            self._created: Path | None = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            self._created = Path(self.options["outtmpl"] % {"ext": "webm"})
            self._created.write_bytes(b"downloaded-webm-audio")
            return {"title": "cli-compress-demo", "duration": 12}

        def prepare_filename(self, info):
            return str(self._created)

    def fake_ffmpeg_run(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"compressed-mp3")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(generic_ytdlp.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(imageio_ffmpeg, "get_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", fake_ffmpeg_run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["fetch.py", URL, "--site", "generic", "--force-audio", "--out-dir", str(tmp_path)],
    )
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
    stderr = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    assert fetch.main() == 0
    assert stderr.buffer.getvalue() == b""
    payload = json.loads(stdout.buffer.getvalue().decode("utf-8"))
    out_audio = Path(payload["audio_path"])
    assert payload["content_type"] == "audio"
    assert payload["audio_compressed"] is True
    assert out_audio.parent == tmp_path
    assert out_audio.name.startswith("audio_dl_")
    assert out_audio.suffix == ".mp3"
    assert out_audio.read_bytes() == b"compressed-mp3"
    assert existing_mp3.read_bytes() == b"keep-my-preexisting-mp3"
    assert set(tmp_path.iterdir()) == {existing_mp3, out_audio}


@pytest.mark.parametrize("via_api", [True, False])
def test_youtube_unique_subtitle_preserves_preexisting_subtitle_txt(tmp_path, monkeypatch, via_api):
    existing_sub = tmp_path / "subtitle.txt"
    existing_sub.write_text("keep-existing-yt-sub", encoding="utf-8")

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            return {"id": "dQw4w9WgXcQ", "title": "yt-demo", "duration": 10}

    adapter = youtube.YouTubeAdapter()
    monkeypatch.setattr(youtube.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    if via_api:
        monkeypatch.setattr(
            adapter,
            "_try_transcript_api",
            lambda vid, langs, proxy: ("[00:01] from api", "youtube_transcript_api:manual:en"),
        )
    else:
        monkeypatch.setattr(adapter, "_try_transcript_api", lambda vid, langs, proxy: None)
        monkeypatch.setattr(
            adapter,
            "_try_ytdlp_subtitles",
            lambda url, info, opts, out_dir: ("[00:02] from ytdlp", "youtube_ytdlp:manual:en"),
        )

    result = adapter.fetch(YT_URL, FetchOptions(out_dir=str(tmp_path)))
    sub_file = Path(result.subtitle_path)
    assert result.content_type == "subtitle"
    assert sub_file.parent == tmp_path
    assert sub_file.name.startswith("subtitle_") and sub_file.suffix == ".txt"
    assert sub_file != existing_sub
    assert existing_sub.read_text(encoding="utf-8") == "keep-existing-yt-sub"
    assert set(tmp_path.iterdir()) == {existing_sub, sub_file}


@pytest.mark.parametrize("mode", ["subtitle", "audio"])
def test_bilibili_unique_outputs_preserve_preexisting_files(tmp_path, monkeypatch, mode):
    existing_sub = tmp_path / "subtitle.txt"
    existing_m4a = tmp_path / "audio.m4a"
    existing_mp3 = tmp_path / "audio.mp3"
    existing_sub.write_text("keep-existing-bili-sub", encoding="utf-8")
    existing_m4a.write_bytes(b"keep-existing-bili-m4a")
    existing_mp3.write_bytes(b"keep-existing-bili-mp3")

    class FakeResp:
        def __init__(self, payload=None, chunks=None):
            self._payload = payload
            self._chunks = chunks or []

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_bytes(self, chunk_size=65536):
            yield from self._chunks

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kwargs):
            if "/x/web-interface/view" in url:
                sub_items = (
                    [{"lan": "zh-CN", "subtitle_url": "https://sub.example.test/zh.json"}]
                    if mode == "subtitle"
                    else []
                )
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "bvid": "BV1xx411c7mD",
                            "aid": 123,
                            "cid": 456,
                            "title": "bili-demo",
                            "owner": {"name": "up"},
                            "duration": 30,
                            "desc": "",
                            "subtitle": {"list": sub_items},
                        },
                    }
                )
            if "/x/web-interface/nav" in url:
                return FakeResp({"code": 0, "data": {"isLogin": False, "wbi_img": {}}})
            if "sub.example.test" in url:
                return FakeResp({"body": [{"from": 1.0, "content": "你好世界"}]})
            if "/x/player/playurl" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "dash": {
                                "audio": [
                                    {
                                        "bandwidth": 32000,
                                        "baseUrl": "https://cdn.example.test/a.m4a",
                                        "backupUrl": [],
                                    }
                                ]
                            }
                        },
                    }
                )
            raise AssertionError(f"Unexpected URL: {url}")

        def stream(self, method, url, **kwargs):
            return FakeResp(chunks=[b"fresh-bili-m4a"])

    monkeypatch.setattr(bilibili.httpx, "Client", FakeClient)
    adapter = bilibili.BilibiliAdapter()
    opts = FetchOptions(out_dir=str(tmp_path), force_audio=(mode == "audio"))
    result = adapter.fetch("https://www.bilibili.com/video/BV1xx411c7mD/", opts)

    assert existing_sub.read_text(encoding="utf-8") == "keep-existing-bili-sub"
    assert existing_m4a.read_bytes() == b"keep-existing-bili-m4a"
    assert existing_mp3.read_bytes() == b"keep-existing-bili-mp3"
    if mode == "subtitle":
        assert result.content_type == "subtitle"
        sub_file = Path(result.subtitle_path)
        assert sub_file.parent == tmp_path
        assert sub_file.name.startswith("subtitle_") and sub_file.suffix == ".txt"
        assert sub_file.read_text(encoding="utf-8") == "[00:01] 你好世界"
        assert set(tmp_path.iterdir()) == {existing_sub, existing_m4a, existing_mp3, sub_file}
    else:
        assert result.content_type == "audio"
        dl_file = Path(result.audio_path)
        assert dl_file.parent == tmp_path
        assert dl_file.name.startswith("audio_dl_") and dl_file.suffix == ".m4a"
        assert dl_file.read_bytes() == b"fresh-bili-m4a"
        assert set(tmp_path.iterdir()) == {existing_sub, existing_m4a, existing_mp3, dl_file}


@pytest.mark.parametrize("adapter_name", ["youtube", "generic"])
@pytest.mark.parametrize("should_fail", [False, True])
def test_ytdlp_adapters_isolate_cookies_disable_cache_and_escape_out_dir(
    tmp_path, monkeypatch, adapter_name, should_fail
):
    monkeypatch.setenv("YTDLP_OUT_INJECT", "SHOULD_NOT_EXPAND")
    tricky_out = tmp_path / "out_%(id)s_100%_$YTDLP_OUT_INJECT"
    tricky_out.mkdir()

    orig_cookies = tmp_path / "readonly_cookies.txt"
    orig_body = "# Netscape HTTP Cookie File\n.example.test\tTRUE\t/\tFALSE\t0\tsid\tsecret\n"
    orig_cookies.write_text(orig_body, encoding="utf-8")

    real_ydl_cls = youtube.yt_dlp.YoutubeDL
    seen_opts: list[dict] = []
    seen_prepared_dirs: list[Path] = []

    class InspectingYoutubeDL:
        def __init__(self, options):
            self.options = dict(options)
            seen_opts.append(self.options)
            self._created: Path | None = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            # Simulate real yt-dlp saving/mutating cookiefile on context-manager exit.
            ck = self.options.get("cookiefile")
            if ck:
                Path(ck).write_text("# mutated-by-ytdlp-on-exit\n", encoding="utf-8")

        def extract_info(self, url, download):
            assert self.options.get("cachedir") is False
            ck = self.options.get("cookiefile")
            assert ck is not None
            assert Path(ck).resolve() != orig_cookies.resolve()
            assert Path(ck).read_text(encoding="utf-8") == orig_body
            if not download:
                return {"id": "dQw4w9WgXcQ", "title": "demo", "duration": 10}
            if should_fail:
                raise RuntimeError("simulated download failure")
            with real_ydl_cls(
                {"quiet": True, "cachedir": False, "outtmpl": self.options["outtmpl"]}
            ) as real_ydl:
                prepared = Path(
                    real_ydl.prepare_filename({"id": "VID999", "ext": "m4a", "title": "t"})
                )
            seen_prepared_dirs.append(prepared.parent)
            prepared.write_bytes(b"escaped-audio")
            self._created = prepared
            return {"id": "VID999", "title": "demo", "duration": 10, "ext": "m4a"}

        def prepare_filename(self, info):
            return str(self._created)

    opts = FetchOptions(
        out_dir=str(tricky_out),
        force_audio=True,
        cookies=str(orig_cookies),
    )
    if adapter_name == "youtube":
        monkeypatch.setattr(youtube.yt_dlp, "YoutubeDL", InspectingYoutubeDL)
        adapter = youtube.YouTubeAdapter()
        target_url = YT_URL
    else:
        monkeypatch.setattr(generic_ytdlp.yt_dlp, "YoutubeDL", InspectingYoutubeDL)
        adapter = generic_ytdlp.GenericYtDlpAdapter()
        target_url = URL

    if should_fail:
        with pytest.raises(RuntimeError, match="simulated download failure"):
            adapter.fetch(target_url, opts)
    else:
        result = adapter.fetch(target_url, opts)
        assert result.content_type == "audio"
        audio_path = Path(result.audio_path)
        assert audio_path.parent.resolve() == tricky_out.resolve()
        assert audio_path.read_bytes() == b"escaped-audio"
        assert seen_prepared_dirs == [tricky_out.resolve()]

    # Original cookies file must NEVER be mutated, and isolated temp cookiefile must be cleaned up.
    assert orig_cookies.read_text(encoding="utf-8") == orig_body
    assert seen_opts
    for captured in seen_opts:
        assert captured.get("cachedir") is False
        ck_path = Path(captured["cookiefile"])
        assert ck_path.resolve() != orig_cookies.resolve()
        assert not ck_path.exists()


@pytest.mark.parametrize(
    "dir_name",
    [
        "cash$_%TEST_PATH%",
        "out_$a_%ENV%",
        "out_%(FOO)s_$FOO_%FOO%",
        "%FOO%_$FOO",
    ],
)
def test_build_ytdlp_outtmpl_preserves_mixed_dollar_and_percent_order(
    tmp_path, monkeypatch, dir_name
):
    monkeypatch.setenv("TEST_PATH", "EXPANDED_TEST")
    monkeypatch.setenv("ENV", "EXPANDED_ENV")
    monkeypatch.setenv("FOO", "EXPANDED_FOO")
    monkeypatch.setenv("a", "EXPANDED_A")

    tricky_dir = tmp_path / dir_name
    tricky_dir.mkdir()
    tmpl = build_ytdlp_outtmpl(tricky_dir, "audio_dl_deadbeef.%(ext)s")

    with youtube.yt_dlp.YoutubeDL({"quiet": True, "cachedir": False, "outtmpl": tmpl}) as ydl:
        prepared = Path(
            ydl.prepare_filename(
                {"id": "VID1", "ext": "m4a", "title": "Title", "FOO": "TMPL_FOO"}
            )
        )

    assert prepared.parent == tricky_dir.resolve()
    assert prepared.name == "audio_dl_deadbeef.m4a"


def test_isolated_cookiefile_resolves_tilde_enforces_safe_dir_and_fails_closed(
    tmp_path, monkeypatch
):
    orig = tmp_path / "src_cookies.txt"
    orig_bytes = b"# Netscape HTTP Cookie File\n.example.test\tTRUE\t/\tFALSE\t0\tsid\tval\n"
    orig.write_bytes(orig_bytes)

    # 1. Relative ~work directory resolves to an absolute non-tilde path and cleans up.
    monkeypatch.chdir(tmp_path)
    rel_tilde = Path("~work")
    with isolated_cookiefile(str(orig), rel_tilde) as ck:
        assert ck is not None
        assert not ck.startswith("~")
        ck_path = Path(ck)
        assert ck_path.is_absolute()
        assert ck_path.parent == (tmp_path / "~work").resolve()
        assert ck_path.read_bytes() == orig_bytes
        if os.name != "nt":
            assert stat.S_IMODE(ck_path.stat().st_mode) == 0o600
    assert not ck_path.exists()

    # 2. '$'/'%' out_dir with '$'/'%' poisoned default temp falls back to a safe temp dir.
    tricky_out = tmp_path / "cash$_%TEST_PATH%"
    poisoned_tmp = tmp_path / "tmp_$BAD_%BAD%"
    safe_tmp = tmp_path / "safe_fallback_tmp"
    poisoned_tmp.mkdir()
    safe_tmp.mkdir()
    monkeypatch.setattr(common, "_cookie_fallback_temp_dirs", lambda: [poisoned_tmp, safe_tmp])
    with isolated_cookiefile(str(orig), tricky_out) as ck:
        assert ck is not None
        assert "$" not in ck and "%" not in ck
        ck_path = Path(ck)
        assert ck_path.parent == safe_tmp.resolve()
        assert ck_path.read_bytes() == orig_bytes
    assert not ck_path.exists()

    # 3. Fail closed with RuntimeError if no writable temp dir without '$'/'%' exists.
    monkeypatch.setattr(common, "_cookie_fallback_temp_dirs", lambda: [poisoned_tmp])
    with pytest.raises(RuntimeError, match="no writable temp directory"):
        with isolated_cookiefile(str(orig), tricky_out):
            pass


def test_bilibili_cookie_load_error_sanitizes_raw_cookie_payload(tmp_path, monkeypatch):
    import http.cookiejar

    monkeypatch.delenv("BILIBILI_SESSDATA", raising=False)

    marker = "bili-cookie-row-marker-987654"
    bad_cookie = tmp_path / "malformed_cookies.txt"
    bad_cookie.write_text(
        f"# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\t{marker}\n",
        encoding="utf-8",
    )

    # Confirm raw MozillaCookieJar.load() actually leaks both a UserWarning and the offending row.
    with pytest.warns(UserWarning), pytest.raises(http.cookiejar.LoadError) as raw_exc:
        http.cookiejar.MozillaCookieJar(str(bad_cookie)).load(
            ignore_discard=True, ignore_expires=True
        )
    assert marker in str(raw_exc.value)

    adapter = bilibili.BilibiliAdapter()
    warnings: list[str] = []
    cookies, has_sessdata = adapter._load_cookies(
        FetchOptions(out_dir=str(tmp_path), cookies=str(bad_cookie)),
        warnings,
    )

    assert not has_sessdata
    assert len(list(cookies.jar)) == 0
    assert len(warnings) == 1
    assert warnings[0] == "Could not load cookies file (LoadError); continuing without cookies."
    assert marker not in warnings[0]
    assert str(bad_cookie) not in warnings[0]


@pytest.mark.parametrize(
    "langs,expected_source,expected_text",
    [
        (["zh-Hans", "zh-CN", "zh", "en"], "bilibili_view:zh-CN", "[00:01] 人工中文字幕"),
        (["ai-zh", "zh"], "bilibili_wbi:ai-zh", "[00:01] AI中文字幕"),
    ],
)
def test_bilibili_ranks_wbi_and_public_view_subtitles_together(
    tmp_path, monkeypatch, langs, expected_source, expected_text
):
    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kwargs):
            if "/x/web-interface/view" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "bvid": "BV1xx411c7mD",
                            "aid": 123,
                            "cid": 456,
                            "title": "bili-rank-demo",
                            "owner": {"name": "up"},
                            "duration": 30,
                            "desc": "",
                            "subtitle": {
                                "list": [
                                    {
                                        "lan": "zh-CN",
                                        "subtitle_url": "https://sub.example.test/view_manual.json",
                                    }
                                ]
                            },
                        },
                    }
                )
            if "/x/web-interface/nav" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "isLogin": True,
                            "wbi_img": {
                                "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                                "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                            },
                        },
                    }
                )
            if "/x/player/wbi/v2" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "subtitle": {
                                "subtitles": [
                                    {
                                        "lan": "ai-zh",
                                        "subtitle_url": "https://sub.example.test/wbi_ai.json",
                                    }
                                ]
                            }
                        },
                    }
                )
            if "view_manual.json" in url:
                return FakeResp({"body": [{"from": 1.0, "content": "人工中文字幕"}]})
            if "wbi_ai.json" in url:
                return FakeResp({"body": [{"from": 1.0, "content": "AI中文字幕"}]})
            raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(bilibili.httpx, "Client", FakeClient)
    result = bilibili.BilibiliAdapter().fetch(
        "https://www.bilibili.com/video/BV1xx411c7mD/",
        FetchOptions(out_dir=str(tmp_path), lang=langs),
    )

    assert result.content_type == "subtitle"
    assert result.subtitle_source == expected_source
    assert Path(result.subtitle_path).read_text(encoding="utf-8") == expected_text


def test_bilibili_cookie_shifted_column_suppresses_cookiejar_userwarning_leak(
    tmp_path, monkeypatch, capfd
):
    import subprocess
    import warnings as py_warnings

    monkeypatch.delenv("BILIBILI_SESSDATA", raising=False)

    marker = "shifted-column-marker-998877"
    bad_cookie = tmp_path / "shifted_cookies.txt"
    bad_cookie.write_text(
        f"# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t{marker}\tname\tval\n",
        encoding="utf-8",
    )

    # 1. In-process check: zero Python UserWarning emitted and zero stderr leakage.
    adapter = bilibili.BilibiliAdapter()
    load_warnings: list[str] = []
    with py_warnings.catch_warnings(record=True) as recorded:
        py_warnings.simplefilter("always")
        cookies, has_sessdata = adapter._load_cookies(
            FetchOptions(out_dir=str(tmp_path), cookies=str(bad_cookie)),
            load_warnings,
        )
    captured = capfd.readouterr()
    assert recorded == []
    assert captured.err == ""
    assert not has_sessdata
    assert len(list(cookies.jar)) == 0
    assert load_warnings == ["Could not load cookies file (LoadError); continuing without cookies."]
    assert marker not in load_warnings[0]

    # 2. Subprocess check: confirm real stderr stays completely empty (no http.cookiejar bug! leak).
    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    probe = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(scripts_dir)!r})\n"
        "from adapters.bilibili import BilibiliAdapter\n"
        "from common import FetchOptions\n"
        "warns = []\n"
        f"cookies, has_s = BilibiliAdapter()._load_cookies(FetchOptions(out_dir={str(tmp_path)!r}, cookies={str(bad_cookie)!r}), warns)\n"
        "print(json.dumps({'has_sessdata': has_s, 'count': len(list(cookies.jar)), 'warnings': warns}))\n"
    )
    env = {k: v for k, v in os.environ.items() if k.upper() != "BILIBILI_SESSDATA"}
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    assert marker not in proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["has_sessdata"] is False
    assert payload["count"] == 0
    assert payload["warnings"] == [
        "Could not load cookies file (LoadError); continuing without cookies."
    ]


@pytest.mark.parametrize("case", ["p2_ignores_p1_view", "p2_uses_matching_cid", "null_view_subtitle", "non_dict_entries"])
def test_bilibili_view_subtitle_cid_scoping_and_null_safety(tmp_path, monkeypatch, case):
    monkeypatch.delenv("BILIBILI_SESSDATA", raising=False)
    requested_urls: list[str] = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kwargs):
            requested_urls.append(url)
            if "/x/web-interface/view" in url:
                if case == "p2_ignores_p1_view":
                    subtitle_field = {
                        "list": [
                            {
                                "lan": "zh-CN",
                                "subtitle_url": "https://sub.example.test/p1_manual.json",
                            }
                        ]
                    }
                elif case == "p2_uses_matching_cid":
                    subtitle_field = {
                        "list": [
                            {
                                "lan": "zh-CN",
                                "subtitle_url": "https://sub.example.test/p1_no_cid.json",
                            },
                            {
                                "cid": 100,
                                "lan": "zh-CN",
                                "subtitle_url": "https://sub.example.test/p1_explicit_cid.json",
                            },
                            {
                                "cid": 200,
                                "lan": "zh-CN",
                                "subtitle_url": "https://sub.example.test/p2_explicit_cid.json",
                            },
                        ]
                    }
                elif case == "null_view_subtitle":
                    subtitle_field = None
                else:
                    subtitle_field = {
                        "list": [
                            None,
                            "bad-entry",
                            123,
                            {
                                "lan": "zh-CN",
                                "subtitle_url": "https://sub.example.test/p1_valid_after_junk.json",
                            },
                        ]
                    }
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "bvid": "BV1xx411c7mD",
                            "aid": 123,
                            "cid": 100,
                            "title": "multi-part-demo",
                            "owner": {"name": "up"},
                            "duration": 60,
                            "desc": "",
                            "pages": [
                                {"cid": 100, "part": "Part1", "duration": 30},
                                {"cid": 200, "part": "Part2", "duration": 30},
                            ],
                            "subtitle": subtitle_field,
                        },
                    }
                )
            if "/x/web-interface/nav" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "isLogin": True,
                            "wbi_img": {
                                "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                                "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                            },
                        },
                    }
                )
            if "/x/player/wbi/v2" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "subtitle": {
                                "subtitles": [
                                    {
                                        "lan": "ai-zh",
                                        "subtitle_url": "https://sub.example.test/wbi_ai.json",
                                    }
                                ]
                            }
                        },
                    }
                )
            if "p2_explicit_cid.json" in url:
                return FakeResp({"body": [{"from": 2.0, "content": "P2明确CID字幕"}]})
            if "p1_valid_after_junk.json" in url:
                return FakeResp({"body": [{"from": 1.0, "content": "P1有效字幕"}]})
            if "wbi_ai.json" in url:
                return FakeResp({"body": [{"from": 2.0, "content": "WBI_AI字幕"}]})
            return FakeResp({"body": [{"from": 1.0, "content": f"UNEXPECTED:{url}"}]})

    monkeypatch.setattr(bilibili.httpx, "Client", FakeClient)
    target_url = (
        "https://www.bilibili.com/video/BV1xx411c7mD/?p=2"
        if case in ("p2_ignores_p1_view", "p2_uses_matching_cid")
        else "https://www.bilibili.com/video/BV1xx411c7mD/"
    )
    result = bilibili.BilibiliAdapter().fetch(
        target_url,
        FetchOptions(out_dir=str(tmp_path)),
    )

    assert result.content_type == "subtitle"
    assert not any("Subtitle download failed" in w for w in result.warnings)
    text = Path(result.subtitle_path).read_text(encoding="utf-8")
    if case == "p2_ignores_p1_view":
        assert not any("p1_manual.json" in u for u in requested_urls)
        assert any("wbi_ai.json" in u for u in requested_urls)
        assert result.subtitle_source == "bilibili_wbi:ai-zh"
        assert text == "[00:02] WBI_AI字幕"
    elif case == "null_view_subtitle":
        assert any("wbi_ai.json" in u for u in requested_urls)
        assert result.subtitle_source == "bilibili_wbi:ai-zh"
        assert text == "[00:02] WBI_AI字幕"
    elif case == "p2_uses_matching_cid":
        assert not any("p1_no_cid.json" in u for u in requested_urls)
        assert not any("p1_explicit_cid.json" in u for u in requested_urls)
        assert any("p2_explicit_cid.json" in u for u in requested_urls)
        assert result.subtitle_source == "bilibili_view:zh-CN"
        assert text == "[00:02] P2明确CID字幕"
    else:
        assert any("p1_valid_after_junk.json" in u for u in requested_urls)
        assert result.subtitle_source == "bilibili_view:zh-CN"
        assert text == "[00:01] P1有效字幕"


@pytest.mark.parametrize(
    "pages,expected_count",
    [
        ([{"cid": 100, "part": "OnlyPart", "duration": 30}], 1),
        ([], 0),
        (
            [
                {"page": 1, "cid": 100, "part": "Part1", "duration": 30},
                {"page": 3, "cid": 300, "part": "Part3", "duration": 30},
            ],
            2,
        ),
        (
            [
                {"cid": 100, "part": "Part1", "duration": 30},
                None,
                {"cid": 300, "part": "Part3", "duration": 30},
            ],
            2,
        ),
        (
            [
                {"cid": 100, "part": "Part1", "duration": 30},
                {"cid": 0, "part": "BadZeroCid", "duration": 30},
                {"cid": 300, "part": "Part3", "duration": 30},
            ],
            2,
        ),
        (
            [
                {"cid": 100, "part": "Part1", "duration": 30},
                {"cid": -5, "part": "BadNegCid", "duration": 30},
            ],
            1,
        ),
        (
            [
                {"cid": 100, "part": "Part1", "duration": 30},
                {"cid": True, "part": "BadBoolCid", "duration": 30},
            ],
            1,
        ),
    ],
)
def test_bilibili_unavailable_page_raises_runtime_error(tmp_path, monkeypatch, pages, expected_count):
    monkeypatch.delenv("BILIBILI_SESSDATA", raising=False)
    requested_urls: list[str] = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kwargs):
            requested_urls.append(url)
            if "/x/web-interface/view" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "bvid": "BV1xx411c7mD",
                            "aid": 123,
                            "cid": 100,
                            "title": "single-page-demo",
                            "owner": {"name": "up"},
                            "duration": 30,
                            "desc": "",
                            "pages": pages,
                            "subtitle": {
                                "list": [
                                    {
                                        "lan": "zh-CN",
                                        "subtitle_url": "https://sub.example.test/p1_only.json",
                                    }
                                ]
                            },
                        },
                    }
                )
            return FakeResp({"code": 0, "data": {}})

    monkeypatch.setattr(bilibili.httpx, "Client", FakeClient)

    with pytest.raises(
        UnavailablePageError,
        match=rf"Requested Bilibili page p=2 is unavailable \(available pages: {expected_count}\)",
    ):
        bilibili.BilibiliAdapter().fetch(
            "https://www.bilibili.com/video/BV1xx411c7mD/?p=2",
            FetchOptions(out_dir=str(tmp_path)),
        )

    assert len(requested_urls) == 1
    assert "/x/web-interface/view" in requested_urls[0]
    assert not any("p1_only.json" in u for u in requested_urls)
    assert not any("/x/player/" in u for u in requested_urls)


def test_bilibili_preserves_original_page_positions_around_null_entries(tmp_path, monkeypatch):
    monkeypatch.delenv("BILIBILI_SESSDATA", raising=False)
    seen_wbi_cids: list[int] = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kwargs):
            if "/x/web-interface/view" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "bvid": "BV1xx411c7mD",
                            "aid": 123,
                            "cid": 100,
                            "title": "sparse-pages",
                            "owner": {"name": "up"},
                            "duration": 90,
                            "desc": "",
                            "pages": [
                                {"cid": 100, "part": "Part1", "duration": 30},
                                None,
                                {"cid": 300, "part": "Part3", "duration": 30},
                            ],
                        },
                    }
                )
            if "/x/web-interface/nav" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "isLogin": True,
                            "wbi_img": {
                                "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                                "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                            },
                        },
                    }
                )
            if "/x/player/wbi/v2" in url:
                seen_wbi_cids.append(int(kwargs["params"]["cid"]))
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "subtitle": {
                                "subtitles": [
                                    {"lan": "zh-CN", "subtitle_url": "https://sub.example.test/p3.json"}
                                ]
                            }
                        },
                    }
                )
            if "p3.json" in url:
                return FakeResp({"body": [{"from": 3.0, "content": "第三P字幕"}]})
            raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(bilibili.httpx, "Client", FakeClient)
    result = bilibili.BilibiliAdapter().fetch(
        "https://www.bilibili.com/video/BV1xx411c7mD/?p=3",
        FetchOptions(out_dir=str(tmp_path)),
    )
    assert seen_wbi_cids == [300]
    assert result.title == "sparse-pages [P3: Part3]"
    assert Path(result.subtitle_path).read_text(encoding="utf-8") == "[00:03] 第三P字幕"


@pytest.mark.parametrize("bad_page", ["0", "-1"])
def test_bilibili_nonpositive_page_raises_unavailable_page_error(tmp_path, monkeypatch, bad_page):
    monkeypatch.delenv("BILIBILI_SESSDATA", raising=False)
    requested_urls: list[str] = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kwargs):
            requested_urls.append(url)
            raise AssertionError(f"Network request must not run for invalid page p={bad_page}: {url}")

    monkeypatch.setattr(bilibili.httpx, "Client", FakeClient)

    with pytest.raises(
        UnavailablePageError,
        match=rf"Invalid Bilibili page number p={bad_page}",
    ):
        bilibili.BilibiliAdapter().fetch(
            f"https://www.bilibili.com/video/BV1xx411c7mD/?p={bad_page}",
            FetchOptions(out_dir=str(tmp_path)),
        )
    assert requested_urls == []


@pytest.mark.parametrize(
    "query_p,expected_fragment",
    [
        ("0", "Invalid Bilibili page number p=0"),
        ("-1", "Invalid Bilibili page number p=-1"),
        ("2", "Requested Bilibili page p=2 is unavailable (available pages: 2)"),
    ],
)
def test_cli_does_not_fallback_to_generic_on_unavailable_page_error(
    tmp_path, monkeypatch, query_p, expected_fragment
):
    monkeypatch.delenv("BILIBILI_SESSDATA", raising=False)
    generic_called = False

    def fail_if_generic_called(url, opts):
        nonlocal generic_called
        generic_called = True
        raise AssertionError("generic fallback must not run on UnavailablePageError")

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kwargs):
            if "/x/web-interface/view" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "bvid": "BV1xx411c7mD",
                            "aid": 123,
                            "cid": 100,
                            "title": "multi-page-hole",
                            "owner": {"name": "up"},
                            "duration": 60,
                            "desc": "",
                            "pages": [
                                {"cid": 100, "part": "Part1", "duration": 30},
                                None,
                                {"cid": 300, "part": "Part3", "duration": 30},
                            ],
                        },
                    }
                )
            raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(bilibili.httpx, "Client", FakeClient)
    monkeypatch.setattr(fetch.ADAPTER_BY_NAME["generic"], "fetch", fail_if_generic_called)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch.py",
            f"https://www.bilibili.com/video/BV1xx411c7mD/?p={query_p}",
            "--out-dir",
            str(tmp_path),
        ],
    )
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
    stderr = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    assert fetch.main() == 1
    assert not generic_called
    assert stdout.buffer.getvalue() == b""
    payload = json.loads(stderr.buffer.getvalue().decode("utf-8"))
    assert payload["adapter"] == "bilibili"
    assert expected_fragment in payload["error"]


def test_bilibili_p1_rejects_default_cid_belonging_to_other_page(tmp_path, monkeypatch):
    monkeypatch.delenv("BILIBILI_SESSDATA", raising=False)
    requested_urls: list[str] = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, **kwargs):
            requested_urls.append(url)
            if "/x/web-interface/view" in url:
                return FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "bvid": "BV1xx411c7mD",
                            "aid": 123,
                            "cid": 200,
                            "title": "missing-p1",
                            "owner": {"name": "up"},
                            "duration": 60,
                            "desc": "",
                            "pages": [
                                None,
                                {"page": 2, "cid": 200, "part": "Part2", "duration": 60},
                            ],
                        },
                    }
                )
            raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(bilibili.httpx, "Client", FakeClient)
    with pytest.raises(UnavailablePageError, match=r"Requested Bilibili page p=1 is unavailable"):
        bilibili.BilibiliAdapter().fetch(
            "https://www.bilibili.com/video/BV1xx411c7mD/?p=1",
            FetchOptions(out_dir=str(tmp_path)),
        )
    assert len(requested_urls) == 1 and "/x/web-interface/view" in requested_urls[0]
