"""Interrupt propagation across probe pipes and multi-site listings."""

import multiprocessing
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from conftest import HTTP, REPO, assert_sessions_closed, failure

from ms_relay import routing
from ms_relay.config import SITES
from ms_relay.errors import RelayError, classify_error


def test_probe_pipe_eof_is_a_transport_failure():
    reader = Mock()
    reader.recv.side_effect = EOFError()
    with pytest.raises(RelayError) as caught:
        routing._receive_probe(reader, "cn")
    assert classify_error(caught.value).exit_code == 6


def _wrapped_interrupt():
    error = RelayError(6, "SDK timeout")
    error.__cause__ = KeyboardInterrupt()
    return error


def _grouped_interrupt():
    return BaseExceptionGroup("SDK errors", [TimeoutError(), KeyboardInterrupt()])


@pytest.mark.parametrize("step", ["kill", "join", "is_alive", "close"])
def test_probe_reaper_defers_interrupt_until_closed(monkeypatch, step):
    process = Mock(pid=42)
    interrupt = KeyboardInterrupt()
    clock = Mock()
    clock.monotonic.side_effect = [10, 13]
    monkeypatch.setattr(routing, "time", clock)
    process.is_alive.side_effect = [True, False]
    if step == "is_alive":
        process.is_alive.side_effect = [True, interrupt, False]
    else:
        getattr(process, step).side_effect = [interrupt, None]
    with pytest.raises(KeyboardInterrupt) as caught:
        routing._reap_probe(process)
    assert caught.value is interrupt
    assert getattr(process, step).call_count == (3 if step == "is_alive" else 2)
    assert process.kill.called and process.close.called
    assert process.is_alive.call_count >= 2
    waits = [call.args[0] for call in process.join.call_args_list]
    assert waits == ([5, 2] if step == "join" else [5])


@pytest.mark.parametrize(
    "failure,expected", [(OSError, KeyboardInterrupt), (EOFError, EOFError)]
)
def test_kill_interrupt_and_secondary_shutdown_errors(tmp_path, failure, expected):
    scratch = tmp_path / "probe"
    scratch.mkdir()
    process = Mock(pid=42)
    process.is_alive.side_effect = [True, False]
    process.kill.side_effect = [KeyboardInterrupt(), OSError()]
    process.join.side_effect = OSError()
    process.close.side_effect = failure()
    with pytest.raises(expected):
        routing._reap_probe(process, scratch)
    process.join.assert_called_once_with(5)
    process.close.assert_called_once()
    assert not scratch.exists()


@pytest.mark.parametrize("alive", [True, False])
def test_interrupted_kill_keeps_scratch_until_reaped(
    automatic_config, monkeypatch, alive
):
    context = Mock()
    process = context.Process.return_value
    process.pid = 42
    process.is_alive.side_effect = [True, alive]
    process.kill.side_effect = (
        KeyboardInterrupt() if alive else [KeyboardInterrupt(), None]
    )
    monkeypatch.setattr(routing, "_use_local_probe", lambda: False)
    monkeypatch.setattr(routing.multiprocessing, "get_context", lambda _: context)
    monkeypatch.setattr(routing, "_ready_probes", lambda *_: ())
    with pytest.raises(KeyboardInterrupt):
        routing.probe_ranked(automatic_config, ["cn"], 2)
    scratch = Path(context.Process.call_args.kwargs["kwargs"]["scratch"])
    assert scratch.exists() is alive
    process.join.assert_called_once_with(5)
    assert process.close.call_count == (0 if alive else 1)


