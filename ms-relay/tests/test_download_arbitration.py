"""Failure precedence and worker lifetime through nested download failures."""

from concurrent.futures import CancelledError
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock

import pytest
from conftest import FIRST, failure

from ms_relay import hub, transfer
from ms_relay.errors import RelayError, classify_error, is_interrupted


def _nested_failure():
    unreaped = transfer._UnreapedDownload(8, "Child still writing")
    wrapper = TimeoutError()
    wrapper.__cause__ = ExceptionGroup("worker", [TimeoutError(), unreaped])
    unreaped.__context__ = wrapper
    return wrapper


def test_unreaped_in_cyclic_group_retains_attempt_and_blocks_peer(
    dual_store, mirror, tmp_path, capsys, monkeypatch
):
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0))
    attempts = []

    def fail(h, repo, name, folder, *args, **kwargs):
        assert name == FIRST
        attempts.append(folder)
        (folder / "active").write_bytes(b"in progress")
        raise _nested_failure()

    monkeypatch.setattr(transfer, "_download_with_stall_watchdog", fail)
    result = failure(
        capsys,
        "pull",
        tmp_path / "dest",
        "--from-receipt",
        mirror,
        "--workers",
        1,
        "--retries",
        2,
        rc=6,
    )
    assert len(attempts) == 1
    assert (attempts[0] / "active").read_bytes() == b"in progress"
    assert result["data"]["unreaped_workers"] == [0]
    assert result["data"]["unreaped"] and not result["error"]["retryable"]
    assert "failover" not in result["data"]
    dual_store.apis["ai"].download_file.assert_not_called()


@pytest.mark.parametrize("cancelled", [False, True])
def test_worker_retains_standalone_unresolved_cleanup(cancelled):
    sibling = RelayError(6, "Close pending", data={"unresolved_cleanup": True})
    if cancelled:
        original, sibling = sibling, CancelledError()
        sibling.__context__ = original
        assert not transfer._only_cancelled(sibling)
    with pytest.raises(RelayError) as caught:
        transfer._raise_part_failures([(0, TimeoutError()), (1, sibling)])
    error = classify_error(caught.value)
    assert error.data["unresolved_cleanup"] and not error.retryable


def test_child_status_retains_nested_unreaped_flag():
    status = bytearray(6)
    transfer._record_child_failure(status, _nested_failure())
    error = transfer._child_error(status, 6, "cn", 7)
    assert error.exit_code == 6 and not error.retryable
    assert error.data["unreaped"]


@pytest.mark.parametrize("recorded", [False, True])
def test_payload_guardrail_precedes_child_transport(tmp_path, monkeypatch, recorded):
    process = Mock(pid=10)
    process.is_alive.return_value = False
    # The child fails while the watchdog is checking its payload size.
    type(process).exitcode = PropertyMock(side_effect=[None, 6])
    status = bytearray([6 if recorded else 0, 0, 0, 0])
    monkeypatch.setattr(transfer, "_payload_bytes", Mock(side_effect=PermissionError))

    def monitor(wait):
        return transfer._wait_for_download(
            wait, tmp_path, FIRST, {"size_bytes": 5}, 5, 1
        )

    with pytest.raises(RelayError) as caught:
        transfer._monitor_process(process, monitor, "Stall", status, "cn", tmp_path, 7)
    error = caught.value
    assert error.exit_code == 8 and not error.retryable
    assert error.data["download_error"]["class"] == "TRANSIENT"
    assert error.data["watchdog_error"]["class"] == "GUARDRAIL"
    process.close.assert_called_once_with()


@pytest.mark.parametrize(
    "download,watchdog,code",
    [
        (TimeoutError(), PermissionError(), 8),
        (EOFError(), PermissionError(), 7),
        (KeyboardInterrupt(), PermissionError(), 1),
        (PermissionError(), EOFError(), 7),
        (PermissionError(), KeyboardInterrupt(), 1),
    ],
)
def test_injected_guardrail_precedence(download, watchdog, code):
    error = transfer._injected_failure(download, watchdog)
    assert error.exit_code == code and not error.retryable
    assert is_interrupted(error) == (code == 1)
