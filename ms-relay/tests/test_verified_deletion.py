"""Offline deletion checks against a dataset service that can lose acknowledgments."""

from contextlib import closing
from types import SimpleNamespace

import pytest
from conftest import AI, FIRST, HTTP, REPO, SECOND, TOKENS, failure

from ms_relay.config import ResolvedSite
from ms_relay.errors import RelayError
from ms_relay.hub import Hub
from ms_relay.manifest import digest, location
from ms_relay.mirror import _ReplicaInventory, _rollback


@pytest.fixture
def interrupted_copy(dual_store, original):
    """Commit one volume, then fail the next upload before it reaches storage."""
    api = dual_store.apis["ai"]
    upload = api.upload_file.side_effect

    def reject_second(**kw):
        if kw["path_in_repo"].endswith(SECOND):
            raise HTTP(403, TOKENS["ai"])
        return upload(**kw)

    api.upload_file.side_effect = reject_second
    return ["replicate", "--from-receipt", original, "--to", "ai", "--retries", 0]


def test_mirror_cleanup_pins_file_identity_between_preflight_and_execution(
    dual_store, mirror, capsys
):
    peer = dual_store.apis["ai"]
    peer.list_repo_files.reset_mock()
    identities = []

    def listing(**kw):
        items = dual_store.files(**kw)
        for item in items:
            if item.path == FIRST:
                # A byte-identical object replaces the preflight version
                # while the second site is being inspected.
                item.blob_id = "new" if peer.list_repo_files.called else "original"
                identities.append(item.blob_id)
        return items

    dual_store.api.list_repo_files.side_effect = listing
    report = failure(
        capsys,
        "clean",
        "--from-receipt",
        mirror,
        "--yes",
        "--site",
        "all",
        rc=8,
    )
    assert set(identities) == {"original", "new"}
    assert report["data"]["sites"]["cn"]["error"]["class"] == "GUARDRAIL"
    assert report["data"]["deleted_count"] == 0
    for api in dual_store.apis.values():
        api.delete_repo.assert_not_called()
        api.delete_files.assert_not_called()


def test_orphan_without_manifest_or_hash_has_no_trusted_content_identity(cli, store):
    store.data[FIRST] = b"part"

    def listing(**kw):
        items = store.files(**kw)
        items[0].sha256, items[0].blob_id = None, "untrusted"
        return items

    store.api.list_repo_files.side_effect = listing
    cli("clean", REPO, "--force-no-manifest", "--endpoint", "cn", "--yes", rc=8)
    store.api.delete_files.assert_not_called()
    store.api.delete_repo.assert_not_called()


def test_missing_manifest_during_verification_blocks_delete(cli, store, pushed):
    def remove_on_read(**kw):
        path = store.download(**kw)
        if kw["file_path"] == "manifest.json":
            del store.data["manifest.json"]
        return path

    store.api.download_file.side_effect = remove_on_read
    cli("clean", REPO, "--yes", rc=8)
    assert set(store.data) == {FIRST, SECOND}
    store.api.delete_files.assert_not_called()
    store.api.delete_repo.assert_not_called()


def test_clean_keeps_delete_error_when_all_confirmation_retries_fail(
    store, pushed, capsys
):
    attempts = []

    def unavailable(**kw):
        attempts.append(kw["repo_id"])
        raise HTTP(503, TOKENS["cn"])

    def disconnect(**kw):
        store.delete(**kw)
        store.api.list_repo_files.side_effect = unavailable
        raise HTTP(403, TOKENS["cn"])

    store.api.delete_files.side_effect = disconnect
    report = failure(
        capsys, "clean", REPO, "--yes", "--files-only", "--retries", 2, rc=3
    )
    assert report["error"]["class"] == "AUTH" and attempts == [REPO] * 3
    result = report["data"]
    assert result["confirmation_error"]["class"] == "TRANSIENT"
    assert result["deletion_unconfirmed"] and result["deleted_count"] == 0
    assert result["unconfirmed_paths"] == [FIRST, SECOND]
    assert not result["deleted_paths"] and set(store.data) == {"manifest.json"}
    store.api.delete_files.assert_called_once()


