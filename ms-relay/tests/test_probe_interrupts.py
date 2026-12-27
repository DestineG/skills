"""Interrupt propagation across probe pipes and multi-site listings."""

import multiprocessing
import time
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


@pytest.mark.parametrize("stage", ["whoami", "close", "close_after_failure"])
@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, _wrapped_interrupt])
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
