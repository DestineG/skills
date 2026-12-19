"""Offline tests for the standalone Strata CLI."""

import importlib.util
import io
import json
import shlex
import subprocess
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "strata_ask.py"
spec = importlib.util.spec_from_file_location("strata_ask", SCRIPT)
ask = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ask)
BASE_URL = "http://strata.invalid/v1"


@pytest.fixture
def send_stdin(monkeypatch):
    """Run the CLI against a fake endpoint and inspect the submitted user message."""
    profile = {"base_url": BASE_URL, "timeout": 30}
    monkeypatch.setattr(ask, "load_profile", Mock(return_value=profile))

    def send(raw, *args, encoding="cp936"):
        stream = io.TextIOWrapper(io.BytesIO(raw), encoding=encoding, errors="strict")
        monkeypatch.setattr(sys, "stdin", stream)
        monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--stdin", *args])
        urlopen = Mock(side_effect=[
            io.BytesIO(b'{"data":[{"id":"test"}]}'),
            io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}'),
        ])
        monkeypatch.setattr(ask.urllib.request, "urlopen", urlopen)
        assert ask.main() == 0
        request = urlopen.call_args.args[0]
        assert request.full_url == BASE_URL + "/chat/completions"
        return json.loads(request.data)["messages"][-1]["content"]

    return send


@pytest.mark.parametrize("encoding", ["gbk", "cp936"])
def test_utf8_pipe_overrides_windows_decoder(send_stdin, encoding):
    raw = "+中文改动 😀\r\n-café\r\n".encode("utf-8")
    content = send_stdin(raw, "-p", "审阅", encoding=encoding)
    assert content == "=== STDIN ===\n+中文改动 😀\n-café\n\n\n=== TASK ===\n审阅\n"


def test_invalid_utf8_is_replaced(send_stdin):
    assert send_stdin(b"a\xffb") == "=== STDIN ===\na\ufffdb\n\n"


def test_small_stdin_budget_uses_short_marker(send_stdin):
    expected = "=== STDIN ===\n中…\n\n"
    assert send_stdin("中文内容".encode(), "--max-chars", str(len(expected))) == expected


def test_filters_binary_detection_and_line_numbers(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "keep.py").write_bytes("中文\r\nnext\n".encode())
    (tmp_path / "src" / "test_skip.py").write_bytes(b"test")
    (tmp_path / "other.txt").write_bytes(b"unmatched")
    (tmp_path / "data.py").write_bytes(b"binary\x00data")
    (tmp_path / "image.PNG").write_bytes(b"binary by extension")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "skip.py").write_bytes(b"dependency")

    blob, files = ask.collect_files(
        [str(tmp_path)], 10_000, includes=["*.py", "*.PNG"], excludes=["*/src/test_*"]
    )
    assert files == [str(tmp_path / "src" / "keep.py")]
    assert "L1: 中文\nL2: next" in blob


def test_file_size_limit_in_bytes(tmp_path):
    path = tmp_path / "sample.txt"
    path.write_bytes("中文".encode())
    blob, _ = ask.collect_files([str(path)], 10_000, max_file_bytes=3)
    assert "L1: 中\n...[TRUNCATED_FILE_SIZE]..." in blob
    full, _ = ask.collect_files([str(path)], 10_000, max_file_bytes=6)
    assert "L1: 中文" in full and "TRUNCATED" not in full


def test_file_budget_includes_index_and_marker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("one").write_bytes(b"first")
    Path("two").write_bytes(("字" * 150).encode())
    paths = ["one", "two"]
    full, files = ask.collect_files(paths, 10_000, line_numbers=False)
    assert files == paths
    assert ask.collect_files(paths, len(full), line_numbers=False) == (full, paths)
    assert ask.collect_files(paths, 1) == ("", [])

    limit = len(full) - 1
    short, files = ask.collect_files(paths, limit, line_numbers=False)
    assert files == ["one", "two (truncated)"]
    assert len(short) == limit
    assert "first" in short and "字" in short
    assert short.endswith("...[TRUNCATED_BUDGET]...\n\n")


def test_shared_budget_reserves_prompt_and_stdin_formatting(send_stdin, tmp_path):
    path = tmp_path / "context"
    path.write_bytes(b"source")
    blob, _ = ask.collect_files([str(path)], 10_000)
    task = "=== TASK ===\n审阅\n"
    raw = ("字" * 80).encode()
    args = ["-f", str(path), "-p", "审阅", "--max-chars"]
    full = blob + "=== STDIN ===\n" + "字" * 80 + "\n\n" + task
    assert send_stdin(raw, *args, str(len(full))) == full
    short = send_stdin(raw, *args, str(len(full) - 1))
    assert len(short) == len(full) - 1
    assert short.startswith(blob + "=== STDIN ===\n字")
    assert short.endswith("...[STDIN TRUNCATED]...\n\n\n" + task)
    assert send_stdin(raw, *args, str(len(task))) == "审阅"


