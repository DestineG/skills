"""Offline checks for the shared constructor and authentication deadline."""

import multiprocessing
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import assert_sessions_closed, install_probe_sdk

from ms_relay import routing
from ms_relay.config import SITES
from ms_relay.errors import RelayError

SLOW_SDK = """
import multiprocessing, os, tempfile, threading
from pathlib import Path
from types import SimpleNamespace

root = Path(__file__).parent

class HubApi:
    def __init__(self, *, token, endpoint):
        if not multiprocessing.parent_process():
            (root / "parent-init").touch()
            raise AssertionError("constructor on the dispatch path")
        assert not any(k.startswith('MODELSCOPE_API_TOKEN') for k in os.environ)
        self.site = endpoint.rsplit(".", 1)[-1]
        if (root / ("stall-" + self.site)).exists():
            (root / ("blocked-" + self.site)).write_text(tempfile.gettempdir())
            threading.Event().wait(30)
        self.openapi = self.legacy = SimpleNamespace()

    def whoami(self):
        (root / ("whoami-" + self.site)).touch()
        if (root / ("interrupt-" + self.site)).exists():
            raise KeyboardInterrupt()
        if (root / ("wrapped-" + self.site)).exists():
            raise TimeoutError("private wrapper") from KeyboardInterrupt()
        if (root / ("integrity-" + self.site)).exists():
            raise EOFError("private integrity detail") from KeyboardInterrupt()
        if (root / ("fail-whoami-" + self.site)).exists():
            raise TimeoutError("private authentication detail")
        return SimpleNamespace(username="bob")

    def close(self):
        (root / ("closed-" + self.site)).touch()
        if (root / ("stall-close-" + self.site)).exists():
            threading.Event().wait(30)
        if (root / ("fail-close-" + self.site)).exists():
            raise PermissionError("private close detail")
"""


@pytest.mark.parametrize("both", [False, True])
def test_spawn_reaps_stalled_constructors_without_starving_peer(
    automatic_config, tmp_path, monkeypatch, both
):
    slow_sdk = install_probe_sdk(tmp_path, monkeypatch, SLOW_SDK)
    (slow_sdk / "stall-cn").touch()
    if both:
        (slow_sdk / "stall-ai").touch()
    children = set(multiprocessing.active_children())
    threads = set(threading.enumerate())
    start = time.monotonic()
    if both:
        with pytest.raises(RelayError) as caught:
            routing.probe_ranked(automatic_config, SITES, 2)
        assert caught.value.exit_code == 6
        diagnostics = caught.value.data
        assert (slow_sdk / "blocked-ai").exists()
        assert not (slow_sdk / "whoami-ai").exists()
    else:
        ranked, diagnostics = routing.probe_ranked(automatic_config, SITES, 2)
        try:
            assert [(h.site, h.user) for h in ranked] == [("ai", "bob")]
            assert diagnostics["selection_reason"] == "fallback_only_healthy"
            assert (slow_sdk / "closed-ai").exists()
        finally:
            for h in ranked:
                h.close()
    assert time.monotonic() - start < 3
    assert (slow_sdk / "blocked-cn").exists()
    for marker in slow_sdk.glob("blocked-*"):
        assert not Path(marker.read_text()).exists()
    assert not (slow_sdk / "whoami-cn").exists()
    assert not (slow_sdk / "parent-init").exists()
    assert diagnostics["sites"]["cn"]["error"]["class"] == "TRANSIENT"
    assert set(multiprocessing.active_children()) <= children
    assert set(threading.enumerate()) <= threads


@pytest.mark.parametrize("failure", ["interrupt", "wrapped", "integrity"])
def test_spawn_terminal_failure_survives_blocked_close_before_promotion(
    automatic_config, tmp_path, monkeypatch, failure
):
    sdk = install_probe_sdk(tmp_path, monkeypatch, SLOW_SDK)
    (sdk / f"{failure}-cn").touch()
    (sdk / "stall-close-cn").touch()
    children = set(multiprocessing.active_children())
    promote = Mock(wraps=routing._promote_probe)
    monkeypatch.setattr(routing, "_promote_probe", promote)
    start = time.monotonic()
    with pytest.raises((KeyboardInterrupt, RelayError)) as caught:
        routing.probe_ranked(automatic_config, SITES, 2)
    assert time.monotonic() - start < 3
    assert (sdk / "closed-cn").exists() and (sdk / "closed-ai").exists()
    assert set(multiprocessing.active_children()) <= children
    promote.assert_not_called()
    if failure == "integrity":
        assert caught.value.exit_code == 7
        assert "private" not in str(caught.value)
    else:
        assert isinstance(caught.value, KeyboardInterrupt)


