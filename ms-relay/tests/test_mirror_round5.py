"""Offline checks for write ownership, rollback and final inventory reconciliation."""

import pytest
from conftest import AI, FIRST, HTTP, assert_no_deletion, failure

from ms_relay.errors import RelayError, error_details
from ms_relay.hub import Hub


@pytest.mark.parametrize("name", ["manifest.json", FIRST])
def test_rollback_never_owns_a_write_rejected_before_dispatch(
    dual_store, original, capsys, monkeypatch, name
):
    api = dual_store.apis["ai"]
    remote = dual_store.repos[AI] = {}
    upload, lookup = Hub.upload, api.get_repo.side_effect

    def deny_once(**kwargs):
        api.get_repo.side_effect = lookup
        raise HTTP(403)

    def concurrent_write(hub, repo, path, source, visibility, **kwargs):
        if path == name:
            # Another operation publishes identical bytes while our verification fails.
            remote[path] = source if isinstance(source, bytes) else source.read_bytes()
            api.get_repo.side_effect = deny_once
        return upload(hub, repo, path, source, visibility, **kwargs)

    monkeypatch.setattr(Hub, "upload", concurrent_write)
    args = ["replicate", "--from-receipt", original, "--to", "ai"]
    report = failure(capsys, *args, rc=3)
    rollback = report["data"]["rollback"]
    assert name in remote and name not in rollback["deleted_paths"]
    assert all(c.kwargs["path_in_repo"] != name for c in api.upload_file.call_args_list)
    api.delete_repo.assert_not_called()
    if name == "manifest.json":
        assert_no_deletion(dual_store)
    else:
        assert rollback["deleted_paths"] == ["manifest.json"]


def test_rollback_owns_checkpoint_dispatched_before_timeout(
    dual_store, original, capsys
):
    api = dual_store.apis["ai"]
    upload = api.upload_file.side_effect

    def lost_ack(**kwargs):
        upload(**kwargs)
        raise TimeoutError

    api.upload_file.side_effect = lost_ack
    args = ["replicate", "--from-receipt", original, "--to", "ai", "--retries", 0]
    report = failure(capsys, *args, rc=6)
    assert report["data"]["rollback"]["deleted_paths"] == ["manifest.json"]
    assert AI not in dual_store.repos and report["error"]["retryable"]


@pytest.mark.parametrize("lost_ack", [False, True])
def test_final_site_reappearance_keeps_cleanup_partial(
    dual_store, mirror, capsys, lost_ack
):
    api = dual_store.apis["ai"]
    delete = api.delete_files.side_effect

    def reappear(**kwargs):
        delete(**kwargs)
        if kwargs["file_paths"] == ["manifest.json"]:
            dual_store.repos[AI][FIRST] = b"foreign"
            if lost_ack:
                raise TimeoutError

    api.delete_files.side_effect = reappear
    args = ["clean", "--from-receipt", mirror, "--site", "all", "--files-only", "--yes"]
    report = failure(capsys, *args, rc=6 if lost_ack else 8)
    data = report["data"]
    assert data["partial_deletion"] and data["partial_site_cleanup"]
    assert data["sites"]["cn"]["files_deleted"] and not data["skipped_sites"]
    last = data["sites"]["ai"]
    assert last["partial_deletion"] and not last["files_deleted"]
    assert last["deletion_unconfirmed"] and "manifest.json" not in last["deleted_paths"]
    assert last["confirmation_error"]["class"] == "GUARDRAIL"
    assert last["error"]["class"] == ("TRANSIENT" if lost_ack else "GUARDRAIL")
    assert dual_store.repos[AI] == {FIRST: b"foreign"}
    assert api.delete_files.call_count == 2


def _fail_part_upload(api, error):
    upload = api.upload_file.side_effect

    def reject(**kwargs):
        if kwargs["path_in_repo"] == FIRST:
            raise error
        upload(**kwargs)

    api.upload_file.side_effect = reject


@pytest.mark.parametrize("with_details", [False, True])
def test_failed_rollback_blocks_retry_and_keeps_teardown_details(
    dual_store, original, capsys, with_details
):
    api = dual_store.apis["ai"]
    _fail_part_upload(api, TimeoutError())
    details = error_details(RelayError(8, "Cannot remove directory"))
    diagnostics = {
        "cleanup_error": details,
        "cleanup_errors": [details, details],
        "close_errors": [dict(details, site="ai")],
        "unreaped": True,
    }
    api.delete_repo.side_effect = RelayError(
        6, "Rollback failed", data=diagnostics if with_details else None
    )
    args = ["replicate", "--from-receipt", original, "--to", "ai", "--retries", 0]
    report = failure(capsys, *args, rc=6)
    assert not report["error"]["retryable"]
    rollback = report["data"]["rollback"]
    assert rollback["unresolved_cleanup"] and rollback["error"]["class"] == "TRANSIENT"
    if with_details:
        assert all(rollback[key] == value for key, value in diagnostics.items())


@pytest.mark.parametrize("primary_code", [4, 6, 10])
def test_rollback_interrupt_survives_primary_cleanup_error(
    dual_store, original, capsys, primary_code
):
    api = dual_store.apis["ai"]
    details = error_details(RelayError(8, "Cannot unlink shard"))
    primary = RelayError(primary_code, "Upload failed", data={"cleanup_error": details})
    _fail_part_upload(api, primary)
    api.delete_repo.side_effect = KeyboardInterrupt
    args = ["replicate", "--from-receipt", original, "--to", "ai"]
    report = failure(capsys, *args, rc=1)
    assert not report["error"]["retryable"]
    data = report["data"]
    assert data["cleanup_error"] == details and data["rollback"]["unresolved_cleanup"]
    assert data["rollback"]["error"]["class"] == "UNKNOWN"
    assert data["cleanup_errors"][-1]["class"] == "UNKNOWN"
