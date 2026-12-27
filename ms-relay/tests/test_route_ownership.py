"""Offline checks for command-level ownership and local receipt routing."""

import json
import multiprocessing
import sys
import threading
import time
from collections import Counter
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from conftest import HTTP, REPO, TOKEN, TOKEN_AI, TOKENS, assert_no_tokens
from test_routing import assert_sessions_closed

from ms_relay import hub, manifest, standalone_entry
from ms_relay.config import SITES, Config, SiteProfile
from ms_relay.errors import RelayError
from ms_relay.routing import probe_ranked, probe_sites
from ms_relay.standalone_entry import main


@pytest.fixture
def different_ids(cli, dual_store, src, tmp_path):
    first, both = tmp_path / "first.json", tmp_path / "both.json"
    cli("push", src, "--endpoint=cn", "--transfer-id=demo", "--receipt-out", first)
    cli(
        "replicate",
        "--from-receipt",
        first,
        "--to=ai",
        "--transfer-id=copy",
        "--receipt-out",
        both,
    )
    dual_store.calls.clear()
    return both


@pytest.mark.parametrize("tid", ["copy", "demo"])
def test_pull_id_must_match_every_candidate_and_cleanup_site(
    different_ids, dual_store, cli, tmp_path, tid
):
    dest = tmp_path / "restored"
    error = cli(
        "pull",
        dest,
        "--from-receipt",
        different_ids,
        "--clean",
        "--yes",
        "--site=ai",
        "--transfer-id",
        tid,
        rc=8,
    )
    assert error["message"] == "Conflicting ID"
    assert not dual_store.calls and not dest.exists()
    for api in dual_store.apis.values():
        api.delete_files.assert_not_called()
        api.delete_repo.assert_not_called()


def test_cleanup_id_checked_even_if_site_ineligible_for_download(
    different_ids, dual_store, cli, tmp_path, monkeypatch
):
    monkeypatch.delenv("MODELSCOPE_API_TOKEN_AI")
    args = [
        "pull",
        tmp_path / "out",
        "--from-receipt",
        different_ids,
        "--transfer-id=demo",
    ]
    cli(*args, "--clean", "--yes", "--site=ai", rc=8)
    assert not dual_store.calls
    assert cli(*args)["site"] == "cn"
    assert dual_store.calls == [("cn", TOKEN)]


def test_pull_clean_uses_one_validation_per_receipt_entry(
    different_ids, dual_store, cli, tmp_path, monkeypatch
):
    calls = Counter()
    validate = manifest.validate_receipt

    def check(entry, **kwargs):
        calls[entry["site"]] += 1
        return validate(entry, **kwargs)

    monkeypatch.setattr(manifest, "validate_receipt", check)
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0))
    result = cli(
        "pull",
        tmp_path / "out",
        "--from-receipt",
        different_ids,
        "--clean",
        "--yes",
        "--site=ai",
    )
    assert result["site"] == "cn" and set(result["clean"]["sites"]) == {"ai"}
    assert set(dual_store.repos) == {("cn", REPO)}
    assert calls == {"cn": 1, "ai": 1}


@pytest.mark.parametrize("first", [("--to", "cn"), ("--to=cn",), ("--to=ai",)])
def test_duplicate_replication_target_rejected_before_receipt_read(
    cli, dual_store, first
):
    error = cli("replicate", "--from-receipt=absent", *first, "--to", "ai", rc=2)
    assert "--to" in error["message"]
    assert not dual_store.calls


@pytest.mark.parametrize("stage", ["arguments", "resolve_receipt"])
def test_early_cli_errors_scrub_environment(stage, dual_store, capsys, monkeypatch):
    legacy = "legacy-opaque+value"
    monkeypatch.setenv("MODELSCOPE_API_TOKEN", legacy)

    def fail(*args):
        raise RelayError(8, f"{legacy} {TOKEN} {quote(TOKEN_AI, safe='')}")

    monkeypatch.setattr(standalone_entry, stage, fail)
    assert main(["status", "--from-receipt=broken", "--json", "-v"]) == 8
    out, err = capsys.readouterr()
    assert_no_tokens(out + err)
    assert legacy not in out + err
    assert json.loads(out)["error"]["message"] == "[REDACTED] [REDACTED] [REDACTED]"
    assert not dual_store.calls


def test_v1_commands_each_close_their_hub(cli, store, pushed, tmp_path):
    assert_sessions_closed(store.api, 1)
    cli("status", REPO)
    assert_sessions_closed(store.api, 2)
    cli("pull", REPO, tmp_path / "dest")
    assert_sessions_closed(store.api, 3)
    cli("clean", REPO)
    assert_sessions_closed(store.api, 4)
    cli("ls", "--repo", REPO)
    assert_sessions_closed(store.api, 5)
    cli("doctor")
    assert_sessions_closed(store.api, 6)


