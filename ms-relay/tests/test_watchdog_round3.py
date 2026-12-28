"""Offline coverage for interrupt, integrity and reaping races."""

from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, call

import pytest
from conftest import FIRST, REPO, TOKEN, assert_no_deletion, failure

from ms_relay import transfer
from ms_relay.errors import RelayError, is_interrupted
from ms_relay.manifest import digest


@pytest.mark.parametrize("status", [[1, 0, 0], [0, 6, 0], [0, 6, 8]])
def test_monitor_interrupt_survives_child_status(tmp_path, status):
    interrupt = KeyboardInterrupt()
    process = Mock(pid=42, exitcode=None)
    process.is_alive.return_value = False
    with pytest.raises(RelayError) as caught:
        transfer._monitor_process(
            process, Mock(side_effect=interrupt), "Stall", status, "cn", tmp_path, 7
        )
    error = caught.value
    assert error.exit_code == 1 and error.error_class == "UNKNOWN"
    assert error.__cause__ is interrupt
    if status[1]:
        close = error.data["close_errors"][0]
        assert close["class"] == "TRANSIENT" and close["site"] == "cn"
    if status[2]:
        assert error.data["cleanup_error"]["class"] == "GUARDRAIL"


def test_monitor_reaper_interrupt_keeps_cause(tmp_path, monkeypatch):
    interrupt = KeyboardInterrupt()
    (tmp_path / "verified").write_bytes(b"ok")
    monkeypatch.setattr(transfer, "_reap_download", lambda process: [interrupt])
    with pytest.raises(RelayError) as caught:
        transfer._monitor_process(
            Mock(pid=42, exitcode=0),
            lambda wait: True,
            "Stall",
            [0] * 3,
            "cn",
            tmp_path,
            7,
        )
    assert caught.value.exit_code == 1 and caught.value.__cause__ is interrupt
    assert caught.value.data["cleanup_error"]["class"] == "UNKNOWN"


@pytest.mark.parametrize("alive", [False, True, OSError()])
def test_pid_interrupt_defers_until_bounded_reap(tmp_path, alive):
    interrupt = KeyboardInterrupt()
    process = Mock(exitcode=None)
    type(process).pid = PropertyMock(side_effect=interrupt)
    process.is_alive.side_effect = [True, True, alive]
    with (
        pytest.raises(RelayError) as caught,
        transfer._attempt_folder(tmp_path) as folder,
    ):
        transfer._monitor_process(
            process, lambda wait: False, "Stall", bytearray(4), "cn", folder, 7
        )
    error = caught.value
    assert error.exit_code == 1 and error.__cause__ is interrupt
    assert not error.retryable
    assert process.method_calls == [
        call.start(),
        call.is_alive(),
        call.terminate(),
        call.join(2),
        call.is_alive(),
        call.kill(),
        call.join(5),
        call.is_alive(),
    ] + ([call.close()] if alive is False else [])
    assert folder.exists() == (alive is not False)
    assert error.data.get("unreaped", False) == (alive is not False)


@pytest.mark.parametrize("wrapped", [False, True])
def test_injected_download_interrupt_survives_watchdog(tmp_path, wrapped):
    primary = KeyboardInterrupt()
    if wrapped:
        primary = OSError()
        primary.__cause__ = KeyboardInterrupt()
    client = SimpleNamespace(download=Mock(side_effect=primary), cancel=Mock())
    with pytest.raises(RelayError) as caught:
        transfer._injected_download(
            client, REPO, FIRST, tmp_path, {}, 7, lambda wait: False, "Stall"
        )
    assert caught.value.exit_code == 1 and caught.value.__cause__ is primary
    assert is_interrupted(caught.value)
    assert caught.value.data["watchdog_error"]["class"] == "TRANSIENT"
    client.cancel.assert_called_once_with()


def test_interrupted_clean_readback_stops_before_peer(
    dual_store, mirror, capsys, monkeypatch
):
    def without_part_hash(**kwargs):
        items = dual_store.files(**kwargs)
        for item in items:
            if item.path == FIRST:
                item.sha256 = None
        return items

    def interrupt_readback(**kwargs):
        if kwargs["file_path"] == FIRST:
            raise KeyboardInterrupt
        return dual_store.download(**kwargs)

    dual_store.api.list_repo_files.side_effect = without_part_hash
    dual_store.api.download_file.side_effect = interrupt_readback
    monkeypatch.setattr(transfer, "_wait_for_download", lambda *args: False)
    result = failure(
        capsys, "clean", "--from-receipt", mirror, "--site", "all", "--yes", rc=1
    )
    assert result["error"]["class"] == "UNKNOWN"
    report = result["data"]
    assert report["sites"]["cn"]["watchdog_error"]["class"] == "TRANSIENT"
    assert report["skipped_sites"] == ["ai"]
    dual_store.apis["ai"].whoami.assert_not_called()
    dual_store.apis["ai"].list_repo_files.assert_not_called()
    assert_no_deletion(dual_store)


@pytest.mark.parametrize(
    "status,interrupted,code",
    [
        ([0, 0, 0], False, 8),
        ([6, 6, 0], False, 8),
        ([7, 6, 0], False, 7),
        ([0, 6, 0], True, 1),
    ],
)
def test_unreaped_worker_precedence(tmp_path, status, interrupted, code):
    process = Mock(pid=42, exitcode=None)
    process.is_alive.return_value = True
    monitor = (
        Mock(side_effect=KeyboardInterrupt) if interrupted else Mock(return_value=False)
    )
    with (
        pytest.raises(RelayError) as caught,
        transfer._attempt_folder(tmp_path) as folder,
    ):
        transfer._monitor_process(process, monitor, "Stall", status, "cn", folder, 7)
    error = caught.value
    assert error.exit_code == code and not error.retryable
    assert folder.exists() and error.data["unreaped"]
    assert error.data["cleanup_error"]["class"] == "GUARDRAIL"
    if status[1]:
        assert error.data["close_errors"][0]["class"] == "TRANSIENT"
    process.close.assert_not_called()


@pytest.mark.parametrize("late", [False, True])
def test_download_child_serializes_chained_integrity(store, tmp_path, late):
    timeout = TimeoutError()
    integrity = RelayError(7, "Corrupt download")

    def close():
        # Exercise a chain exposed only during session teardown.
        timeout.__cause__ = integrity
        raise TimeoutError()

    if not late:
        timeout.__cause__ = integrity
    store.api.download_file.side_effect = timeout
    store.api.legacy._session.close.side_effect = close
    status = bytearray(3)
    part = {"size_bytes": 2, "sha256": digest(b"ok"), "_status": status}
    with pytest.raises(SystemExit) as caught:
        transfer._download_child(
            ("direct", "cn", TOKEN, 60), REPO, FIRST, tmp_path, part, None
        )
    assert caught.value.code == 7
    assert list(status) == [7, 6, 0]
