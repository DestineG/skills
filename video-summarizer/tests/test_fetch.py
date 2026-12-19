import io
import json
from pathlib import Path
import sys

import pytest

import fetch
from adapters import generic_ytdlp
from common import FetchOptions, FetchResult


URL = "https://example.test/video"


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
    audio = tmp_path / "audio.m4a"

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options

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
                audio.write_bytes(b"audio")
            return {"title": "test"}

        def prepare_filename(self, info):
            return str(audio)

    monkeypatch.setattr(generic_ytdlp.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    result = generic_ytdlp.GenericYtDlpAdapter().fetch(URL, FetchOptions(out_dir=str(tmp_path)))

    assert other_track.read_text(encoding="utf-8") == "keep"
    if mode == "valid":
        assert result.content_type == "subtitle"
        assert Path(result.subtitle_path).read_text(encoding="utf-8") == "[00:01] 42"
        assert set(tmp_path.iterdir()) == {other_track, tmp_path / "subtitle.txt"}
    else:
        assert result.content_type == "audio"
        assert set(tmp_path.iterdir()) == {other_track, audio}
        if mode == "failed":
            assert "interrupted probe" in result.warnings[0]
        else:
            assert not result.warnings
