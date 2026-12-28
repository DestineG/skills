"""Failure precedence when a download is stopped or its resources are closed."""

import gzip
import io
import multiprocessing
import os
import tempfile
import threading
import zlib
from concurrent.futures import CancelledError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from conftest import FIRST, REPO, SECOND, TOKEN, TOKENS, failure
from modelscope_hub import _download
from urllib3.exceptions import DecodeError

from ms_relay import hub, transfer
from ms_relay.config import ResolvedSite
from ms_relay.errors import RelayError, is_interrupted
from ms_relay.manifest import digest


@pytest.mark.parametrize(
    "primary",
    [SystemExit(23), BaseExceptionGroup("SDK", [KeyboardInterrupt(), TimeoutError()])],
)
def test_managed_hub_closes_on_base_exception(primary):
    client = SimpleNamespace(close=Mock(), site="cn")
    with pytest.raises(type(primary)) as caught, hub.managed_hub(client):
        raise primary
    assert caught.value is primary
    client.close.assert_called_once_with()


def _stalled_setup_child(ready, folder, status):
    # Simulate a cached default outside the attempt, still within this test.
    tempfile.tempdir = str(folder.parent)

    def stall(*, token, endpoint, config):
        roots = [os.environ.get(key, "") for key in ("TMPDIR", "TEMP", "TMP")]
        paths = [str(config.config_dir), tempfile.gettempdir(), *roots]
        (folder / "setup").write_text("\n".join(paths), encoding="utf8")
        ready.set()
        threading.Event().wait(30)

    with (
        patch("modelscope_hub.api.HubApi", stall),
        patch("socket.socket.connect", side_effect=AssertionError("Network forbidden")),
        patch("socket.getaddrinfo", side_effect=AssertionError("Network forbidden")),
    ):
        transfer._download_child(
            ("direct", "cn", TOKEN, 10), REPO, FIRST, folder, {"_status": status}, None
        )


def test_stalled_download_setup_is_reclaimed_with_attempt(tmp_path):
    context = multiprocessing.get_context("spawn")
    ready, status = context.Event(), context.RawArray("B", 4)
    children = set(multiprocessing.active_children())

    def stalled(wait):
        assert ready.wait(10) and not wait(0.01)
        return False

    with transfer._attempt_folder(tmp_path) as folder:
        process = context.Process(
            target=_stalled_setup_child, args=(ready, folder, status)
        )
        with pytest.raises(RelayError, match="Stalled") as caught:
            transfer._monitor_process(
                process, stalled, "Stalled", status, "cn", folder, 7
            )
        assert caught.value.exit_code == 6
        paths = (folder / "setup").read_text(encoding="utf8").splitlines()
        setup = Path(paths[0])
        assert setup.is_dir() and setup.parent == folder
        assert paths[1:] == [str(folder)] * 4
    assert not setup.exists() and not folder.exists()
    assert set(multiprocessing.active_children()) <= children


def _interrupt():
    error = TimeoutError()
    error.__cause__ = KeyboardInterrupt()
    return error


@pytest.mark.parametrize("stage", ["download", "close", "close_after_failure"])
@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, _interrupt])
def test_child_interrupt_survives_watchdog_and_close(store, tmp_path, stage, interrupt):
    store.data[FIRST] = b"ok"
    if stage == "download":
        store.api.download_file.side_effect = interrupt()
    else:
        store.api.legacy._session.close.side_effect = interrupt()
        if stage == "close_after_failure":
            store.api.download_file.side_effect = TimeoutError()
    status = bytearray(4)
    part = {"size_bytes": 2, "sha256": digest(b"ok"), "_status": status}
    with pytest.raises(SystemExit) as stopped:
        transfer._download_child(
            ("direct", "cn", TOKEN, 60), REPO, FIRST, tmp_path, part, None
        )
    assert status[0] == stopped.value.code == 1 and status[3] == 1
    process = Mock(pid=42, exitcode=1)
    process.is_alive.return_value = False
    with pytest.raises(RelayError) as caught:
        transfer._monitor_process(
            process, lambda wait: False, "Stalled", status, "cn", tmp_path, 7
        )
    error = caught.value
    assert error.exit_code == 1 and is_interrupted(error)
    assert error.data["watchdog_error"]["class"] == "TRANSIENT"
    if stage != "download":
        assert error.data["close_errors"][0]["site"] == "cn"


