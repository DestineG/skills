"""Offline SDK, watchdog and staging lifecycle regressions."""

import multiprocessing
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from conftest import REPO, TOKEN, TOKENS
from modelscope_hub import _download
from modelscope_hub.api import HubApi

from ms_relay import mirror, transfer
from ms_relay.config import SITES, ResolvedSite
from ms_relay.hub import Hub, managed_hub
from ms_relay.manifest import digest


@pytest.fixture
def mirrored(cli, dual_store, src, tmp_path):
    original = tmp_path / "original.json"
    both = tmp_path / "both.json"
    cli(
        "push",
        src,
        "--endpoint",
        "cn",
        "--transfer-id",
        "demo",
        "--receipt-out",
        original,
    )
    cli("replicate", "--from-receipt", original, "--to", "ai", "--receipt-out", both)
    return both


def _real_candidates(*args):
    clients = []
    for site, token in TOKENS.items():
        client = Hub(ResolvedSite(site, token, "direct"), 10)
        # Keep the real SDK in the process with the offline HTTP adapter.
        client.worker = None
        clients.append(client)
    return clients, {"sites": {site: {} for site in TOKENS}}


@pytest.mark.parametrize("mismatch", ["hash", "size", "manifest"])
def test_sdk_mismatch_then_timeout_cannot_switch_site(
    cli, dual_store, mirrored, monkeypatch, tmp_path, mismatch
):
    data = dual_store.repos["cn", REPO]
    part = "data/parts/000000.part"
    broken = "manifest.json" if mismatch == "manifest" else part
    seen = []

    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        name = parse_qs(url.query)["FilePath"][0]
        seen.append((url.hostname, name))
        if seen.count(seen[-1]) > 1:
            raise requests.Timeout("integrity retry reached transport")
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 200
        body = data[name]
        if name == broken:
            body = b"x" * (len(body) + (mismatch == "size"))
            if mismatch == "manifest":
                response.headers["X-Linked-ETag"] = digest(data[name])
        response._content = body
        response._content_consumed = True
        response.headers["Content-Length"] = str(len(body))
        return response

    monkeypatch.setattr("modelscope_hub.api.HubApi", HubApi)
    monkeypatch.setattr(mirror, "probe_ranked", _real_candidates)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(_download.DownloadManager, "_detect_region", lambda self: "")
    monkeypatch.setattr(
        _download.DownloadManager, "_get_inter_cloud_regions", lambda self: []
    )
    monkeypatch.setattr(_download, "DOWNLOAD_INTEGRITY_RETRY_BACKOFF", 0)
    monkeypatch.setattr(_download, "DOWNLOAD_RETRY_TIMES", 0)
    # SDK lock names can exceed MAX_PATH inside deeply nested pytest paths.
    monkeypatch.setattr(_download, "_file_lock_enabled", lambda: False)
    dest = tmp_path / "out"
    error = cli(
        "pull", dest, "--from-receipt", mirrored, "--workers", 1, "--retries", 0, rc=7
    )
    assert error["class"] == "INTEGRITY"
    names = ["manifest.json"] if mismatch == "manifest" else ["manifest.json", part]
    assert seen == [(urlsplit(SITES["cn"]).hostname, name) for name in names]
    assert not (dest / "a").exists()


def _blocking_child(ready, repo, name, folder, part, range_workers):
    if name == "1":
        (folder / "verified").write_bytes(b"ok")
        return
    with (folder / "partial").open("wb") as stream:
        stream.write(b"x")
        ready.set()
        threading.Event().wait(15)