def test_replication_keeps_upload_delete_and_confirmation_errors(
    dual_store, interrupted_copy, capsys
):
    api = dual_store.apis["ai"]

    def disconnect(**kw):
        api.list_repo_files.side_effect = HTTP(503, TOKENS["ai"])
        raise HTTP(404, TOKENS["ai"])

    api.delete_files.side_effect = disconnect
    report = failure(capsys, *interrupted_copy, "--repo", "bob/share", rc=3)
    assert report["error"]["class"] == "AUTH"
    result = report["data"]["rollback"]
    assert result["error"]["class"] == "NOT_FOUND"
    assert result["confirmation_error"]["class"] == "TRANSIENT"
    assert result["unconfirmed_paths"] == ["relays/demo/" + FIRST]
    assert result["deletion_unconfirmed"] and result["deleted_count"] == 0
    assert not result["paths"] and not result["files_deleted"]
    api.delete_files.assert_called_once()
    api.delete_repo.assert_not_called()


@pytest.mark.parametrize("rollback", [False, True])
def test_interrupt_after_repo_delete_leaves_uncertain_outcome(
    dual_store, interrupted_copy, capsys, rollback
):
    site, repo = AI if rollback else ("cn", REPO)
    api = dual_store.apis[site]

    def drop_then_interrupt(**kw):
        dual_store.drop(site=site, **kw)
        raise KeyboardInterrupt

    api.delete_repo.side_effect = drop_then_interrupt
    if rollback:
        report = failure(capsys, *interrupted_copy, rc=3)
        result = report["data"]["rollback"]
        assert result["error"]["class"] == "UNKNOWN"
    else:
        result = failure(capsys, "clean", REPO, "--endpoint", "cn", "--yes", rc=1)[
            "data"
        ]
    assert (site, repo) not in dual_store.repos
    assert result["deletion_unconfirmed"] and not result["repo_deleted"]
    assert "manifest.json" in result["unconfirmed_paths"]
    assert result["deleted_count"] == 0 and not result["deleted_paths"]
    api.delete_repo.assert_called_once()
    api.delete_files.assert_not_called()


@pytest.mark.parametrize("field", ["blob_id", "etag", "oid", "lfs"])
def test_clean_blocks_hashless_replacement_during_readback(cli, store, pushed, field):
    def listing(**kw):
        items = store.files(**kw)
        for item in items:
            if item.path == FIRST:
                oid = digest(store.data[FIRST])
                setattr(item, field, {"oid": oid} if field == "lfs" else oid)
                item.sha256 = None
        return items

    def replace_after_download(**kw):
        path = store.download(**kw)
        if kw["file_path"] == FIRST:
            store.data[FIRST] = b"other"
        return path

    store.api.list_repo_files.side_effect = listing
    store.api.download_file.side_effect = replace_after_download
    cli("clean", REPO, "--yes", rc=8)
    assert store.data[FIRST] == b"other"
    store.api.delete_repo.assert_not_called()
    store.api.delete_files.assert_not_called()


@pytest.mark.parametrize("hashless", [False, True])
def test_rollback_rejects_blob_change_since_confirmed_upload(
    dual_store, interrupted_copy, capsys, hashless
):
    api = dual_store.apis["ai"]
    listing = api.list_repo_files.side_effect

    def change_identity(**kw):
        items = listing(**kw)
        for item in items:
            if item.path == FIRST:
                # The replacement has the same bytes, but is a new object.
                failed = api.upload_file.call_args.kwargs["path_in_repo"] == SECOND
                item.blob_id = "replacement" if failed else "uploaded"
                if hashless:
                    item.sha256 = None
        return items

    api.list_repo_files.side_effect = change_identity
    result = failure(capsys, *interrupted_copy, rc=3)["data"]["rollback"]
    assert result["error"]["class"] == "GUARDRAIL"
    assert dual_store.repos[AI][FIRST] == b"alpha"
    api.delete_repo.assert_not_called()
    api.delete_files.assert_not_called()


def test_rollback_blocks_changed_hashless_boilerplate(
    dual_store, interrupted_copy, capsys
):
    remote = dual_store.repos[AI] = {"README.md": b"first"}
    api = dual_store.apis["ai"]
    listing = api.list_repo_files.side_effect

    def swap(**kw):
        if (
            api.upload_file.called
            and api.upload_file.call_args.kwargs["path_in_repo"] == SECOND
        ):
            remote["README.md"] = b"other"
        items = listing(**kw)
        for item in items:
            if item.path == "README.md":
                item.sha256 = None
        return items

    api.list_repo_files.side_effect = swap
    result = failure(capsys, *interrupted_copy, rc=3)["data"]["rollback"]
    assert result["error"]["class"] == "GUARDRAIL"
    assert remote["README.md"] == b"other" and FIRST in remote
    api.delete_repo.assert_not_called()
    api.delete_files.assert_not_called()


