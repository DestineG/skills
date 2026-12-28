"""Offline mirror regressions for preflight, interruption, and verified outcomes."""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from conftest import AI, FIRST, assert_no_deletion, failure, push_receipt

from ms_relay import mirror as mirror_module
from ms_relay import transfer
from ms_relay.manifest import digest


@pytest.mark.parametrize("scope", ["ai", "all"])
@pytest.mark.parametrize("files_only", [False, True])
def test_lost_final_ack_keeps_transport_error_without_partial_flags(
    dual_store, mirror, capsys, scope, files_only
):
    api = dual_store.apis["ai"]
    deletion = api.delete_files if files_only else api.delete_repo
    delete = deletion.side_effect

    def lost_ack(**kwargs):
        result = delete(**kwargs)
        if not files_only or kwargs["file_paths"] == ["manifest.json"]:
            raise TimeoutError
        return result

    deletion.side_effect = lost_ack
    args = ["clean", "--from-receipt", mirror, "--yes", "--site", scope]
    if files_only:
        args.append("--files-only")
    report = failure(capsys, *args, rc=6)
    assert report["error"]["class"] == "TRANSIENT"
    data = report["data"]
    assert data["sites"]["ai"]["error"]["class"] == "TRANSIENT"
    assert data["deleted_count"] == (6 if scope == "all" else 3)
    assert not data["skipped_sites"] and not data["deletion_unconfirmed"]
    assert not data["partial_deletion"] and not data["partial_site_cleanup"]
    for site in data["sites"].values():
        assert site["files_deleted"] and not site["partial_deletion"]
        assert not site.get("deletion_unconfirmed")
    assert not dual_store.repos.get(AI)


def test_lost_payload_ack_still_counts_partial_deletion(dual_store, mirror, capsys):
    api = dual_store.apis["ai"]
    delete = api.delete_files.side_effect

    def lost_ack(**kwargs):
        delete(**kwargs)
        raise TimeoutError

    api.delete_files.side_effect = lost_ack
    args = ["clean", "--from-receipt", mirror, "--yes", "--site", "all"]
    data = failure(capsys, *args, "--files-only", rc=6)["data"]
    assert data["deleted_count"] == 5 and data["sites"]["ai"]["partial_deletion"]
    assert not data["skipped_sites"] and not data["deletion_unconfirmed"]
    assert data["partial_deletion"] and data["partial_site_cleanup"]
    assert set(dual_store.repos[AI]) == {"manifest.json"}


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("backend", [None, SimpleNamespace(ZstdCompressor=object)])
def test_packed_zstd_requires_decoder_before_target_writes(
    cli, dual_store, src, tmp_path, monkeypatch, dry_run, backend
):
    source = push_receipt(
        cli, dual_store, src, tmp_path, "cn", "--mode", "pack", "--compress", "zstd"
    )
    monkeypatch.setattr(mirror_module, "zstd_backend", lambda: backend)
    opts = ["--dry-run"] if dry_run else []
    out = tmp_path / "mirror.json"
    args = ["replicate", "--from-receipt", source, "--to", "ai", "--receipt-out", out]
    error = cli(*args, *opts, rc=2)
    assert "zstd" in error["message"]
    assert not out.exists()
    assert dual_store.events == [("download", "manifest.json")]
    dual_store.apis["ai"].create_repo.assert_not_called()
    dual_store.apis["ai"].upload_file.assert_not_called()
    assert_no_deletion(dual_store)


def test_pack_with_only_raw_slices_needs_no_zstd_decoder(
    cli, dual_store, tmp_path, monkeypatch
):
    path = tmp_path / "split"
    path.write_bytes(b"x" * (2**20 + 1))
    options = ["--part-size", "1MiB", "--mode", "pack", "--compress", "zstd"]
    source = push_receipt(cli, dual_store, path, tmp_path, "cn", *options)
    monkeypatch.setattr(mirror_module, "zstd_backend", lambda: None)
    receipt = cli("replicate", "--from-receipt", source, "--to", "ai")
    assert receipt["endpoints"]["ai"]["total_parts"] == 2
    assert dual_store.repos[AI][FIRST] == dual_store.data[FIRST]


