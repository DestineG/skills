"""Offline regressions for failures during and after a verified download."""

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import FIRST, REPO, TOKEN, failed_data, failure

from ms_relay import hub, transfer
from ms_relay.config import ResolvedSite
from ms_relay.errors import RelayError, error_details
from ms_relay.manifest import digest


@pytest.fixture
def pull_options(mirror, tmp_path, monkeypatch):
    # Rank CN first without a timing dependency.
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0))
    return ["pull", tmp_path / "out", "--from-receipt", mirror]


@pytest.mark.parametrize("corrupt,code", [(True, 7), (False, 6)])
def test_manifest_teardown_cannot_retry_or_switch(
    dual_store, pull_options, capsys, monkeypatch, corrupt, code
):
    directories = []
    download = hub.Hub.download
    cleanup = hub.tempfile.TemporaryDirectory.cleanup

    def read(client, repo, name, folder, *args):
        directories.append(folder)
        if corrupt:
            raise RelayError(7, "Manifest integrity failure")
        return download(client, repo, name, folder, *args)

    def fail_directory(temp):
        cleanup(temp)
        if temp.name in directories:
            raise TimeoutError()

    monkeypatch.setattr(hub.Hub, "download", read)
    monkeypatch.setattr(hub.tempfile.TemporaryDirectory, "cleanup", fail_directory)
    result = failure(capsys, *pull_options, rc=code)
    assert not result["error"]["retryable"]
    report = result["data"]
    assert len(directories) == 1
    assert report["cleanup_error"]["class"] == "TRANSIENT"
    assert "failover" not in report
    dual_store.apis["ai"].download_file.assert_not_called()


@pytest.mark.parametrize("link_stuck", [False, True])
def test_cleanup_failure_after_publish_removes_owned_shard(
    dual_store, pull_options, tmp_path, capsys, monkeypatch, link_stuck
):
    stage = tmp_path / "stage"
    remove, unlink = transfer.shutil.rmtree, Path.unlink
    published = []

    def deny_cleanup(folder, *args, **kwargs):
        if Path(folder).is_relative_to(stage):
            shard = Path(folder).parent / "000000"
            published.append(shard.stat().st_nlink)
            raise TimeoutError()
        return remove(folder, *args, **kwargs)

    def deny_link(path, *args, **kwargs):
        if link_stuck and path.name == "payload" and path.is_relative_to(stage):
            raise TimeoutError()
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(transfer.shutil, "rmtree", deny_cleanup)
    monkeypatch.setattr(Path, "unlink", deny_link)
    report = failed_data(
        capsys, *pull_options, "--tmp-dir", stage, "--workers", 1, rc=6
    )
    assert published == [2 if link_stuck else 1]
    assert report["cleanup_error"]["class"] == "TRANSIENT"
    assert dual_store.events.count(("download", FIRST)) == 1
    assert not list(stage.rglob("000000"))
    dual_store.apis["ai"].download_file.assert_not_called()


def test_foreign_hardlink_is_not_a_private_download(tmp_path):
    shard = tmp_path / "000000"
    shard.write_bytes(b"ok")
    (tmp_path / "foreign").hardlink_to(shard)
    owned = {shard: transfer.identity(shard.stat())}
    with pytest.raises(RelayError, match="staging file changed") as caught:
        transfer._clear_owned(tmp_path, owned, temporary={shard: tmp_path / "missing"})
    assert caught.value.data["cleanup_error"]["class"] == "GUARDRAIL"
    assert shard.read_bytes() == b"ok"


def test_injected_watchdog_and_failed_cancel_preserve_integrity(tmp_path):
    stopped = threading.Event()
    primary = RelayError(7, "Integrity failure")

    def receive(*args):
        assert stopped.wait(2)
        raise primary

    def cancel():
        stopped.set()
        raise TimeoutError()

    client = SimpleNamespace(download=receive, cancel=cancel)
    with pytest.raises(RelayError) as caught:
        transfer._injected_download(
            client, REPO, FIRST, tmp_path, {}, 7, lambda wait: False, "Stalled"
        )
    assert caught.value is primary
    assert primary.data["watchdog_error"]["class"] == "TRANSIENT"
    assert primary.data["cleanup_error"]["class"] == "TRANSIENT"


@pytest.mark.parametrize(
    "cause", ["close", "terminate", "timeout", "unreaped", "missing"]
)
def test_process_teardown_preserves_integrity(tmp_path, cause):
    process = Mock(pid=42, exitcode=0 if cause == "missing" else 7)
    process.is_alive.return_value = cause == "unreaped"
    if cause in ("terminate", "timeout"):
        process.is_alive.side_effect = [True, True, False]
        process.terminate.side_effect = (
            RuntimeError() if cause == "terminate" else TimeoutError()
        )
    else:
        process.close.side_effect = TimeoutError()
    with (
        pytest.raises(RelayError) as caught,
        transfer._attempt_folder(tmp_path) as stage,
    ):
        transfer._monitor_process(
            process, lambda wait: True, "Stalled", bytearray(3), "cn", stage, 7
        )
    assert caught.value.exit_code == 7
    assert caught.value.data["cleanup_error"]
    assert stage.exists() == (cause == "unreaped")
    if cause == "unreaped":
        assert caught.value.data["unreaped"]
        process.close.assert_not_called()


