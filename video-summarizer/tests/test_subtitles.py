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


def test_bilibili_manual_zh_cn_beats_ai_zh_under_default_langs():
    adapter = BilibiliAdapter()
    auto = {"lan": "ai-zh", "subtitle_url": "//example.test/ai-zh"}
    manual_cn = {"lan": "zh-CN", "subtitle_url": "//example.test/zh-cn"}
    manual_zh = {"lan": "zh", "subtitle_url": "//example.test/zh"}
    english = {"lan": "en", "subtitle_url": "//example.test/en"}
    default_langs = ["zh-Hans", "zh-CN", "zh", "en"]

    assert adapter._pick_subtitle([auto, manual_cn, english], default_langs) == manual_cn
    assert adapter._pick_subtitle([auto, manual_zh, english], default_langs) == manual_zh
    assert adapter._pick_subtitle([auto, english], default_langs) == auto


def test_bilibili_manual_regional_variants_beat_implicit_ai_and_honor_explicit_ai():
    adapter = BilibiliAdapter()
    ai_zh = {"lan": "ai-zh", "subtitle_url": "//example.test/ai-zh"}
    ai_en = {"lan": "ai-en", "subtitle_url": "//example.test/ai-en"}
    zh_hant = {"lan": "zh-Hant", "subtitle_url": "//example.test/zh-hant"}
    zh_cn = {"lan": "zh-CN", "subtitle_url": "//example.test/zh-cn"}
    en_us = {"lan": "en-US", "subtitle_url": "//example.test/en-us"}
    english = {"lan": "en", "subtitle_url": "//example.test/en"}
    default_langs = ["zh-Hans", "zh-CN", "zh", "en"]

    # Manual zh-Hant must beat ai-zh AND en under default zh-Hans,zh-CN,zh,en
    assert adapter._pick_subtitle([ai_zh, zh_hant, english], default_langs) == zh_hant
    # Manual zh-CN / zh-Hant must beat ai-zh when caller passes --lang zh
    assert adapter._pick_subtitle([ai_zh, zh_cn, english], ["zh"]) == zh_cn
    assert adapter._pick_subtitle([ai_zh, zh_hant, english], ["zh"]) == zh_hant
    # Manual en-US must beat ai-en when caller passes --lang en
    assert adapter._pick_subtitle([ai_en, en_us], ["en"]) == en_us
    # Explicit ai-zh request ahead of zh must still win
    assert adapter._pick_subtitle([zh_cn, ai_zh], ["ai-zh", "zh"]) == ai_zh
    # ai-zh search must never falsely match ai-en (do not match on "ai" primary subtag)
    assert adapter._pick_subtitle([ai_en, zh_hant], ["zh"]) == zh_hant
    assert adapter._pick_subtitle([ai_en, english], ["zh", "en"]) == english


@pytest.mark.parametrize(
    "raw",
    [
        "Excerpt 00:01.000 --> 00:02.000\nNot a subtitle\n",
        "00:01.000 --> 00:02.000 trailing prose\nNot a subtitle\n",
        "99:99.000 --> 00:00.000\nInvalid clock\n",
        "00:60.000 --> 01:05.000\nInvalid seconds\n",
        "00:05.000 --> 00:02.000\nInverted range\n",
        "00:03.000 --> 00:04.000 line:90%-->00:05.000\nMultiple arrows\n",
    ],
)
def test_vtt_rejects_unanchored_or_invalid_cue_timing_lines(raw):
    assert clean_vtt_or_srt(raw) == ""


def test_vtt_discards_malformed_timing_candidates_and_payload_after_valid_cue():
    raw = (
        "WEBVTT\n\n"
        "00:01.000 --> 00:02.000\n"
        "Valid line one\n"
        "99:99.000 --> 00:00.000\n"
        "Must not inherit 00:01\n"
        "Still malformed payload\n"
        "00:03.000 --> 00:04.000\n"
        "Valid line two\n"
        "Excerpt 00:05.000 --> 00:06.000\n"
        "Must not inherit 00:03\n"
        "2\n"
        "00:09.000 --> 00:02.000\n"
        "Inverted payload dropped\n"
        "00:07.000 --> 00:08.000\n"
        "Valid line three\n"
        "00:08.000 --> 00:09.000 line:90%-->00:10.000\n"
        "Must not inherit 00:07\n"
    )
    assert (
        clean_vtt_or_srt(raw)
        == "[00:01] Valid line one\n[00:03] Valid line two\n[00:07] Valid line three"
    )


def test_vtt_accepts_anchored_cue_with_settings_and_zero_duration():
    raw = (
        "WEBVTT\n\n"
        "00:01.000 --> 00:01.000 align:start position:0%\n"
        "Zero duration cue\n\n"
        "00:02.000 --> 00:04.500 line:90% size:80%\n"
        "Valid settings cue\n"
    )
    assert clean_vtt_or_srt(raw) == "[00:01] Zero duration cue\n[00:02] Valid settings cue"


@pytest.mark.parametrize(
    "raw",
    [
        "\ufeffWEBVTT\n\n",
        "\ufeffWEBVTT\nKind: captions\nLanguage: zh-Hans\n\n",
        "\ufeffWEBVTT\n\nNOTE\nauto-generated metadata\n00:01.000 --> 00:02.000\ncommented cue\n\n"
        "STYLE\n::cue { color: white; }\n\nREGION\nid:r1\n",
        "WEBVTT\n\nNOTE single line note\n\norphan line without timestamp\n",
    ],
)
def test_bom_and_metadata_only_vtt_returns_empty(raw):
    assert clean_vtt_or_srt(raw) == ""


def test_vtt_skips_note_style_region_blocks_and_keeps_spoken_note_in_cue():
    raw = (
        "\ufeffWEBVTT\n"
        "Kind: captions\n\n"
        "STYLE\n"
        "::cue { font-size: 16px; }\n\n"
        "NOTE\n"
        "00:00.000 --> 00:01.000\n"
        "ignored note cue\n\n"
        "cue-id-1\n"
        "00:01.000 --> 00:02.000\n"
        "NOTE this is spoken dialogue\n\n"
        "REGION\n"
        "id:top\n\n"
        "00:03.000 --> 00:04.000\n"
        "Next line\n"
    )
    assert clean_vtt_or_srt(raw) == "[00:01] NOTE this is spoken dialogue\n[00:03] Next line"


@pytest.mark.parametrize("preferred,expected", [
    (["en", "ZH_cn"], "zh-CN"),
    (["zh-Hans"], "zh-CN"),
    (["en"], "en-US"),
    (["ja"], None),
])
def test_exact_language_before_primary_subtag(preferred, expected):
    assert pick_preferred_lang(["en-US", "zh-CN"], preferred) == expected