@pytest.mark.parametrize("healthy_peer", [False, True])
def test_spawn_preserves_classified_close_error_after_probe_failure(
    automatic_config, tmp_path, monkeypatch, healthy_peer
):
    sdk = install_probe_sdk(tmp_path, monkeypatch, SLOW_SDK)
    (sdk / "fail-whoami-cn").touch()
    (sdk / "fail-close-cn").touch()
    if healthy_peer:
        ranked, diagnostics = routing.probe_ranked(automatic_config, SITES, 5)
        for hub in ranked:
            hub.close()
        assert [hub.site for hub in ranked] == ["ai"]
    else:
        with pytest.raises(RelayError) as caught:
            routing.probe_ranked(automatic_config, ["cn"], 5)
        assert caught.value.exit_code == 6 and not caught.value.retryable
        diagnostics = caught.value.data
        assert diagnostics["close_errors"] == diagnostics["sites"]["cn"]["close_errors"]
    site = diagnostics["sites"]["cn"]
    assert site["error"]["class"] == "TRANSIENT" and not site["error"]["retryable"]
    assert [(e["site"], e["class"]) for e in site["close_errors"]] == [
        ("cn", "GUARDRAIL")
    ]
    assert "private" not in repr(diagnostics)
    assert (sdk / "closed-cn").exists()


def test_spawn_reports_close_failure_after_successful_authentication(
    automatic_config, tmp_path, monkeypatch
):
    sdk = install_probe_sdk(tmp_path, monkeypatch, SLOW_SDK)
    (sdk / "fail-close-cn").touch()
    with pytest.raises(RelayError) as caught:
        routing.probe_ranked(automatic_config, ["cn"], 5)
    assert caught.value.exit_code == 8
    close = caught.value.data["sites"]["cn"]["close_errors"]
    assert close[0]["class"] == "GUARDRAIL" and close[0]["site"] == "cn"
    assert "private" not in repr(caught.value.data)


def test_injected_constructor_returning_after_timeout_closes_once(
    automatic_config, dual_store, monkeypatch
):
    release = threading.Event()
    workers = []

    def factory(*, token, endpoint):
        site_token = token
        workers.append(threading.current_thread())
        if endpoint == SITES["cn"]:
            assert release.wait(4)
        return dual_store.factory(token=site_token, endpoint=endpoint)

    monkeypatch.setattr("modelscope_hub.api.HubApi", factory)
    ranked = []
    start = time.monotonic()
    try:
        ranked, diagnostics = routing.probe_ranked(automatic_config, SITES, 0.3)
        assert time.monotonic() - start < 0.8
        assert [h.site for h in ranked] == ["ai"]
        assert diagnostics["sites"]["cn"]["error"]["class"] == "TRANSIENT"
    finally:
        release.set()
        for h in ranked:
            h.close()
        for worker in workers:
            worker.join(2)
    assert len(workers) == 2 and not any(worker.is_alive() for worker in workers)
    dual_store.api.whoami.assert_not_called()
    dual_store.apis["ai"].whoami.assert_called_once()
    for api in dual_store.apis.values():
        assert_sessions_closed(api)


def test_expiry_during_construction_prevents_authentication(
    automatic_config, dual_store, monkeypatch
):
    now = 0.0

    def factory(*, token, endpoint):
        nonlocal now
        site_token = token
        now = 5.0
        return dual_store.factory(token=site_token, endpoint=endpoint)

    monkeypatch.setattr("modelscope_hub.api.HubApi", factory)
    monkeypatch.setattr(routing, "time", SimpleNamespace(monotonic=lambda: now))
    with pytest.raises(RelayError) as caught:
        routing.probe_ranked(automatic_config, ["cn"], 60)
    assert caught.value.exit_code == 6
    dual_store.api.whoami.assert_not_called()
    assert_sessions_closed(dual_store.api)


def test_expired_deadline_skips_dispatch(automatic_config, dual_store, monkeypatch):
    now = iter((0.0, 5.0))
    monkeypatch.setattr(
        routing, "time", SimpleNamespace(monotonic=lambda: next(now, 5.0))
    )
    with pytest.raises(RelayError) as caught:
        routing.probe_ranked(automatic_config, SITES, 60)
    assert caught.value.exit_code == 6
    assert not dual_store.calls
    assert all(
        site["error"]["class"] == "TRANSIENT"
        for site in caught.value.data["sites"].values()
    )


def test_reaper_allows_five_seconds_for_killed_worker():
    process = Mock(pid=42)
    process.is_alive.side_effect = [True, False]
    routing._reap_probe(process)
    process.kill.assert_called_once()
    process.join.assert_called_once_with(5)
    process.close.assert_called_once()
