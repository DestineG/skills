"""Offline diagnostics across the probe worker pipe and parent cleanup."""

import multiprocessing
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from conftest import assert_sessions_closed

from ms_relay import hub, routing
from ms_relay.config import SITES
from ms_relay.errors import RelayError, classify_error, is_interrupted


def test_setup_cleanup_timeout_stays_nonretryable(automatic_config, store, monkeypatch):
    @contextmanager
    def setup_directory():
        yield "unused"
        raise TimeoutError("private setup detail")

    monkeypatch.setattr(
        hub, "tempfile", SimpleNamespace(TemporaryDirectory=setup_directory)
    )
    with pytest.raises(RelayError) as caught:
        routing.probe_ranked(automatic_config, ["cn"], 2)
    error = caught.value
    assert error.exit_code == 6 and error.unresolved_cleanup and not error.retryable
    site = error.data["sites"]["cn"]
    assert site["unresolved_cleanup"] and not site["error"]["retryable"]
    assert site["error"]["message"] == "TimeoutError"
    assert site["cleanup_error"] == error.data["cleanup_error"]
    assert site["cleanup_error"]["class"] == "TRANSIENT"
    assert "private" not in repr(error.data)
    assert_sessions_closed(store.api)


def test_probe_pipe_sends_only_safe_teardown_fields(automatic_config, monkeypatch):
    first = {"class": "TRANSIENT", "message": "private detail", "retryable": False}
    second = dict(first, **{"class": "GUARDRAIL", "extra": object()})
    data = {
        "cleanup_error": first,
        "cleanup_errors": [first, second],
        "close_errors": [first],
        "unreaped": True,
        "private": "private worker detail",
    }
    error = RelayError(6, "Probe timed out", data=data)
    monkeypatch.setattr(routing, "_probe_identity", Mock(side_effect=error))
    reader, sender = multiprocessing.Pipe(duplex=False)
    with reader, patch.object(sender, "send", wraps=sender.send) as send:
        routing._probe_worker(
            sender, automatic_config.resolve("cn"), 2, time.monotonic() + 2
        )
        assert "private" not in repr(send.call_args)
        assert send.call_args.args[0][3]["retryable"] is False
        with pytest.raises(RelayError) as caught:
            routing._receive_probe(reader, "cn")
    error = caught.value
    assert error.unresolved_cleanup and not error.retryable
    assert error.data["unreaped"] and error.data["unresolved_cleanup"]
    assert error.data["cleanup_error"] == error.data["cleanup_errors"][0]
    assert [d["class"] for d in error.data["cleanup_errors"]] == [
        "TRANSIENT",
        "GUARDRAIL",
    ]
    assert not error.data["cleanup_error"]["retryable"]
    assert "extra" not in error.data["cleanup_errors"][1]
    assert error.data["close_errors"][0]["site"] == "cn"
    assert not error.data["close_errors"][0]["retryable"]


def _probes(monkeypatch, *, healthy_peer, unreaped):
    children = {}

    def process(*, target, args, kwargs):
        sender, resolved, *_ = args
        child = children[resolved.site] = Mock(pid=42)
        child.is_alive.return_value = unreaped and resolved.site == "cn"
        if resolved.site == "cn":
            reply = 3, "Token rejected", None, {}
        elif healthy_peer:
            reply = 0, "bob", 0.012, ()
        else:
            reply = 6, "TimeoutError", None, {}
        child.start.side_effect = lambda: sender.send(reply)
        return child

    context = SimpleNamespace(Process=process)
    monkeypatch.setattr(routing, "_use_local_probe", lambda: False)
    monkeypatch.setattr(routing.multiprocessing, "get_context", lambda _: context)
    return children


def test_all_failed_results_survive_unreaped_probe(automatic_config, monkeypatch):
    children = _probes(monkeypatch, healthy_peer=False, unreaped=True)
    with pytest.raises(RelayError) as caught:
        routing.probe_ranked(automatic_config, SITES, 2)
    error = caught.value
    assert error.exit_code == 8 and error.data["unreaped"]
    assert error.data["network"] == automatic_config.network
    sites = error.data["sites"]
    assert sites["cn"]["error"]["class"] == "AUTH"
    assert sites["ai"]["error"]["class"] == "TRANSIENT"
    assert error.__cause__.exit_code == 6
    children["cn"].close.assert_not_called()


def test_unreaped_probe_retains_peer_cleanup_and_stop_errors():
    process = Mock(pid=42)
    process.is_alive.return_value = True
    process.kill.side_effect = PermissionError("private kill detail")
    process.join.side_effect = TimeoutError("private join detail")
    prior = {"class": "UNKNOWN", "message": "Previous cleanup error"}
    close = [{"site": "ai", "class": "GUARDRAIL"}]
    primary = RelayError(
        6, "Timeout", data={"cleanup_error": prior, "close_errors": close}
    )
    with pytest.raises(RelayError) as caught:
        routing._reap_probe(process, primary=primary)
    error = caught.value
    assert error.__cause__ is primary
    assert error.data["cleanup_error"] == prior and error.data["close_errors"] == close
    assert [d["class"] for d in error.data["cleanup_errors"]] == [
        "UNKNOWN",
        "GUARDRAIL",
        "TRANSIENT",
    ]
    assert "private" not in repr(error.data)


@pytest.mark.parametrize(
    "failure, unreaped, code",
    [
        (PermissionError, True, 8),
        (EOFError, False, 7),
        (KeyboardInterrupt, False, 1),
        (EOFError, True, 7),
        (KeyboardInterrupt, True, 1),
    ],
)
def test_mixed_results_survive_peer_scratch_failure(
    automatic_config, monkeypatch, failure, unreaped, code
):
    children = _probes(monkeypatch, healthy_peer=True, unreaped=unreaped)
    remove = Mock(side_effect=[failure("private scratch detail"), None, None])
    monkeypatch.setattr(routing.shutil, "rmtree", remove)
    with pytest.raises(RelayError) as caught:
        routing.probe_ranked(automatic_config, SITES, 2)
    error = caught.value
    assert error.exit_code == classify_error(error).exit_code == code
    assert is_interrupted(error) is (failure is KeyboardInterrupt)
    assert not error.retryable and error.unresolved_cleanup
    assert error.data.get("unreaped", False) is unreaped
    assert error.data["cleanup_error"]["class"] == error.error_class
    assert error.data["network"] == automatic_config.network
    sites = error.data["sites"]
    assert sites["cn"]["error"]["class"] == "AUTH"
    assert sites["ai"]["ok"] and sites["ai"]["username"] == "bob"
    assert "private" not in repr(error.data)
    if unreaped:
        assert remove.call_count == (2 if failure is KeyboardInterrupt else 1)
        assert error.__cause__.data["cleanup_error"] == error.data["cleanup_error"]
        children["cn"].close.assert_not_called()


@pytest.mark.parametrize(
    "status, code",
    [(routing._PROBE_INTERRUPTED, 1), (routing._PROBE_INTEGRITY, 7)],
)
def test_late_probe_status_preserves_peer_teardown(status, code):
    teardown = {
        "sites": {"cn": {"ok": False}},
        "network": "direct",
        "cleanup_error": {"class": "GUARDRAIL"},
        "unreaped": True,
    }
    primary = RelayError(8, "Cannot stop site probe", data=teardown)
    with pytest.raises(RelayError) as caught:
        routing._reconcile_probes([bytearray([status])], primary)
    error = caught.value
    assert error.exit_code == code and error.data == teardown
    assert is_interrupted(error) is (code == 1)
