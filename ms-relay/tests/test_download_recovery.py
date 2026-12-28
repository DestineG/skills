"""Offline regressions for failures during and after a verified download."""

import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import FIRST, REPO, TOKEN, assert_sessions_closed, failed_data, failure

from ms_relay import hub, routing, transfer
from ms_relay.config import ResolvedSite
from ms_relay.errors import RelayError, error_details
from ms_relay.manifest import digest


@pytest.fixture
def pull_options(mirror, tmp_path, monkeypatch):
    # Rank CN first without a timing dependency.
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0))
    return ["pull", tmp_path / "out", "--from-receipt", mirror]


@pytest.fixture
def lazy_pull(pull_options, monkeypatch):
    def ranked(config, sites, timeout):
        clients = [routing._ProbedHub(config.resolve(s), timeout) for s in ("cn", "ai")]
        return clients, {"sites": {"cn": {}, "ai": {}}}

    monkeypatch.setattr("ms_relay.mirror.probe_ranked", ranked)
    return pull_options


def test_incomplete_lazy_client_blocks_retries_and_failover(
    dual_store, lazy_pull, capsys, monkeypatch
):
    constructor = Mock(side_effect=TimeoutError("private constructor detail"))
    monkeypatch.setattr(routing, "Hub", constructor)
    result = failure(capsys, *lazy_pull, "--retries", 2, rc=6)
    assert result["data"]["unresolved_cleanup"] and not result["error"]["retryable"]
    assert "failover" not in result["data"] and not dual_store.calls
    constructor.assert_called_once()


@pytest.mark.parametrize("close_fails", [False, True])
def test_lazy_setup_cleanup_closes_client_and_blocks_failover(
    dual_store, lazy_pull, capsys, monkeypatch, close_fails
):
    cleanup = hub.tempfile.TemporaryDirectory.cleanup
    failed = []

    def fail_setup(temp):
        cleanup(temp)
        # The SDK setup directory exits inside the first manifest read.
        if dual_store.calls and not failed:
            failed.append(temp.name)
            raise TimeoutError("private setup detail")

    if close_fails:
        dual_store.api.openapi._session.close.side_effect = PermissionError()
    monkeypatch.setattr(hub.tempfile.TemporaryDirectory, "cleanup", fail_setup)
    result = failure(capsys, *lazy_pull, "--retries", 0, rc=6)
    report = result["data"]
    assert not result["error"]["retryable"] and "failover" not in report
    assert report["cleanup_error"]["class"] == "TRANSIENT"
    assert not report["sites"]["cn"]["error"]["retryable"]
    assert "private setup detail" not in str(result)
    assert [site for site, _ in dual_store.calls] == ["cn"]
    assert_sessions_closed(dual_store.api)
    if close_fails:
        assert report["close_errors"][0]["class"] == "GUARDRAIL"
    for api in dual_store.apis.values():
        api.download_file.assert_not_called()


@pytest.mark.parametrize("close_fails", [False, True])
def test_close_failed_site_before_peer_pull(
    cli, dual_store, pull_options, capsys, close_fails
):
    events = []

    def offline(**kw):
        events.append("pull cn")
        raise TimeoutError

    def close():
        events.append("close cn")
        if close_fails:
            raise PermissionError

    def peer(**kw):
        if kw["file_path"] == "manifest.json":
            events.append("pull ai")
        return dual_store.download(site="ai", **kw)

    dual_store.api.download_file.side_effect = offline
    dual_store.api.openapi._session.close.side_effect = close
    ai = dual_store.apis["ai"]
    ai.download_file.side_effect = peer
    ai.openapi._session.close.side_effect = lambda: events.append("close ai")
    args = [*pull_options, "--retries", 0]
    if close_fails:
        report = failure(capsys, *args, rc=6)
        assert not report["error"]["retryable"]
        assert "failover" not in report["data"]
        assert report["data"]["close_errors"][0]["class"] == "GUARDRAIL"
        assert events == ["pull cn", "close cn", "close ai"]
        ai.download_file.assert_not_called()
    else:
        assert cli(*args)["site"] == "ai"
        assert events == ["pull cn", "close cn", "pull ai", "close ai"]
    for api in dual_store.apis.values():
        assert_sessions_closed(api)