@pytest.mark.parametrize("close_fails", [False, True])
def test_probe_timeout_keeps_site_diagnostics_on_scratch_cleanup_failure(
    automatic_config, monkeypatch, close_fails
):
    context = Mock()
    process = context.Process.return_value
    process.pid = 42
    process.is_alive.side_effect = [True, False]
    if close_fails:
        process.close.side_effect = PermissionError("private close detail")
    monkeypatch.setattr(routing, "_use_local_probe", lambda: False)
    monkeypatch.setattr(routing.multiprocessing, "get_context", lambda _: context)
    monkeypatch.setattr(routing, "_ready_probes", lambda *_: ())
    remove = Mock(side_effect=TimeoutError("private scratch detail"))
    monkeypatch.setattr(routing.shutil, "rmtree", remove)
    with pytest.raises(RelayError) as caught:
        routing.probe_ranked(automatic_config, ["cn"], 2)
    error = caught.value
    assert error.exit_code == 6 and not error.retryable
    assert error.data["network"] == automatic_config.network
    site = error.data["sites"]["cn"]
    assert not site["ok"] and site["error"]["message"] == "Probe timed out"
    first = error.data["cleanup_error"]
    failures = error.data.get("cleanup_errors", [first])
    assert failures[0] == first
    assert [e["class"] for e in failures] == (
        ["GUARDRAIL", "TRANSIENT"] if close_fails else ["TRANSIENT"]
    )
    assert "private" not in repr(error.data)
    scratch = context.Process.call_args.kwargs["kwargs"]["scratch"]
    remove.assert_called_once_with(scratch)


def test_mixed_probe_results_survive_scratch_cleanup_failure(
    automatic_config, monkeypatch
):
    replies = {"cn": (3, "Token rejected", None, ()), "ai": (0, "bob", 0.012, ())}

    def process(*, target, args, kwargs):
        sender, resolved, *_ = args
        child = Mock(pid=42)
        child.start.side_effect = lambda: sender.send(replies[resolved.site])
        child.is_alive.return_value = False
        return child

    context = Mock(Process=process)
    monkeypatch.setattr(routing, "_use_local_probe", lambda: False)
    monkeypatch.setattr(routing.multiprocessing, "get_context", lambda _: context)
    remove = Mock(side_effect=[PermissionError("private scratch detail"), None])
    monkeypatch.setattr(routing.shutil, "rmtree", remove)
    promote = Mock(wraps=routing._promote_probe)
    monkeypatch.setattr(routing, "_promote_probe", promote)
    with pytest.raises(RelayError) as caught:
        routing.probe_ranked(automatic_config, SITES, 2)
    error = caught.value
    assert error.exit_code == 8 and not error.retryable
    assert error.data["cleanup_error"]["class"] == "GUARDRAIL"
    assert error.data["network"] == automatic_config.network
    sites = error.data["sites"]
    assert not sites["cn"]["ok"] and sites["cn"]["error"]["class"] == "AUTH"
    assert sites["ai"]["ok"] and sites["ai"]["authenticated"]
    assert sites["ai"]["username"] == "bob" and sites["ai"]["rtt_ms"] == 12
    assert "private" not in repr(error.data)
    assert remove.call_count == 2
    promote.assert_not_called()


@pytest.mark.parametrize(
    "failure,expected",
    [
        (KeyboardInterrupt, KeyboardInterrupt),
        (_wrapped_interrupt, KeyboardInterrupt),
        (_grouped_interrupt, KeyboardInterrupt),
        (EOFError, RelayError),
    ],
)
def test_cancelled_probe_terminal_error_prevents_promotion(
    automatic_config, dual_store, monkeypatch, failure, expected
):
    started = threading.Event()
    closed = threading.Event()
    workers = []
    ready = routing._ready_probes

    def blocked():
        workers.append(threading.current_thread())
        started.set()
        assert closed.wait(4)
        raise failure()

    def expire_after_ai(pending, deadline):
        assert started.wait(2)
        yield next(ready(pending, deadline))

    dual_store.api.whoami.side_effect = blocked
    dual_store.api.openapi._session.close.side_effect = closed.set
    promote = Mock(wraps=routing._promote_probe)
    monkeypatch.setattr(routing, "_ready_probes", expire_after_ai)
    monkeypatch.setattr(routing, "_promote_probe", promote)
    with pytest.raises(expected) as caught:
        routing.probe_ranked(automatic_config, SITES, 2)
    if expected is RelayError:
        assert caught.value.exit_code == 7
    promote.assert_not_called()
    assert len(workers) == 1 and not workers[0].is_alive()
    for api in dual_store.apis.values():
        api.whoami.assert_called_once()
        assert_sessions_closed(api)