def test_unknown_child_error_is_not_an_interrupt():
    error = transfer._child_error([1, 0, 0, 0], 1, "cn", 7)
    assert error.exit_code == 1 and not is_interrupted(error)


def test_child_integrity_and_interrupt_stop_even_corruption_retries():
    error = transfer._child_error([7, 0, 0, 1], 7, "cn", 7)
    download = Mock(side_effect=error)
    with pytest.raises(RelayError) as caught:
        hub.retry(download, 2, corrupt=True)
    assert caught.value.exit_code == 7 and is_interrupted(caught.value)
    download.assert_called_once()


@pytest.mark.parametrize("code,expected", [(None, 1), (6, 1), (7, 7)])
def test_close_interrupt_keeps_diagnostics_and_integrity(code, expected):
    interrupt = _interrupt()
    client = SimpleNamespace(close=Mock(side_effect=interrupt), site="cn")
    with pytest.raises(RelayError) as caught, hub.managed_hub(client):
        if code:
            raise RelayError(code, "Failed", data={"attempt": 1})
    error = caught.value
    assert error.exit_code == expected and not error.retryable
    assert error.data["close_errors"][0]["site"] == "cn"
    if code:
        assert error.data["attempt"] == 1
    if expected == 1:
        assert error.__cause__ is interrupt and is_interrupted(error)


@pytest.mark.parametrize("code,expected", [(6, 1), (7, 7)])
def test_secondary_reap_interrupt_preserves_cleanup(
    monkeypatch, tmp_path, code, expected
):
    interrupt = _interrupt()
    failures = [PermissionError(), interrupt]
    monkeypatch.setattr(transfer, "_reap_download", lambda process: failures)
    process = Mock(pid=42, exitcode=code)
    with pytest.raises(RelayError) as caught:
        transfer._monitor_process(
            process, lambda wait: True, "Stall", [code, 0, 0, 0], "cn", tmp_path, 7
        )
    error = caught.value
    assert error.exit_code == expected and not error.retryable
    assert error.data["cleanup_error"]["class"] == "GUARDRAIL"
    assert len(error.data["cleanup_errors"]) == 2
    if expected == 1:
        assert error.__cause__ is interrupt and is_interrupted(error)


def test_interrupt_while_reaping_keeps_live_worker_directory(tmp_path):
    process = Mock(pid=42, exitcode=None)
    process.is_alive.return_value = True
    process.kill.side_effect = KeyboardInterrupt()
    with (
        pytest.raises(RelayError) as caught,
        transfer._attempt_folder(tmp_path) as folder,
    ):
        transfer._monitor_process(
            process, lambda wait: False, "Stall", bytearray(4), "cn", folder, 7
        )
    assert caught.value.exit_code == 1 and is_interrupted(caught.value)
    assert caught.value.data["unreaped"] and folder.exists()
    process.close.assert_not_called()


def test_integrity_during_reap_wins_over_watchdog(tmp_path):
    process = Mock(pid=42, exitcode=None)
    process.is_alive.return_value = False
    process.close.side_effect = EOFError()
    with pytest.raises(RelayError) as caught:
        transfer._monitor_process(
            process, lambda wait: False, "Stall", bytearray(4), "cn", tmp_path, 7
        )
    assert caught.value.exit_code == 7
    assert caught.value.data["cleanup_error"]["class"] == "INTEGRITY"


@pytest.mark.parametrize("code,expected", [(6, 1), (7, 7)])
@pytest.mark.parametrize("stage", ["watchdog", "cancel"])
def test_injected_secondary_interrupt_preserves_primary_data(
    tmp_path, code, expected, stage
):
    interrupt = _interrupt()
    primary = RelayError(code, "Failed", data={"attempt": 1})
    client = SimpleNamespace(download=Mock(side_effect=primary), cancel=Mock())
    monitor = Mock(return_value=False)
    if stage == "watchdog":
        monitor.side_effect = interrupt
    else:
        client.cancel.side_effect = interrupt
    with pytest.raises(RelayError) as caught:
        transfer._injected_download(
            client, REPO, FIRST, tmp_path, {}, 7, monitor, "Stall"
        )
    error = caught.value
    assert error.exit_code == expected and error.data["attempt"] == 1
    assert "watchdog_error" in error.data
    if stage == "cancel":
        assert "cleanup_error" in error.data
    else:
        assert is_interrupted(error)
    if expected == 1:
        assert error.__cause__ is interrupt and is_interrupted(error)