@pytest.mark.parametrize("v2", [False, True])
def test_pull_interrupt_reaps_worker_cancels_queue_and_cleans_owned(
    store, tmp_path, monkeypatch, v2
):
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    spawn = context.Process
    children, waits = [], []
    stage = tmp_path / "stage"
    stage.mkdir()
    paths = {i: stage / str(i) for i in range(4)}
    paths[0].write_bytes(b"ok")
    (stage / "foreign").write_bytes(b"keep")
    parts = [
        {"index": i, "remote_path": str(i), "size_bytes": 2, "sha256": digest(b"ok")}
        for i in paths
    ]
    args = SimpleNamespace(
        cmd="pull", workers=1, retries=1, stall_timeout=60, keep_staging=False
    )
    attempt = transfer.PullAttempt({}) if v2 else None
    before = set(threading.enumerate())

    def process(**kwargs):
        child = spawn(**kwargs)
        children.append(child)
        return child

    def interrupt(pending, *, timeout, return_when):
        assert timeout == 0.1 and return_when == transfer.FIRST_EXCEPTION
        waits.append(list(pending))
        if len(waits) == 1:
            return set(), pending
        assert ready.wait(8)
        raise KeyboardInterrupt

    monkeypatch.setattr(context, "Process", process)
    monkeypatch.setattr(transfer, "_download_child", _blocking_child)
    monkeypatch.setattr(transfer, "wait", interrupt)
    with managed_hub(Hub(ResolvedSite("cn", TOKEN, "direct"), 60)) as hub:
        hub.worker = ready
        with pytest.raises(KeyboardInterrupt):
            transfer._pull_parts(
                args, hub, {"parts": parts, "repo_id": REPO}, stage, paths, attempt
            )
    assert len(waits) == 2 and waits[0][-1].cancelled()
    assert len(children) == 2
    for child in children:
        with pytest.raises(ValueError, match="closed"):
            child.is_alive()
    assert not set(threading.enumerate()) - before
    assert {p.name: p.read_bytes() for p in stage.iterdir()} == {
        "0": b"ok",
        "foreign": b"keep",
    }


@pytest.mark.parametrize("rc", [0, 1, 6, 7])
def test_download_child_closes_all_sessions(store, tmp_path, rc):
    sessions = []
    for client in (store.api.openapi, store.api.legacy):
        for name in ("_session", "_read_session"):
            session = Mock()
            setattr(client, name, session)
            sessions.append(session)
    store.data["part"] = b"bad" if rc == 7 else b"abc"
    if rc in (1, 6):
        store.api.download_file.side_effect = (
            KeyboardInterrupt if rc == 1 else TimeoutError
        )
    if rc == 7:
        sessions[0].close.side_effect = TimeoutError
    part = {"size_bytes": 3, "sha256": digest(b"abc")}
    args = (("direct", "cn", TOKEN, 60), REPO, "part", tmp_path, part, None)
    if rc:
        with pytest.raises(SystemExit) as exit_info:
            transfer._download_child(*args)
        assert exit_info.value.code == rc
        assert not (tmp_path / "verified").exists()
    else:
        transfer._download_child(*args)
        assert (tmp_path / "verified").read_bytes() == b"abc"
    for session in sessions:
        session.close.assert_called_once_with()


@pytest.mark.parametrize("failure,rc", [("restore", 6), ("verify", 7), ("chmod", 8)])
@pytest.mark.parametrize("keep", [False, True])
def test_restore_failure_only_cleans_owned_staging(
    cli, pushed, tmp_path, monkeypatch, failure, rc, keep
):
    dest = tmp_path / "out"
    cli("pull", REPO, dest, "--keep-staging")
    stage = next(dest.rglob("000000")).parent
    cached, fresh = stage / "000000", stage / "000001"
    fresh.unlink()
    (stage / "foreign").write_bytes(b"keep")
    (dest / "a").unlink()
    (dest / "manifest.json").unlink()
    restore, chmod = transfer.restore, Path.chmod

    def denied(path, *args, **kwargs):
        if path == dest / "a":
            raise PermissionError("metadata write denied")
        return chmod(path, *args, **kwargs)

    def disrupt(root, parts, records, *args):
        assert fresh.read_bytes() == b"user payload"
        if failure == "restore":
            raise TimeoutError
        restore(root, parts, records, *args)
        if failure == "verify":
            (root / "a").write_bytes(b"wrong")
        else:
            records["a"]["mode"] = 0o100
            monkeypatch.setattr(
                transfer, "os", SimpleNamespace(name="posix", path=os.path)
            )
            monkeypatch.setattr(Path, "chmod", denied)

    monkeypatch.setattr(transfer, "restore", disrupt)
    cli("pull", REPO, dest, *(["--keep-staging"] if keep else []), rc=rc)
    assert fresh.exists() == keep
    assert cached.read_bytes() == b"alpha"
    assert (stage / "foreign").read_bytes() == b"keep"


def test_changed_staging_entry_does_not_block_sibling_cleanup(tmp_path):
    changed, other = tmp_path / "changed", tmp_path / "other"
    for path in (changed, other):
        path.write_bytes(b"owned")
    owned = {path: transfer.identity(path.stat()) for path in (changed, other)}
    changed.write_bytes(b"foreign")
    with pytest.raises(transfer.RelayError, match="staging file changed"):
        transfer._clear_owned(tmp_path, owned)
    assert changed.read_bytes() == b"foreign" and not other.exists()