def test_unlock_failure_preserves_integrity(
    dual_store, pull_options, capsys, monkeypatch
):
    lock = transfer.push_lock

    @contextmanager
    def failed_unlock(*args, **kwargs):
        try:
            with lock(*args, **kwargs):
                yield
        finally:
            raise TimeoutError("private unlock detail")

    monkeypatch.setattr(transfer, "push_lock", failed_unlock)
    dual_store.data[FIRST] = b"other"
    report = failed_data(capsys, *pull_options, "--workers", 1, rc=7)
    assert report["sites"]["cn"]["error"]["class"] == "INTEGRITY"
    assert report["cleanup_error"]["class"] == "TRANSIENT"
    assert "private unlock detail" not in str(report)
    dual_store.apis["ai"].download_file.assert_not_called()


@pytest.fixture
def failed_unlock(monkeypatch):
    lock = transfer.push_lock

    @contextmanager
    def fail(folder, *, operation):
        with lock(folder, operation=operation):
            yield
        raise TimeoutError

    monkeypatch.setattr(transfer, "push_lock", fail)


@pytest.mark.parametrize("version", [1, 2])
def test_completed_pull_survives_unlock_failure(
    dual_store, original, pull_options, capsys, failed_unlock, version
):
    sha = digest(dual_store.data["manifest.json"])
    if version == 1:
        pull_options[-1] = original
        pull_options.extend(["--clean", "--yes"])
    result = failure(capsys, *pull_options, rc=6)
    data = result["data"]
    assert not result["error"]["retryable"]
    assert data["cleanup_error"]["class"] == "TRANSIENT"
    assert data["schema_version"] == version and data["manifest_sha256"] == sha
    assert data["restored"] == 2 and (pull_options[1] / "a").read_bytes() == b"alpha"
    if version == 1:
        assert data["clean"]["repo_deleted"]
    else:
        assert data["sites"]["cn"]["error"]["class"] == "TRANSIENT"
        assert "failover" not in data
    dual_store.apis["ai"].download_file.assert_not_called()


def test_completed_push_survives_unlock_failure(store, src, capsys, failed_unlock):
    args = ["push", src, "--transfer-id", "demo", "--consume"]
    result = failure(capsys, *args, rc=6)
    data = result["data"]
    assert not result["error"]["retryable"]
    assert data["cleanup_error"]["class"] == "TRANSIENT"
    assert data["manifest_sha256"] == digest(store.data["manifest.json"])
    assert data["consumed_files"] == ["a", "manifest.json"]
    assert not list(src.iterdir())


@pytest.mark.parametrize("operation", ["push", "pull"])
def test_staging_contention_has_no_cleanup_report(tmp_path, operation):
    with (
        transfer.push_lock(tmp_path, operation=operation),
        pytest.raises(RelayError) as caught,
        transfer.staging_lock(tmp_path, operation=operation, result={}),
    ):
        pytest.fail("Contending lock was granted")
    assert caught.value.exit_code == 8 and caught.value.data is None


@pytest.mark.parametrize("version", [1, 2])
def test_verified_report_survives_owned_shard_cleanup_failure(
    dual_store, original, pull_options, capsys, monkeypatch, version
):
    dest = pull_options[1]
    dest.mkdir()
    (dest / "a").write_bytes(b"alpha")
    unlink = Path.unlink

    def fail_shard(path, *args, **kwargs):
        if path.name == "000001" and path.is_relative_to(dest):
            raise TimeoutError
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_shard)
    if version == 1:
        pull_options[-1] = original
    report = failed_data(capsys, *pull_options, rc=6)
    assert report["restored"] == report["skipped"] == 1
    assert report["state"] == "complete" and report["site"] == "cn"
    assert report["manifest_sha256"] == digest(dual_store.data["manifest.json"])
    assert report["schema_version"] == version
    assert report["cleanup_error"]["class"] == "TRANSIENT"
    assert (dest / "manifest.json").read_bytes() == b"user payload"
    dual_store.apis["ai"].download_file.assert_not_called()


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
