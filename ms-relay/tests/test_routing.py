"""Offline timing, probe diagnostics and isolation of identical remote names."""

import json
import os
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import HTTP, TOKEN, TOKEN_AI, TOKENS, assert_no_tokens

from ms_relay import hub
from ms_relay.config import SITES, Config, SiteProfile
from ms_relay.routing import probe_ranked
from ms_relay.standalone_entry import main


def assert_sessions_closed(api, count=1):
    for client in (api.openapi, api.legacy):
        assert client._session.close.call_count == count
        assert client._read_session.close.call_count == count


@pytest.fixture
def probe_config(dual_store):
    profiles = {site: SiteProfile(token, "test") for site, token in TOKENS.items()}
    return Config("ai", "direct", profiles)


def test_ranked_promotes_every_healthy_connection(
    dual_store, probe_config, monkeypatch
):
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0))
    ranked, diagnostics = probe_ranked(probe_config, ["ai", "cn"], 23)
    assert [h.site for h in ranked] == ["cn", "ai"]
    assert diagnostics["selection_reason"] == "tie_prefer_cn"
    for h in ranked:
        assert h.api is dual_store.apis[h.site]
        assert h.api.openapi._timeout == h.api.legacy._timeout == (23, 23)
        h.api.whoami.assert_called_once()
        assert_sessions_closed(h.api, 0)
        h.close()
        assert_sessions_closed(h.api)


def test_deadline_closes_stalled_session_and_joins_worker(dual_store, probe_config):
    api = dual_store.apis["ai"]
    started = threading.Event()
    closed = threading.Event()
    workers = []

    def stuck():
        workers.append(threading.current_thread())
        started.set()
        assert closed.wait(4)
        return api.whoami.return_value

    api.whoami.side_effect = stuck
    api.openapi._max_retries = 4
    api.openapi._session.close.side_effect = closed.set
    ranked, diagnostics = probe_ranked(probe_config, SITES, 0.2)
    try:
        assert started.is_set() and closed.is_set()
        assert not workers[0].is_alive()
        assert diagnostics["sites"]["ai"]["error"]["class"] == "TRANSIENT"
        assert [h.site for h in ranked] == ["cn"]
    finally:
        for h in ranked:
            h.close()
    assert api.openapi._max_retries == 4
    assert_sessions_closed(api)


def test_interrupted_probe_closes_both_clients(dual_store, probe_config):
    closed = threading.Event()
    dual_store.api.openapi._session.close.side_effect = closed.set
    dual_store.apis["ai"].whoami.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        probe_ranked(probe_config, SITES, 2)
    assert closed.wait(2)
    for api in dual_store.apis.values():
        assert_sessions_closed(api)


@pytest.mark.parametrize(
    "cn,ai,site,reason",
    [
        (0.06, 0.01, "ai", "lowest_latency"),
        (0.12, 0.01, "ai", "lowest_latency"),
        (0.059, 0.01, "cn", "tie_prefer_cn"),
        (0.01, 0.01, "cn", "tie_prefer_cn"),
        (0.01, 0.11, "cn", "lowest_latency"),
    ],
)
def test_parallel_rtt_new_push(cli, dual_store, src, monkeypatch, cn, ai, site, reason):
    clock = threading.local()
    both = threading.Barrier(2, timeout=2)
    monkeypatch.setattr(
        hub, "time", SimpleNamespace(monotonic=lambda: getattr(clock, "tick", 0.0))
    )
    for name, delay in (("cn", cn), ("ai", ai)):
        api = dual_store.apis[name]
        api.openapi._max_retries = 4

        def whoami(api=api, delay=delay):
            assert api.openapi._timeout == (5, 5)
            assert api.openapi._max_retries == 0
            both.wait()
            clock.tick = delay
            return api.whoami.return_value

        api.whoami.side_effect = whoami

    result = cli("push", src, "--endpoint", "auto", "--timeout", 12)
    assert result["site"] == site and result["selection_reason"] == reason
    assert sorted(dual_store.calls) == sorted(TOKENS.items())
    assert result["sites"]["cn"]["rtt_ms"] == round(cn * 1000)
    assert result["sites"]["ai"]["rtt_ms"] == round(ai * 1000)
    assert dual_store.apis[site].openapi._timeout == (12, 12)
    for name, api in dual_store.apis.items():
        api.whoami.assert_called_once()
        assert api.openapi._max_retries == 4
        assert_sessions_closed(api)
        assert api.upload_file.called == (name == site)
        assert api.create_repo.called == (name == site)
    owner = "alice" if site == "cn" else "bob"
    assert result["repo_id"] == f"{owner}/ms-relay-{result['transfer_id']}"