def test_failed_operation_keeps_primary_error_when_close_fails(store, capsys):
    store.api.download_file.side_effect = HTTP(404)
    store.api.openapi._session.close.side_effect = HTTP(503)
    assert main(["status", REPO, "--json"]) == 5
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["class"] == "NOT_FOUND"
    assert result["data"]["close_errors"][0]["class"] == "TRANSIENT"
    assert_sessions_closed(store.api)


def test_partial_listing_closes_both_hubs(dual_store, capsys):
    dual_store.api.list_repo_files.side_effect = HTTP(403)
    dual_store.api.openapi._session.close.side_effect = HTTP(503)
    assert main(["ls", "--repo", REPO, "--all-sites", "--json"]) == 3
    sites = json.loads(capsys.readouterr().out)["data"]["sites"]
    assert sites["cn"]["error"]["class"] == "AUTH"
    assert sites["cn"]["close_errors"][0]["class"] == "TRANSIENT"
    assert sites["ai"]["transfers"] == []
    for api in dual_store.apis.values():
        assert_sessions_closed(api)


@pytest.fixture
def automatic_config():
    profiles = {site: SiteProfile(token, "test") for site, token in TOKENS.items()}
    return Config("auto", "direct", profiles)


def test_loser_close_failure_releases_winner_and_preserves_first_error(
    dual_store, monkeypatch, automatic_config
):
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0))
    dual_store.apis["ai"].openapi._session.close.side_effect = HTTP(503)
    dual_store.api.openapi._session.close.side_effect = HTTP(403)
    with pytest.raises(RelayError) as caught:
        probe_sites(automatic_config, SITES, 2)
    assert caught.value.exit_code == 6
    assert caught.value.data["close_errors"][0]["site"] == "cn"
    for api in dual_store.apis.values():
        assert_sessions_closed(api)


def test_shared_deadline_unblocks_and_joins_both_clients(dual_store, automatic_config):
    workers = []
    for api in dual_store.apis.values():
        closed = threading.Event()
        api.openapi._session.close.side_effect = closed.set

        def stuck(closed=closed):
            workers.append(threading.current_thread())
            assert closed.wait(5)
            raise TimeoutError()

        api.whoami.side_effect = stuck
    start = time.monotonic()
    with pytest.raises(RelayError) as caught:
        probe_ranked(automatic_config, SITES, 0.4)
    assert time.monotonic() - start < 0.75
    assert caught.value.exit_code == 6
    assert len(workers) == 2 and not any(w.is_alive() for w in workers)
    for api in dual_store.apis.values():
        assert_sessions_closed(api)


OFFLINE_GUARD = """
import socket

def offline(*args, **kwargs):
    raise AssertionError("Network forbidden")
socket.socket.connect = socket.getaddrinfo = offline
"""

OFFLINE_PROBES = """
import multiprocessing, os, threading
from pathlib import Path
from types import SimpleNamespace

class HubApi:
    def __init__(self, *, token, endpoint):
        self.site = endpoint.rsplit(".", 1)[-1]
        self.openapi = self.legacy = SimpleNamespace()

    def whoami(self):
        assert multiprocessing.parent_process() is not None
        assert not any(k.startswith('MODELSCOPE_API_TOKEN') for k in os.environ)
        if self.site == "ai":
            Path(__file__).with_name("blocked").touch()
            threading.Event().wait(30)
        return SimpleNamespace(username="alice")

    def close(self):
        kind = "child" if multiprocessing.parent_process() else "parent"
        Path(__file__).with_name(kind + "-" + self.site).touch()
"""


def test_spawned_probes_reap_an_uninterruptible_sdk_call(
    tmp_path, monkeypatch, automatic_config
):
    sdk = tmp_path / "modelscope_hub"
    sdk.mkdir()
    (sdk / "__init__.py").touch()
    (sdk / "api.py").write_text(OFFLINE_PROBES)
    (tmp_path / "sitecustomize.py").write_text(OFFLINE_GUARD)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "modelscope_hub.api")
    monkeypatch.delitem(sys.modules, "modelscope_hub")
    children = set(multiprocessing.active_children())
    threads = set(threading.enumerate())
    start = time.monotonic()
    ranked, diagnostics = probe_ranked(automatic_config, SITES, 2)
    try:
        assert time.monotonic() - start < 3.0
        assert (sdk / "blocked").exists() and (sdk / "child-cn").exists()
        assert (sdk / "parent-ai").exists() and not (sdk / "parent-cn").exists()
        assert [h.site for h in ranked] == ["cn"]
        assert diagnostics["sites"]["ai"]["error"]["class"] == "TRANSIENT"
        assert set(multiprocessing.active_children()) <= children
        assert set(threading.enumerate()) <= threads
    finally:
        for h in ranked:
            h.close()
    assert (sdk / "parent-cn").exists()
