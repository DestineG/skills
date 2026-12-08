"""Tests for `colab usage` parsing (Acceptance O1 & Audit S3)."""

from __future__ import annotations

from pathlib import Path

import pytest

from colab_operator.errors import ErrorClass, ExitCode, OperatorError
from colab_operator.usage import parse_usage

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_usage_normal() -> None:
    text = (FIXTURES / "usage_normal.txt").read_text(encoding="utf-8")
    info = parse_usage(text, ts="2026-12-05T00:00:00Z")
    assert info.balance == pytest.approx(1024.36)
    assert info.rate_per_hr == pytest.approx(11.71)
    assert info.active_assignments == 1
    assert info.ts == "2026-12-05T00:00:00Z"


def test_parse_usage_zero_rate() -> None:
    text = (FIXTURES / "usage_zero_rate.txt").read_text(encoding="utf-8")
    info = parse_usage(text, ts="2026-12-05T00:00:00Z")
    assert info.balance == pytest.approx(1024.36)
    assert info.rate_per_hr == pytest.approx(0.0)
    assert info.active_assignments == 0


def test_parse_usage_missing_line_raises_unknown() -> None:
    text = (FIXTURES / "usage_missing_line.txt").read_text(encoding="utf-8")
    with pytest.raises(OperatorError) as exc_info:
        parse_usage(text)
    err = exc_info.value
    assert err.error_class == ErrorClass.UNKNOWN
    assert err.exit_code == ExitCode.UNKNOWN
    assert "Usage rate" in err.message
    assert "1024.36" in err.raw_output


def test_parse_usage_malformed_raises_unknown() -> None:
    text = (FIXTURES / "usage_malformed.txt").read_text(encoding="utf-8")
    with pytest.raises(OperatorError) as exc_info:
        parse_usage(text)
    err = exc_info.value
    assert err.error_class == ErrorClass.UNKNOWN
    assert err.exit_code == ExitCode.UNKNOWN
    assert "502 Bad Gateway" in err.raw_output


def test_parse_usage_warning_transient_and_auth() -> None:
    """Audit S3: `[colab] Warning: failed to fetch compute-unit info: ...` classifies as TRANSIENT or AUTH."""
    transient_text = (FIXTURES / "usage_warning_transient.txt").read_text(encoding="utf-8")
    with pytest.raises(OperatorError) as exc_t:
        parse_usage(transient_text)
    assert exc_t.value.error_class == ErrorClass.TRANSIENT
    assert exc_t.value.exit_code == ExitCode.TRANSIENT

    auth_text = (FIXTURES / "usage_warning_auth.txt").read_text(encoding="utf-8")
    with pytest.raises(OperatorError) as exc_a:
        parse_usage(auth_text)
    assert exc_a.value.error_class == ErrorClass.AUTH
    assert exc_a.value.exit_code == ExitCode.AUTH