@pytest.fixture
def large_copy(dual_store, tmp_path):
    """Build a journal and the matching remote state after 102 committed parts."""
    m = dict(location("ai", "bob/share", "demo", True), visibility="private")
    control = m["remote_prefix"] + "manifest.json"
    names = [m["remote_prefix"] + f"data/parts/{i:06d}.part" for i in range(102)]
    remote = dual_store.repos["ai", m["repo_id"]] = dict.fromkeys(names, b"data")
    remote[control] = b"last checkpoint"
    remote["relays/other/manifest.json"] = b"keep"
    written = {
        name: {
            "index": i,
            "remote_path": name,
            "size_bytes": 4,
            "sha256": digest(b"data"),
            "state": "uploaded",
        }
        for i, name in enumerate(names)
    }
    result = {"repo_deleted": False, "files_deleted": False}
    options = SimpleNamespace(retries=0, workers=1, cmd="replicate")
    inventory = _ReplicaInventory(m["remote_prefix"])
    inventory.manifests.add(digest(remote[control]))
    inventory.written = written

    def run():
        site = ResolvedSite("ai", TOKENS["ai"], "direct")
        with closing(Hub(site, 1)) as dst:
            _rollback(options, dst, m, tmp_path, inventory, result)

    return run, result, remote, names, control


def test_rollback_confirms_each_payload_batch_before_deleting_manifest(
    dual_store, large_copy
):
    run, result, remote, names, control = large_copy
    api = dual_store.apis["ai"]
    delete = api.delete_files.side_effect
    listings = []

    def track_batches(**kw):
        listings.append(api.list_repo_files.call_count)
        return delete(**kw)

    api.delete_files.side_effect = track_batches
    run()
    batches = [call.kwargs["file_paths"] for call in api.delete_files.call_args_list]
    assert batches == [names[:100], names[100:], [control]]
    assert listings[0] < listings[1] < listings[2] < api.list_repo_files.call_count
    assert result["deleted_count"] == 103 and result["paths"] == names + [control]
    assert result["files_deleted"] and not result["partial_deletion"]
    assert remote == {"relays/other/manifest.json": b"keep"}


@pytest.mark.parametrize("lost_confirmation", [False, True])
def test_rollback_reports_partial_second_batch_and_prior_confirmations(
    dual_store, large_copy, lost_confirmation
):
    run, result, remote, names, control = large_copy
    api = dual_store.apis["ai"]
    delete = api.delete_files.side_effect

    def partial(**kw):
        if kw["file_paths"] == names[:100]:
            return delete(**kw)
        del remote[names[100]]
        if lost_confirmation:
            api.list_repo_files.side_effect = HTTP(503)
        raise HTTP(403)

    api.delete_files.side_effect = partial
    with pytest.raises(HTTP) as exc:
        run()
    assert exc.value.status_code == 403
    count = 100 if lost_confirmation else 101
    assert result["deleted_count"] == count and result["paths"] == names[:count]
    assert result["partial_deletion"] and not result["files_deleted"]
    assert result.get("deletion_unconfirmed", False) == lost_confirmation
    if lost_confirmation:
        assert result["unconfirmed_paths"] == names[100:]
        assert result["confirmation_error"]["class"] == "TRANSIENT"
    assert control in remote and names[-1] in remote
    assert api.delete_files.call_count == 2


def test_rollback_rechecks_hashless_part_without_identifier_before_next_batch(
    dual_store, large_copy
):
    run, result, remote, names, control = large_copy
    api = dual_store.apis["ai"]
    listing, delete = api.list_repo_files.side_effect, api.delete_files.side_effect

    def omit_hash(**kw):
        items = listing(**kw)
        for item in items:
            if item.path == names[-1]:
                item.sha256 = None
        return items

    def replace(**kw):
        response = delete(**kw)
        remote[names[-1]] = b"swap"
        return response

    api.list_repo_files.side_effect = omit_hash
    api.delete_files.side_effect = replace
    with pytest.raises(RelayError) as exc:
        run()
    assert exc.value.exit_code == 8
    assert result["deleted_count"] == 100 and result["partial_deletion"]
    assert dual_store.site_events["ai"].count(("download", names[-1])) == 2
    assert remote[names[-1]] == b"swap" and control in remote
    api.delete_files.assert_called_once()