def test_v1_wrapped_interrupt_reclaims_owned_shards(store, original, tmp_path, capsys):
    def download(**kwargs):
        if kwargs["file_path"] == SECOND:
            raise _interrupt()
        return store.download(**kwargs)

    store.api.download_file.side_effect = download
    stage = tmp_path / "stage"
    result = failure(
        capsys,
        "pull",
        tmp_path / "out",
        "--from-receipt",
        original,
        "--workers",
        1,
        "--tmp-dir",
        stage,
        rc=1,
    )
    assert result["error"]["class"] == "UNKNOWN"
    assert ("download", FIRST) in store.events
    assert not list(stage.rglob("000000"))


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, _interrupt])
def test_v1_integrity_wins_but_peer_interrupt_still_reclaims_shard(
    cli, src, store, tmp_path, capsys, interrupt
):
    (src / "third").write_bytes(b"third")
    cli("push", src, "--transfer-id", "demo")
    failures = threading.Barrier(2)

    def download(**kwargs):
        name = kwargs["file_path"]
        if name in ("manifest.json", FIRST):
            return store.download(**kwargs)
        # With two workers, the first part is published before both can get here.
        failures.wait(5)
        if name == SECOND:
            raise EOFError
        raise interrupt()

    store.api.download_file.side_effect = download
    stage = tmp_path / "stage"
    args = ["pull", REPO, tmp_path / "out", "--tmp-dir", stage, "--workers", 2]
    result = failure(capsys, *args, "--retries", 0, rc=7)
    assert result["error"]["class"] == "INTEGRITY"
    assert ("download", FIRST) in store.events
    assert not list(stage.rglob("000000"))


@pytest.mark.parametrize("worker", ["unreaped", "close", "injected", "folder"])
def test_cancelled_sibling_reports_actual_teardown_failure(tmp_path, worker):
    started = threading.Barrier(2)
    cancelled = threading.Event()

    def monitor(wait):
        assert cancelled.wait(5)
        raise CancelledError()

    def get(index):
        started.wait(5)
        if index == 0:
            raise TimeoutError()
        if worker == "folder":
            with (
                patch.object(transfer.shutil, "rmtree", side_effect=PermissionError),
                transfer._attempt_folder(tmp_path),
            ):
                monitor(None)
        if worker == "injected":
            client = SimpleNamespace(
                download=Mock(side_effect=CancelledError()),
                cancel=Mock(side_effect=PermissionError()),
            )
            transfer._injected_download(
                client, REPO, FIRST, tmp_path, {}, 7, monitor, "Stall"
            )
        process = Mock(pid=42, exitcode=None)
        process.is_alive.return_value = worker == "unreaped"
        process.close.side_effect = PermissionError()
        transfer._monitor_process(
            process, monitor, "Stall", bytearray(4), "cn", tmp_path, 7
        )

    with pytest.raises(RelayError) as caught:
        transfer._run_part_workers(2, range(2), get, cancelled)
    error = caught.value
    assert error.exit_code == 8 and not error.retryable
    assert error.data["cleanup_error"]["class"] == "GUARDRAIL"
    assert "watchdog_error" not in error.data
    if worker == "unreaped":
        assert error.data["unreaped_workers"] == [1]


def test_cancellation_is_not_a_watchdog_error(tmp_path):
    process = Mock(pid=42, exitcode=None)
    process.is_alive.return_value = False
    with pytest.raises(RelayError) as caught:
        transfer._monitor_process(
            process,
            Mock(side_effect=CancelledError),
            "Stall",
            [7, 6, 0, 0],
            "cn",
            tmp_path,
            7,
        )
    assert caught.value.exit_code == 7
    assert "watchdog_error" not in caught.value.data