@pytest.mark.parametrize("cmd", ["status", "clean"])
def test_interrupted_first_site_preflight_does_not_open_peer(
    dual_store, mirror, capsys, cmd
):
    def interrupted(**kwargs):
        raise TimeoutError from KeyboardInterrupt()

    dual_store.api.download_file.side_effect = interrupted
    opts = ["--yes", "--site", "all"] if cmd == "clean" else []
    result = failure(capsys, cmd, "--from-receipt", mirror, *opts, rc=1)
    assert result["error"]["class"] == "UNKNOWN"
    assert result["data"]["sites"]["cn"]["error"]["class"] == "UNKNOWN"
    dual_store.api.download_file.assert_called_once()
    dual_store.apis["ai"].whoami.assert_not_called()
    assert_no_deletion(dual_store)


@pytest.mark.parametrize("publish", [False, True])
def test_completed_replica_survives_unlock_failure(
    dual_store, original, capsys, tmp_path, monkeypatch, publish
):
    lock = transfer.push_lock

    @contextmanager
    def fail_unlock(folder, *, operation):
        with lock(folder, operation=operation):
            yield
        raise TimeoutError

    monkeypatch.setattr(transfer, "push_lock", fail_unlock)
    out = tmp_path / "done.json"
    args = ["replicate", "--from-receipt", original, "--to", "ai"]
    opts = ["--receipt-out", out] if publish else []
    result = failure(capsys, *args, *opts, rc=6)
    assert not result["error"]["retryable"]
    data = result["data"]
    assert data["cleanup_error"]["class"] == "TRANSIENT"
    assert data["target"]["repo_id"] == AI[1]
    receipt = data["receipt"]
    assert receipt["endpoints"]["cn"] == json.loads(original.read_bytes())
    assert receipt["endpoints"]["ai"]["manifest_sha256"] == digest(
        dual_store.repos[AI]["manifest.json"]
    )
    if publish:
        assert json.loads(out.read_bytes()) == receipt
    assert_no_deletion(dual_store)


@pytest.mark.parametrize("primary,code", [(TimeoutError, 1), (EOFError, 7)])
def test_rollback_interrupt_takes_precedence_except_over_integrity(
    dual_store, original, capsys, primary, code
):
    api = dual_store.apis["ai"]
    upload = api.upload_file.side_effect

    def failed_upload(**kwargs):
        if kwargs["path_in_repo"] == FIRST:
            raise primary
        upload(**kwargs)

    def interrupted(**kwargs):
        raise TimeoutError from KeyboardInterrupt()

    api.upload_file.side_effect = failed_upload
    api.delete_repo.side_effect = interrupted
    args = ["replicate", "--from-receipt", original, "--to", "ai", "--retries", 0]
    report = failure(capsys, *args, rc=code)
    assert not report["error"]["retryable"]
    rollback = report["data"]["rollback"]
    assert rollback["error"]["class"] == "UNKNOWN"
    assert rollback["deletion_unconfirmed"] and not rollback["repo_deleted"]
    api.delete_repo.assert_called_once()
    api.delete_files.assert_not_called()


def test_target_manifest_reads_are_pinned_to_each_checkpoint(cli, dual_store, original):
    api = dual_store.apis["ai"]
    download = api.download_file.side_effect
    reads = []

    def inspect(**kwargs):
        if kwargs["file_path"] == "manifest.json":
            actual = digest(dual_store.repos[AI]["manifest.json"])
            reads.append((kwargs.get("expected_sha256"), actual))
        return download(**kwargs)

    api.download_file.side_effect = inspect
    receipt = cli("replicate", "--from-receipt", original, "--to", "ai")
    assert len(reads) > receipt["endpoints"]["ai"]["total_parts"] + 1
    assert all(expected == actual for expected, actual in reads)
    assert reads[-1][0] == receipt["endpoints"]["ai"]["manifest_sha256"]
