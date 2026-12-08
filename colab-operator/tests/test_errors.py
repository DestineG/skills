"""Tests for stderr error classification and exit codes (Acceptance O2 & Audit S2/S3)."""

from __future__ import annotations

from pathlib import Path

import pytest

from colab_operator.errors import ErrorClass, ExitCode, classify_error, decode_subprocess_output

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    ("fixture_name", "expected_class", "expected_exit", "expected_retryable"),
    [
        ("err_session_lost_404_401.txt", ErrorClass.NOT_FOUND, ExitCode.NOT_FOUND, False),
        ("err_401.txt", ErrorClass.AUTH, ExitCode.AUTH, False),
        ("err_403.txt", ErrorClass.AUTH, ExitCode.AUTH, False),
        ("err_invalid_grant.txt", ErrorClass.AUTH, ExitCode.AUTH, False),
        ("err_unauthorized_client.txt", ErrorClass.AUTH, ExitCode.AUTH, False),
        ("err_400.txt", ErrorClass.UNAVAILABLE, ExitCode.UNAVAILABLE, True),
        ("err_400_backend_rejected.txt", ErrorClass.UNAVAILABLE, ExitCode.UNAVAILABLE, True),
        ("err_412_allocation_refused.txt", ErrorClass.UNAVAILABLE, ExitCode.UNAVAILABLE, True),
        ("err_quota.txt", ErrorClass.UNAVAILABLE, ExitCode.UNAVAILABLE, True),
        ("err_404.txt", ErrorClass.NOT_FOUND, ExitCode.NOT_FOUND, False),
        ("err_session_not_found.txt", ErrorClass.NOT_FOUND, ExitCode.NOT_FOUND, False),
        ("err_429.txt", ErrorClass.TRANSIENT, ExitCode.TRANSIENT, True),
        ("err_idle_timeout.txt", ErrorClass.TRANSIENT, ExitCode.TRANSIENT, True),
        ("err_connection_lost.txt", ErrorClass.TRANSIENT, ExitCode.TRANSIENT, True),
        ("err_kernel_dead.txt", ErrorClass.TRANSIENT, ExitCode.TRANSIENT, True),
        ("err_connect_timeout.txt", ErrorClass.TRANSIENT, ExitCode.TRANSIENT, True),
        ("err_proxy_error.txt", ErrorClass.TRANSIENT, ExitCode.TRANSIENT, True),
        ("err_ssl_error.txt", ErrorClass.TRANSIENT, ExitCode.TRANSIENT, True),
    ],
)
def test_classifier_fixtures(
    fixture_name: str,
    expected_class: ErrorClass,
    expected_exit: ExitCode,
    expected_retryable: bool,
) -> None:
    stderr = (FIXTURES / fixture_name).read_text(encoding="utf-8")
    classified = classify_error(stderr, returncode=1)
    assert classified.error_class == expected_class
    assert classified.exit_code == expected_exit
    assert classified.retryable is expected_retryable


def test_classifier_unknown_fallback() -> None:
    classified = classify_error("Some completely unexpected runtime crash", returncode=17)
    assert classified.error_class == ErrorClass.UNKNOWN
    assert classified.exit_code == ExitCode.UNKNOWN
    assert classified.retryable is False
    assert "exit 17" in classified.message


@pytest.mark.parametrize(
    ("stderr", "stdout"),
    [
        ("", "step 400 loss=2.31\nstep 404 loss=2.29\nstep 500 loss=2.20\n"),
        ("RuntimeError: bad tensor shape (404, 500)", "batch=400 tokens=401"),
        ("AssertionError: expected 400 got 412", "saved checkpoint 503"),
        ("ValueError: layer 403 out of range", "eval_samples=429"),
    ],
)
def test_classifier_does_not_misclassify_bare_numbers_in_logs(stderr: str, stdout: str) -> None:
    """P1-8: Bare 400/404/500/401/403/412/429 numbers in normal output must NOT trigger HTTP rules."""
    classified = classify_error(stderr, stdout=stdout, returncode=1)
    assert classified.error_class == ErrorClass.UNKNOWN
    assert classified.exit_code == ExitCode.UNKNOWN


def test_classifier_prioritizes_stderr_over_stdout() -> None:
    """P1-8: Structured error in stderr takes precedence even if stdout contains other HTTP strings."""
    classified = classify_error(
        stderr="Error: HTTP 503 Service Unavailable",
        stdout="log: previous request returned HTTP 404 Not Found\n",
        returncode=1,
    )
    assert classified.error_class == ErrorClass.TRANSIENT
    assert classified.exit_code == ExitCode.TRANSIENT
    assert classified.retryable is True


@pytest.mark.parametrize(
    "msg",
    [
        "ConnectionAbortedError: [WinError 10053] 你的主机中的软件中止了一个已建立的连接。",
        "ConnectionResetError: [WinError 10054] 远程主机强迫关闭了一个现有的连接。",
        "TimeoutError: [WinError 10060] 由于连接方在一段时间后没有正确答复或连接的主机没有反应，连接尝试失败。",
        "OSError: [WinError 10061] 由于目标计算机积极拒绝，无法连接。",
        "OSError: 你的主机中的软件中止了一个已建立的连接。",
        "Socket error: 连接被中止",
        "OSError: [WinError 10053] \ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd",
        "HTTPSConnectionPool(host='colab.research.google.com', port=443): \ufffd\ufffd\ufffd\ufffd",
    ],
)
def test_classifier_windows_chinese_and_garbled_errors_are_transient(msg: str) -> None:
    """P1-8: Windows Chinese WinError / socket messages and GBK-garbled lines classify as TRANSIENT."""
    classified = classify_error(msg, returncode=1)
    assert classified.error_class == ErrorClass.TRANSIENT
    assert classified.exit_code == ExitCode.TRANSIENT
    assert classified.retryable is True


def test_decode_subprocess_output_handles_gbk_bytes_and_latin1_mojibake() -> None:
    """P1-8: Raw GBK bytes and latin-1 mojibake from Windows are cleanly decoded to Chinese text."""
    chinese_err = "ConnectionAbortedError: [WinError 10053] 你的主机中的软件中止了一个已建立的连接。"
    gbk_bytes = chinese_err.encode("gbk")
    decoded = decode_subprocess_output(gbk_bytes)
    assert decoded == chinese_err

    classified = classify_error(gbk_bytes, returncode=1)
    assert classified.error_class == ErrorClass.TRANSIENT
    assert classified.retryable is True
    assert "中止了一个已建立的连接" in classified.message

    mojibake = gbk_bytes.decode("latin-1")
    repaired = decode_subprocess_output(mojibake)
    assert repaired == chinese_err
    assert classify_error(mojibake, returncode=1).error_class == ErrorClass.TRANSIENT