@pytest.mark.parametrize("cause,expected", [(KeyboardInterrupt, 1), (EOFError, 7)])
def test_sibling_cancellation_cannot_hide_a_decisive_cause(cause, expected):
    started = threading.Barrier(2)

    def get(index):
        started.wait(5)
        if index:
            raise CancelledError() from cause()
        raise TimeoutError()

    with pytest.raises(CancelledError) as caught:
        transfer._run_part_workers(2, range(2), get, threading.Event())
    assert transfer.classify_error(caught.value).exit_code == expected


@pytest.mark.parametrize(
    "failure",
    [
        EOFError(),
        gzip.BadGzipFile(),
        BaseExceptionGroup("stream", [EOFError(), KeyboardInterrupt()]),
        b"extra",
    ],
)
def test_stream_integrity_marked_before_file_close(failure):
    stream = io.BytesIO()
    partial = Mock()
    partial.open.return_value = stream
    response = SimpleNamespace(status_code=200, headers={})
    marked = []

    def chunks(response, chunk_size):
        yield b"ok"
        if isinstance(failure, BaseException):
            raise failure
        yield failure

    expected = type(failure) if isinstance(failure, BaseException) else RelayError
    with pytest.raises(expected) as caught:
        hub._checked_stream(
            response,
            SimpleNamespace(chunks=chunks),
            partial,
            2,
            digest(b"ok"),
            lambda: marked.append(stream.closed),
        )
    assert hub.classify_error(caught.value).exit_code == 7
    assert marked == [False] and stream.closed


def _blocked_response_child(settings, repo, name, folder, part, workers):
    """Run the installed SDK in the worker with a completely offline transport."""
    ready, mismatch = settings

    def block():
        ready.set()
        threading.Event().wait(30)

    def chunks(chunk_size):
        if mismatch == "decode":
            raise DecodeError() from zlib.error()
        yield b"x" * part["size_bytes"]
        raise TimeoutError()

    def send(self, request, **kwargs):
        response = requests.Response()
        response.url, response.request = request.url, request
        response.status_code = 200
        response._content = b"x" * (part["size_bytes"] + (mismatch == "size"))
        response.headers["Content-Length"] = str(len(response._content))
        response._content_consumed = True
        response.close = block
        if mismatch in ("decode", "hash_then_timeout"):
            response.iter_content = chunks
        return response

    with (
        patch.object(requests.adapters.HTTPAdapter, "send", send),
        patch.object(_download, "_file_lock_enabled", return_value=False),
        patch("socket.socket.connect", side_effect=AssertionError("Network forbidden")),
        patch("socket.getaddrinfo", side_effect=AssertionError("Network forbidden")),
    ):
        transfer._download_child(
            ("direct", "cn", TOKEN, 10), repo, name, folder, part, workers
        )


@pytest.mark.parametrize("mismatch", ["size", "hash", "hash_then_timeout", "decode"])
def test_corruption_published_before_blocked_response_close(
    dual_store, mirror, tmp_path, capsys, monkeypatch, mismatch
):
    ready = multiprocessing.get_context("spawn").Event()
    children = set(multiprocessing.active_children())
    attempts = []

    def candidates(*args):
        clients = [
            hub.Hub(ResolvedSite(site, token, "direct"), 10)
            for site, token in TOKENS.items()
        ]
        clients[0].worker = ready, mismatch
        return clients, {"sites": {"cn": {}, "ai": {}}}

    def stall(wait, folder, name, *args):
        attempts.append(name)
        assert ready.wait(10) and not wait(0.01)
        return False

    monkeypatch.setattr("ms_relay.mirror.probe_ranked", candidates)
    monkeypatch.setattr(transfer, "_download_child", _blocked_response_child)
    monkeypatch.setattr(transfer, "_wait_for_download", stall)
    result = failure(
        capsys,
        "pull",
        tmp_path / "out",
        "--from-receipt",
        mirror,
        "--workers",
        1,
        "--retries",
        2,
        rc=7,
    )
    assert result["error"]["class"] == "INTEGRITY"
    assert result["data"]["watchdog_error"]["class"] == "TRANSIENT"
    assert "failover" not in result["data"] and attempts == [FIRST]
    dual_store.apis["ai"].download_file.assert_not_called()
    assert set(multiprocessing.active_children()) <= children
