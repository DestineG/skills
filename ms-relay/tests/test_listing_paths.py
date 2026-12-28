"""Reject ambiguous provider paths before filtering a shared repository prefix."""

from contextlib import closing
from types import SimpleNamespace

import pytest
from conftest import (
    FIRST,
    HTTP,
    REPO,
    TOKEN,
    assert_no_deletion,
    failed_data,
    make_mirror,
    push_receipt,
)

from ms_relay.config import ResolvedSite
from ms_relay.errors import RelayError
from ms_relay.hub import Hub
from ms_relay.transfer import tree_snapshot


@pytest.fixture(
    params=[
        "/relays/demo",
        "./relays/demo",
        "relays/../demo",
        "relays//demo",
        "relays/./demo",
        r"relays\demo",
        "relays/demo/",
    ]
)
def bad_prefix(request):
    return request.param


@pytest.mark.parametrize("kind", ["tree", "blob"])
def test_listing_and_inventory_reject_noncanonical_keys(store, bad_prefix, kind):
    entry = {"Path": bad_prefix, "Type": kind, "Size": 5}
    store.api.list_repo_files.side_effect = [[entry]]
    with (
        closing(Hub(ResolvedSite("cn", TOKEN, "direct"), 10)) as hub,
        pytest.raises(RelayError, match="Invalid repository listing path"),
    ):
        hub.files(REPO)
    with pytest.raises(RelayError, match="Invalid repository listing path"):
        tree_snapshot({bad_prefix: SimpleNamespace(size=5)}, "relays/demo/")


def test_invalid_confirmation_leaves_shared_files_and_peer_intact(
    cli, dual_store, src, tmp_path, capsys, bad_prefix
):
    original = push_receipt(
        cli, dual_store, src, tmp_path, "cn", "--repo", "alice/share"
    )
    both = make_mirror(cli, dual_store, original, tmp_path)
    before = {key: data.copy() for key, data in dual_store.repos.items()}
    api, peer = dual_store.api, dual_store.apis["ai"]
    listing = api.list_repo_files.side_effect

    def disguised_survivors(**kwargs):
        items = listing(**kwargs)
        for item in items:
            item.path = item.path.replace("relays/demo", bad_prefix)
        return items

    def ineffective_delete(**kwargs):
        api.list_repo_files.side_effect = disguised_survivors

    api.delete_files.side_effect = ineffective_delete
    report = failed_data(
        capsys,
        "clean",
        "--from-receipt",
        both,
        "--site",
        "all",
        "--yes",
        "--retries",
        0,
        rc=6,
    )
    cn = report["sites"]["cn"]
    assert cn["confirmation_error"] and cn["deletion_unconfirmed"]
    assert not cn["files_deleted"] and report["deleted_count"] == 0
    assert report["skipped_sites"] == ["ai"] and dual_store.repos == before
    api.delete_files.assert_called_once()
    api.delete_repo.assert_not_called()
    peer.delete_files.assert_not_called()
    peer.delete_repo.assert_not_called()


@pytest.mark.parametrize("dry_run", [False, True])
def test_replicate_refuses_noncanonical_occupied_prefix(
    cli, dual_store, original, bad_prefix, dry_run
):
    repo = "bob/share"
    api = dual_store.apis["ai"]
    api.create_repo.side_effect = HTTP(409)
    remote = dual_store.repos["ai", repo] = {bad_prefix + "/" + FIRST: b"other"}
    args = ["replicate", "--from-receipt", original, "--to", "ai", "--repo", repo]
    cli(*args, "--retries", 0, *(["--dry-run"] if dry_run else []), rc=6)
    assert remote == {bad_prefix + "/" + FIRST: b"other"}
    api.upload_file.assert_not_called()
    assert_no_deletion(dual_store)
