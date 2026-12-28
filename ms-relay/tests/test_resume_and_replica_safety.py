"""Local sources and pre-existing remote paths must survive failed transfers."""

import json

import pytest
from conftest import HTTP, REPO, assert_no_deletion, reset_history

from ms_relay.manifest import digest, location


def _omit_archive_hash(store):
    def listing(**kwargs):
        items = store.files(**kwargs)
        for item in items:
            if item.path.startswith("data/"):
                item.sha256 = None
        return items

    store.api.list_repo_files.side_effect = listing


@pytest.mark.parametrize("listed_hash", [True, False])
@pytest.mark.parametrize("locator", [False, True])
def test_resume_cannot_consume_wrong_member_in_valid_archive(
    cli, store, src, tmp_path, listed_hash, locator
):
    args = ["push", src, "--mode", "pack", "--transfer-id", "demo"]
    cli(*args)
    manifest = store.manifest
    (part,) = manifest["parts"]
    name = part["remote_path"]
    # Both the archive and the source independently match their manifest hashes.
    # Only the binding between them is wrong.
    archive = store.data[name].replace(b"alpha", b"omega")
    assert archive != store.data[name]
    store.data[name] = archive
    part["sha256"] = digest(archive)
    store.alter(manifest)
    reset_history(store)
    if not listed_hash:
        _omit_archive_hash(store)
    if locator:
        path = tmp_path / "locator.json"
        loc = location("cn", REPO, "demo", False)
        path.write_text(json.dumps(dict(loc, state="in_progress")))
        args.extend(["--resume-from", path])
    error = cli(*args, "--consume", rc=7)
    assert error["message"] == "Tar content mismatch"
    assert store.events.count(("download", name)) == 1
    assert (src / "a").read_bytes() == b"alpha"
    assert (src / "manifest.json").read_bytes() == b"user payload"
    store.api.upload_file.assert_not_called()


@pytest.mark.parametrize("listed_hash", [True, False])
def test_verified_packed_resume_consumes_from_one_readback(
    cli, store, src, listed_hash
):
    args = [
        "push",
        src,
        "--mode",
        "pack",
        "--compress",
        "gzip",
        "--transfer-id",
        "demo",
    ]
    cli(*args)
    reset_history(store)
    if not listed_hash:
        _omit_archive_hash(store)
    result = cli(*args, "--resume", "--consume")
    assert store.events.count(("download", "data/parts/000000.tar.gz")) == 1
    assert result["consumed_files"] == ["a", "manifest.json"]
    assert not list(src.iterdir())


@pytest.mark.parametrize(
    "occupied",
    ["relays", "relays/demo", "relays/demo/data", "relays/demo/manifest.json/sub"],
)
@pytest.mark.parametrize("preview", [False, True])
def test_replica_preflight_rejects_file_directory_conflicts(
    cli, dual_store, original, occupied, preview
):
    repo = "bob/shared"
    api = dual_store.apis["ai"]
    api.create_repo.side_effect = HTTP(409)
    remote = dual_store.repos["ai", repo] = {occupied: b"existing"}
    args = ["replicate", "--from-receipt", original, "--to", "ai", "--repo", repo]
    cli(*args, *(["--dry-run"] if preview else []), rc=8)
    api.upload_file.assert_not_called()
    assert_no_deletion(dual_store)
    assert remote == {occupied: b"existing"}


def test_replica_accepts_nearby_paths(cli, dual_store, original):
    repo = "bob/shared"
    dual_store.apis["ai"].create_repo.side_effect = HTTP(409)
    nearby = ["relays/dem", "relays/demo/manifest.json.old", "relays/demo/database"]
    remote = dual_store.repos["ai", repo] = dict.fromkeys(nearby, b"keep")
    cli("replicate", "--from-receipt", original, "--to", "ai", "--repo", repo)
    assert all(remote[name] == b"keep" for name in nearby)
    assert "relays/demo/manifest.json" in remote