@pytest.fixture
def windows_run(monkeypatch):
    # Avoid changing os.name globally, which affects pathlib on non-Windows hosts.
    monkeypatch.setattr(ask, "os", SimpleNamespace(name="nt", environ={}))
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(ask.subprocess, "run", run)
    return run


@pytest.mark.parametrize("action", ["status", "gpu", "logs", "start", "stop", "restart", "key"])
def test_windows_local_service_fails_before_launch(windows_run, action):
    with pytest.raises(RuntimeError, match=r"--service.*Windows.*ssh\.host.*Linux"):
        ask.run_remote_service({}, action)
    windows_run.assert_not_called()


def test_windows_ssh_requires_target(windows_run):
    with pytest.raises(RuntimeError, match=r"ssh\.host"):
        ask.run_remote_service({"ssh": {"user": "alice", "host": ""}}, "status")
    windows_run.assert_not_called()


def test_posix_local_service_returns_shell_status(monkeypatch):
    monkeypatch.setattr(ask, "os", SimpleNamespace(name="posix"))
    run = Mock(return_value=subprocess.CompletedProcess([], 7))
    monkeypatch.setattr(ask.subprocess, "run", run)
    assert ask.run_remote_service({}, "status") == 7
    assert run.call_args.kwargs["shell"] is True
    assert "strata launch --status" in run.call_args.args[0]


def test_windows_ssh_service_command(windows_run):
    profile = {
        "ssh": {"host": "server", "user": "alice", "port": 2222, "identity_file": "my key"},
        "service": {"strata_bin": "/opt/my strata", "model_path": "/models/a b"},
    }
    assert ask.run_remote_service(profile, "restart", context_override="128k") == 0
    cmd = windows_run.call_args.args[0]
    assert cmd[:-1] == [
        "ssh", "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=yes",
        "-p", "2222", "-i", "my key", "-o", "BatchMode=yes", "alice@server",
    ]
    launch = shlex.split(cmd[-1].split("; ", 1)[1])
    assert launch[:6] == ["/opt/my strata", "launch", "--model-path", "/models/a b", "--context", "128k"]
    assert launch[-3:] == ["--restart", "--no-tui", "--yes"]
    assert windows_run.call_args.kwargs["stdin"] == subprocess.DEVNULL


def test_ssh_timeout_reports_action(windows_run, capsys):
    windows_run.side_effect = subprocess.TimeoutExpired("ssh", 30)
    assert ask.run_remote_service({"ssh": {"host": "server"}}, "status") == 124
    assert "SSH timed out after 30s during '--service status'" in capsys.readouterr().err


@pytest.fixture
def http(monkeypatch):
    urlopen, sleep = Mock(), Mock()
    monkeypatch.setattr(ask.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(ask.time, "sleep", sleep)
    return urlopen, sleep


def http_error(code, headers=None):
    return urllib.error.HTTPError(BASE_URL, code, "error", headers or {}, io.BytesIO(b"detail"))


def test_transient_http_errors_back_off_then_succeed(http):
    urlopen, sleep = http
    urlopen.side_effect = [
        http_error(429, {"Retry-After": "60"}), http_error(503), io.BytesIO(b'{"ok":true}')
    ]
    assert ask.api_request(BASE_URL, "/models", None) == {"ok": True}
    assert sleep.call_args_list == [call(15.0), call(3.0)]


def test_permanent_http_error_includes_body_without_retry(http):
    urlopen, sleep = http
    urlopen.side_effect = http_error(400)
    with pytest.raises(RuntimeError, match="HTTP 400 .*detail"):
        ask.api_request(BASE_URL, "/models", None)
    urlopen.assert_called_once()
    sleep.assert_not_called()


def test_transport_retry_exhaustion(http):
    urlopen, sleep = http
    urlopen.side_effect = [TimeoutError(), urllib.error.URLError("offline")]
    with pytest.raises(RuntimeError, match="Failed to connect .*offline"):
        ask.api_request(BASE_URL, "/models", None, retries=1)
    assert urlopen.call_count == 2
    sleep.assert_called_once_with(1.5)
