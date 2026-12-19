import pytest

from adapters.bilibili import BilibiliAdapter
from common import clean_bilibili_subtitle_json, clean_vtt_or_srt, pick_preferred_lang


@pytest.mark.parametrize("raw", [
    "WEBVTT\n\n1\n00:01.000 --> 00:03.000 align:start\n2026\n\n"
    "2\n00:03.000 --> 00:05.000\n42",
    "1\r\n00:00:01,000 --> 00:00:03,000\r\n2026\r\n\r\n"
    "2\r\n00:00:03,000 --> 00:00:05,000\r\n42",
])
def test_only_cue_indices_are_removed(raw):
    assert clean_vtt_or_srt(raw) == "[00:01] 2026\n[00:03] 42"


def test_numeric_text_before_blank_line_and_unnumbered_cue():
    raw = "00:00.000 --> 00:01.000\n42\n\n00:01.000 --> 00:02.000\n<b>A &amp; B</b>"
    assert clean_vtt_or_srt(raw) == "[00:00] 42\n[00:01] A & B"


def test_bilibili_json_skips_blank_lines_and_formats_timestamps():
    data = {"body": [
        {"from": 1.9, "content": " 你好 "},
        {"from": 2, "content": " "},
        {"from": 3661.5, "content": "2026"},
    ]}
    assert clean_bilibili_subtitle_json(data) == "[00:01] 你好\n[01:01:01] 2026"


def test_bilibili_prefers_valid_manual_then_ai_in_requested_language():
    adapter = BilibiliAdapter()
    english = {"lan": "en", "subtitle_url": "//example.test/en"}
    auto = {"lan": "ai-zh", "subtitle_url": "//example.test/ai"}
    manual = {"lan": "zh-CN", "subtitle_url": "//example.test/zh"}
    tracks = [english, auto, manual]
    preferred = ["ZH_cn", "en"]
    assert adapter._pick_subtitle(tracks, preferred) == manual
    manual["subtitle_url"] = " "
    assert adapter._pick_subtitle(tracks, preferred) == auto
    assert adapter._pick_subtitle(tracks, ["en"]) == english
    assert adapter._pick_subtitle([manual], preferred) is None


@pytest.mark.parametrize("preferred,expected", [
    (["en", "ZH_cn"], "zh-CN"),
    (["zh-Hans"], "zh-CN"),
    (["en"], "en-US"),
    (["ja"], None),
])
def test_exact_language_before_primary_subtag(preferred, expected):
    assert pick_preferred_lang(["en-US", "zh-CN"], preferred) == expected
