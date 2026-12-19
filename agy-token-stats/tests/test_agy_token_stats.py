import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "agy_token_stats.py"
spec = importlib.util.spec_from_file_location("agy_token_stats", SCRIPT)
stats = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stats)


def transcript(root, *records, conversation="abc"):
    path = root / "brain" / conversation / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True)
    with path.open("w", encoding="utf-8") as stream:
        for index, fields in enumerate(records):
            event = {
                "source": "MODEL",
                "type": "RESPONSE",
                "model": "gemini-test",
                "status": "DONE",
                "created_at": "2025-01-01T12:00:00Z",
                "step_index": index,
                **fields,
            }
            print(json.dumps(event), file=stream)
    return path


def scan(*paths):
    return stats.scan_transcripts(
        list(paths), timezone.utc, stats.DEFAULT_CONFIG["groups"], None, None, None, {"DONE"}
    )


def test_cache_only_reports(tmp_path, capsys):
    transcript(
        tmp_path,
        {"cache_read_tokens": 30},
        {"cache_creation_tokens": 5},
        {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 5},
    )
    args = [
        "stats", "--window", "all", "--tz", "+00:00", "--by-day", "--top", "1",
        "--data-root", str(tmp_path), "--config", str(tmp_path / "missing.json"),
    ]
    assert stats.main(args + ["--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    expected = {
        "calls": 3, "input_tokens": 10, "cache_read_tokens": 30, "output_tokens": 0,
        "cache_hit_rate": 0.75, "total_no_cache": 10, "total_with_cache": 40,
    }
    assert report["meta"]["matched_records"] == 3
    assert report["summary"] == expected
    for section in ("by_group", "by_model", "by_day", "top_conversations"):
        row, = report[section]
        assert expected.items() <= row.items()

    assert stats.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    total = next(line for line in lines if line.startswith("| TOTAL"))
    assert total.split() == "| TOTAL | 3 | 10 | 30 | 0 | 75.0% | 10 | 40 |".split()


def test_cache_aliases_and_unrelated_fields(tmp_path):
    path = transcript(
        tmp_path,
        {"cache_read": 4, "cache_creation": 2},
        {"input_tokens": 3, "cache_read_tokens": 7, "cache_read_input_tokens": 7},
        {"details": {"cache_read_tokens": 100}},
    )
    assert scan(path)["total"] == {"calls": 2, "input": 5, "cache": 11, "output": 0}


def test_mixed_usage_and_doctor_diagnostics(tmp_path, capsys):
    path = transcript(
        tmp_path,
        {"input_tokens": 10, "output_tokens": 3, "cache_read_tokens": 20},
        {"input_tokens": 2, "cache_creation_tokens": 4, "cache_read_tokens": None,
         "cache_read_input_tokens": 6, "output_tokens": "invalid"},
        {"cache_read_tokens": 50, "status": "RUNNING"},
    )
    assert scan(path)["total"] == {"calls": 2, "input": 16, "cache": 26, "output": 3}
    assert stats.main([
        "doctor", "--data-root", str(tmp_path), "--config", str(tmp_path / "missing.json"),
    ]) == 0
    assert "Malformed lines  : 1" in capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("bad", ["oops", None, True, False, {}, [2], -1, 1.5, float("inf")])
def test_invalid_fields_preserve_valid_usage(tmp_path, bad):
    path = transcript(
        tmp_path,
        {"input_tokens": bad, "cache_read_tokens": bad, "output_tokens": "6"},
        {"cache_creation_tokens": bad, "output_tokens": bad},
        {"input_tokens": 4, "cache_read_tokens": 8},
    )
    result = scan(path)
    assert result["meta"]["malformed_lines"] == 2
    assert result["total"] == {"calls": 2, "input": 4, "cache": 8, "output": 6}


def test_deduplication_is_per_file_and_step(tmp_path):
    event = {"step_index": 1, "cache_read_tokens": 9}
    first = transcript(
        tmp_path,
        {"step_index": 1, "cache_read_tokens": "bad"},
        event,
        event,
        {**event, "step_index": 2},
    )
    second = transcript(tmp_path, event, conversation="def")
    result = scan(first, second, second)
    assert result["meta"]["duplicate_records"] == 2
    assert result["meta"]["malformed_lines"] == 1
    assert result["total"] == {"calls": 3, "input": 0, "cache": 27, "output": 0}


@pytest.mark.parametrize("day, today, start, renewal", [
    (28, "2025-02-27", "2025-01-28", "2025-02-28"),
    (29, "2024-02-29", "2024-02-29", "2024-03-29"),
    (30, "2025-03-29", "2025-02-28", "2025-03-30"),
    (31, "2024-03-01", "2024-02-29", "2024-03-31"),
    (31, "2025-02-28", "2025-02-28", "2025-03-31"),
    (31, "2025-04-30", "2025-04-30", "2025-05-31"),
    (31, "2026-01-01", "2025-12-31", "2026-01-31"),
])
def test_cycle_month_end(day, today, start, renewal):
    now = datetime.fromisoformat(today + "T00:00:00+08:00")
    assert stats.resolve_window("cycle", None, None, now.tzinfo, {"billing_day": day}, now) == (
        datetime.fromisoformat(start + "T00:00:00+08:00"), now, f"cycle ({start} ~ {renewal})"
    )


@pytest.mark.parametrize("model, group", [
    ("GEMINI-test", "official"),
    ("Claude-example", "third_party"),
    ("gpt-test", "third_party"),
    ("o3-test", "third_party"),
    ("other-gemini-test", "unknown"),
])
def test_model_groups(model, group):
    assert stats.classify_model(model, stats.DEFAULT_CONFIG["groups"]) == group


def test_first_matching_group_wins():
    groups = {"custom": ["Gemini-*-high"], "fallback": ["gemini-*"]}
    assert stats.classify_model("gemini-test-high", groups) == "custom"