@pytest.mark.parametrize("stage", ["whoami", "close", "close_after_failure"])
@pytest.mark.parametrize(
    "interrupt", [KeyboardInterrupt, _wrapped_interrupt, _grouped_interrupt]
)
def test_child_interrupt_crosses_probe_pipe(automatic_config, store, stage, interrupt):
    if stage == "whoami":
        store.api.whoami.side_effect = interrupt()
    else:
        store.api.openapi._session.close.side_effect = interrupt()
        if stage == "close_after_failure":
            store.api.whoami.side_effect = RelayError(3, "Token rejected")

    reader, sender = multiprocessing.Pipe(duplex=False)
    with reader, patch.object(sender, "send", wraps=sender.send) as send:
        routing._probe_worker(
            sender, automatic_config.resolve("cn"), 2, time.monotonic() + 2
        )
        send.assert_called_once_with((None, None, None, ()))
        with pytest.raises(KeyboardInterrupt):
            routing._receive_probe(reader, "cn")
    assert_sessions_closed(store.api)


@pytest.mark.parametrize("stage", ["resolve", "receive"])
def test_wrapped_interrupt_aborts_probe_selection(
    automatic_config, dual_store, monkeypatch, stage
):
    error = _wrapped_interrupt()
    fail = Mock(side_effect=error)
    if stage == "resolve":
        monkeypatch.setattr(automatic_config, "resolve", fail)
    else:
        monkeypatch.setattr(routing, "_receive_probe", fail)
    with pytest.raises(RelayError) as caught:
        routing.probe_ranked(automatic_config, SITES, 2)
    assert caught.value is error
    fail.assert_called_once()
    if stage == "resolve":
        assert not dual_store.calls


def test_wrapped_whoami_interrupt_prevents_healthy_fallback(dual_store, cli):
    dual_store.api.whoami.side_effect = _wrapped_interrupt()
    error = cli("doctor", rc=1)
    assert error["class"] == "UNKNOWN" and not error["retryable"]
    for api in dual_store.apis.values():
        assert_sessions_closed(api)


def test_probe_integrity_takes_priority_over_interrupt(dual_store, cli):
    error = RelayError(7, "Integrity check failed")
    error.__cause__ = KeyboardInterrupt()
    dual_store.api.whoami.side_effect = error
    assert cli("doctor", rc=7)["class"] == "INTEGRITY"


def test_unknown_probe_error_still_allows_healthy_fallback(dual_store, cli):
    dual_store.api.whoami.side_effect = RuntimeError()
    report = cli("doctor")
    assert report["site"] == "ai"
    assert report["sites"]["cn"]["error"]["class"] == "UNKNOWN"


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, _wrapped_interrupt])
def test_interrupted_listing_reports_site_and_stops(dual_store, capsys, interrupt):
    dual_store.api.list_repo_files.side_effect = interrupt()
    result = failure(capsys, "ls", "--all-sites", "--repo", REPO, rc=1)
    assert result["error"]["class"] == "UNKNOWN"
    groups = result["data"]["sites"]
    assert list(groups) == ["cn"]
    assert groups["cn"]["site"] == "cn"
    assert groups["cn"]["error"]["class"] == "UNKNOWN"
    dual_store.api.list_repo_files.assert_called_once()
    assert_sessions_closed(dual_store.api)
    dual_store.apis["ai"].whoami.assert_not_called()


def test_listing_interrupt_takes_priority_over_earlier_auth_error(dual_store, capsys):
    dual_store.api.whoami.side_effect = HTTP(401)
    dual_store.apis["ai"].whoami.side_effect = _wrapped_interrupt()
    result = failure(capsys, "ls", "--all-sites", "--repo", REPO, rc=1)
    groups = result["data"]["sites"]
    assert groups["cn"]["error"]["class"] == "AUTH"
    assert groups["ai"]["error"]["class"] == "UNKNOWN"
    for api in dual_store.apis.values():
        assert_sessions_closed(api)