def test_child_integrity_observed_before_slow_teardown(tmp_path):
    process = Mock(pid=42, exitcode=None)
    process.is_alive.side_effect = [True, False, False]
    status = bytearray([7, 0, 0])
    with pytest.raises(RelayError) as caught:
        transfer._monitor_process(
            process, lambda wait: False, "Stalled", status, "cn", tmp_path, 7
        )
    assert caught.value.exit_code == 7
    assert caught.value.data["watchdog_error"]["class"] == "TRANSIENT"
    process.terminate.assert_called_once_with()
    process.close.assert_called_once_with()


def test_watchdog_kill_during_child_close_is_not_switchable(tmp_path):
    process = Mock(pid=42, exitcode=None)
    process.is_alive.side_effect = [True, False, False]
    with pytest.raises(RelayError) as caught:
        transfer._monitor_process(
            process,
            lambda wait: False,
            "Stalled",
            bytearray([0, 6, 0]),
            "ai",
            tmp_path,
            7,
        )
    assert caught.value.exit_code == 6 and not caught.value.retryable
    assert caught.value.data["close_errors"][0]["site"] == "ai"


@pytest.mark.parametrize("integrity", [False, True])
def test_all_worker_cleanup_errors_prevent_failover(
    dual_store, pull_options, capsys, monkeypatch, integrity
):
    started = threading.Barrier(2)
    cleanup = error_details(RelayError(8, "Failed cleanup"))

    def fail(a, h, repo, part, *args, **kwargs):
        started.wait(5)
        if part["index"] == 0:
            raise RelayError(7 if integrity else 6, "First failure")
        raise RelayError(6, "Second failure", data={"cleanup_error": cleanup})

    monkeypatch.setattr(transfer, "stage_part", fail)
    report = failed_data(
        capsys, *pull_options, "--workers", 2, rc=7 if integrity else 6
    )
    assert report["sites"]["cn"]["error"]["message"] == "First failure"
    assert not report["sites"]["cn"]["error"]["retryable"]
    assert report["cleanup_error"] == cleanup
    assert "failover" not in report
    dual_store.apis["ai"].download_file.assert_not_called()


def test_worker_aggregation_retains_all_unreaped_and_close_diagnostics():
    started = threading.Barrier(4)
    close = dict(error_details(RelayError(6, "Close failed")), site="cn")

    def fail(i):
        started.wait(5)
        if i == 1:
            raise RelayError(7, "Integrity failure")
        if i == 3:
            raise RelayError(6, "Timeout", data={"close_errors": [close]})
        raise transfer._UnreapedDownload(8, f"Cannot reap child {i}")

    with pytest.raises(RelayError) as caught:
        transfer._run_part_workers(4, range(4), fail, threading.Event())
    assert caught.value.exit_code == 7
    report = caught.value.data
    assert report["unreaped"] and report["unreaped_workers"] == [0, 2]
    assert [e["message"] for e in report["cleanup_errors"]] == [
        "Cannot reap child 0",
        "Cannot reap child 2",
    ]
    assert report["close_errors"] == [close]


OFFLINE_DOWNLOAD = """
from pathlib import Path
from types import SimpleNamespace

class HubApi:
    def __init__(self, *, token, endpoint):
        self.openapi = self.legacy = SimpleNamespace()

    def download_file(self, *, local_dir, file_path, **kwargs):
        path = Path(local_dir) / "data"
        path.write_bytes(b"ok")
        if file_path == "stuck":
            unlink = Path.unlink
            def deny_private_link(name, *args, **kwargs):
                if name == path:
                    raise PermissionError("private staging detail")
                return unlink(name, *args, **kwargs)
            Path.unlink = deny_private_link
        return path

    def close(self):
        raise TimeoutError("private SDK detail")
"""


@pytest.mark.parametrize(
    "name,content,rc", [(FIRST, b"ok", 6), (FIRST, b"no", 7), ("stuck", b"ok", 8)]
)
def test_child_close_classification_survives_spawn(
    store, tmp_path, monkeypatch, name, content, rc
):
    sdk = tmp_path / "modelscope_hub"
    sdk.mkdir()
    (sdk / "__init__.py").touch()
    (sdk / "api.py").write_text(OFFLINE_DOWNLOAD)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    part = {"index": 0, "size_bytes": 2, "sha256": digest(content)}
    with hub.managed_hub(hub.Hub(ResolvedSite("cn", TOKEN, "direct"), 10)) as client:
        client.worker = ("direct", "cn", TOKEN, 10)
        with pytest.raises(RelayError) as caught:
            transfer._download_with_stall_watchdog(
                client, REPO, name, tmp_path, part, 10
            )
    assert caught.value.exit_code == rc
    assert not caught.value.retryable
    close = caught.value.data["close_errors"][0]
    assert close["site"] == "cn" and close["class"] == "TRANSIENT"
    assert "private SDK detail" not in str(caught.value.data)
    if name == "stuck":
        assert caught.value.data["cleanup_error"]["class"] == "GUARDRAIL"
        assert "private staging detail" not in str(caught.value.data)