@pytest.mark.parametrize("mode", ["direct", "env"])
def test_hung_site_cannot_block_selection(cli, dual_store, mode):
    release = threading.Event()
    finished = threading.Event()
    started = threading.Event()

    def stuck():
        try:
            assert not any(k.startswith("MODELSCOPE_API_TOKEN") for k in os.environ)
            started.set()
            release.wait(4)
            raise TimeoutError(TOKEN_AI)
        finally:
            finished.set()

    dual_store.apis["ai"].whoami.side_effect = stuck
    start = time.monotonic()
    try:
        data = cli("doctor", "--timeout", 0.2, "--network", mode)
        assert started.is_set() and not finished.is_set()
        assert time.monotonic() - start < 1.5
        assert (
            data["site"] == "cn" and data["selection_reason"] == "fallback_only_healthy"
        )
        assert data["sites"]["ai"]["error"]["class"] == "TRANSIENT"
        assert os.environ["MODELSCOPE_API_TOKEN_AI"] == TOKEN_AI
    finally:
        release.set()
        assert finished.wait(2)


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_healthy_fallback_then_never_switch(cli, dual_store, src, status, capsys):
    dual_store.api.whoami.side_effect = HTTP(status, TOKEN + TOKEN_AI)
    ai = dual_store.apis["ai"]
    ai.upload_file.side_effect = HTTP(503, TOKEN_AI)
    assert main(["push", str(src), "--retries", "1", "--json"]) == 6
    out, err = capsys.readouterr()
    assert_no_tokens(out + err)
    data = json.loads(out)["data"]
    assert data["site"] == "ai"
    assert data["selection_reason"] == "fallback_only_healthy"
    assert data["sites"]["cn"]["error"]["class"] == (
        "AUTH" if status in (401, 403) else "TRANSIENT"
    )
    assert (
        data["repo_id"] in data["resume_hint"]
        and "--endpoint ai" in data["resume_hint"]
    )
    dual_store.api.create_repo.assert_not_called()
    dual_store.api.upload_file.assert_not_called()
    assert ai.upload_file.call_count == 2
    assert sorted(dual_store.calls) == sorted(TOKENS.items())


@pytest.mark.parametrize("cmd", ["doctor", "push"])
def test_both_fail_classification(dual_store, src, cmd, capsys):
    for api in dual_store.apis.values():
        api.openapi._max_retries = 3
    dual_store.api.whoami.side_effect = HTTP(401, TOKEN)
    dual_store.apis["ai"].whoami.side_effect = HTTP(429, TOKEN_AI)
    assert main([cmd, *([str(src)] if cmd == "push" else []), "--json", "-v"]) == 6
    out, err = capsys.readouterr()
    assert_no_tokens(out + err)
    payload = json.loads(out)
    assert payload["error"]["retryable"]
    statuses = payload["data"]["sites"]
    assert statuses["cn"]["error"]["class"] == "AUTH"
    assert statuses["ai"]["error"]["class"] == "TRANSIENT"
    assert not dual_store.repos
    for api in dual_store.apis.values():
        assert api.openapi._max_retries == 3
        assert_sessions_closed(api)


def test_ls_per_site_defaults_and_local_guard(cli, dual_store, src, tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[sites.cn]\ndefault_repo="alice/data"\n[sites.ai]\ndefault_repo="bob/data"'
    )
    assert "--all-sites" in cli("ls", "--config", cfg, rc=2)["message"]
    cli("ls", "--all-sites", rc=2)
    cli("ls", "--all-sites", "--endpoint", "cn", "--config", cfg, rc=2)
    assert not dual_store.calls
    for site in SITES:
        result = cli(
            "push", src, "--config", cfg, "--endpoint", site, "--transfer-id", "same"
        )
        assert result["repo_mode"] == "shared"
        assert result["repo_id"] == ("alice/data" if site == "cn" else "bob/data")
    dual_store.calls.clear()
    groups = cli("ls", "--all-sites", "--config", cfg)["sites"]
    assert set(groups) == set(SITES)
    for site, group in groups.items():
        (item,) = group["transfers"]
        assert group["site"] == item["site"] == site
        assert item["transfer_id"] == "same" and item["endpoint"] == SITES[site]
    assert sorted(dual_store.calls) == sorted(TOKENS.items())


def test_same_names_do_not_share_payload_or_cleanup(cli, dual_store, src, tmp_path):
    repo = "alice/shared"
    for site in SITES:
        (src / "a").write_text(site)
        cli("push", src, "--repo", repo, "--transfer-id", "same", "--endpoint", site)
    groups = cli("ls", "--repo", repo, "--all-sites")["sites"]
    for site in SITES:
        assert groups[site]["transfers"][0]["site"] == site
        cli("pull", repo + ":same", tmp_path / site, "--endpoint", site)
        assert (tmp_path / site / "a").read_text() == site
    cli("clean", repo + ":same", "--yes", rc=2)
    cli("clean", repo + ":same", "--endpoint", "ai", "--yes")
    assert not dual_store.repos["ai", repo]
    assert cli("status", repo + ":same", "--endpoint", "cn")["state"] == "complete"
    assert cli("ls", "--repo", repo, "--endpoint", "ai")["transfers"] == []


def test_all_sites_reports_partial_listing(dual_store, capsys):
    dual_store.api.whoami.side_effect = HTTP(401, TOKEN)
    assert main(["ls", "--all-sites", "--repo", "alice/shared", "--json"]) == 3
    out, err = capsys.readouterr()
    assert_no_tokens(out + err)
    groups = json.loads(out)["data"]["sites"]
    assert groups["cn"]["error"]["class"] == "AUTH"
    assert groups["ai"]["transfers"] == []
    assert dual_store.calls == list(TOKENS.items())
