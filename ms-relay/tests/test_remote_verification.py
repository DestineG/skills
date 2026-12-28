import json

import pytest
from conftest import HTTP, REPO

from ms_relay.standalone_entry import main


def omit_part_hashes(store):
    def listing(**kw):
        items = store.files(**kw)
        for item in items:
            if item.path.startswith("data/"):
                item.sha256 = None
        return items

    store.api.list_repo_files.side_effect = listing


@pytest.mark.parametrize("resume", [False, True])
def test_consume_rejects_same_size_corruption_without_hash(cli, src, store, resume):
    args = ["push", src, "--transfer-id", "demo"]
    part = "data/parts/000000.part"
    if resume:
        cli(*args)
        store.data[part] = b"other"
    else:

        def upload(**kw):
            store.upload(**kw)
            if kw["path_in_repo"] == part:
                store.data[part] = b"other"

        store.api.upload_file.side_effect = upload
    omit_part_hashes(store)
    cli(*args, "--consume", "--retries", 0, rc=7)
    assert (src / "a").read_bytes() == b"alpha"
    assert (src / "manifest.json").read_bytes() == b"user payload"
    assert ("download", part) in store.events


def test_consume_reads_missing_hash_once_per_packed_part(cli, src, store):
    omit_part_hashes(store)
    cli("push", src, "--transfer-id", "demo", "--mode", "pack", "--consume")
    assert store.events.count(("download", "data/parts/000000.tar")) == 1
    assert not list(src.iterdir())


def test_consume_unavailable_readback_keeps_sources(cli, src, store):
    omit_part_hashes(store)

    def download(**kw):
        if kw["file_path"].endswith(".part"):
            raise HTTP(503)
        return store.download(**kw)

    store.api.download_file.side_effect = download
    cli("push", src, "--transfer-id", "demo", "--consume", "--retries", 1, rc=6)
    assert len(list(src.iterdir())) == 2
    assert (
        sum(
            call.kwargs["file_path"].endswith(".part")
            for call in store.api.download_file.call_args_list
        )
        == 2
    )


def test_consume_verification_retries_without_reupload(cli, src, store):
    part = "data/parts/000000.part"
    failed = set()

    def transient_once(name):
        if name not in failed:
            failed.add(name)
            raise HTTP(503)

    def listing(**kw):
        if part in store.data:
            transient_once("listing")
        return store.files(**kw)

    def download(**kw):
        if kw["file_path"] == "manifest.json":
            transient_once(store.manifest["state"])
        return store.download(**kw)

    store.api.download_file.side_effect = download
    store.api.list_repo_files.side_effect = listing
    cli("push", src / "a", "--transfer-id", "demo", "--consume", "--retries", 1)
    assert failed == {"listing", "in_progress", "complete"}
    assert store.events.count(("upload", part)) == 1
    assert store.events.count(("upload", "manifest.json")) == 2
    assert not (src / "a").exists()


@pytest.mark.parametrize("flags", [[], ["--files-only"]])
@pytest.mark.parametrize("case", ["replaced", "readback", "foreign", "pending"])
def test_unsafe_cleanup_preflight_matches_preview(cli, store, pushed, flags, case):
    part = "data/parts/000001.part"
    if case == "foreign":
        store.data["data/parts/000002.part"] = b"foreign"
    elif case == "pending":
        m = store.manifest
        m["parts"][1].update(state="pending", sha256=None, uploaded_at=None)
        m.update(state="in_progress", completed_at=None)
        store.alter(m)
    else:
        store.data[part] = b"x" * len(store.data[part])
        if case == "readback":
            omit_part_hashes(store)
    before = store.data.copy()
    args = ["clean", REPO, *flags]
    error = cli(*args, rc=8)
    assert cli(*args, "--yes", rc=8) == error
    assert store.data == before
    store.api.delete_files.assert_not_called()
    store.api.delete_repo.assert_not_called()


def test_clean_plan_matches_deletions(cli, store, pushed):
    omit_part_hashes(store)
    args = ["clean", REPO, "--files-only", "--yes"]
    preview = cli(*args, "--dry-run")
    assert preview["deleted_count"] == 0
    assert preview["paths"] == sorted(store.data)
    store.api.delete_files.assert_not_called()
    for name in preview["paths"][:-1]:
        assert store.events.count(("download", name)) == 1
    store.events.clear()
    result = cli(*args)
    deleted = [
        name
        for call in store.api.delete_files.call_args_list
        for name in call.kwargs["file_paths"]
    ]
    assert deleted == preview["paths"] == result["paths"]
    assert result["deleted_count"] == len(deleted) == 3
    assert not result["partial_deletion"]
    # Full execution preflight, then an immediate readback before dispatch.
    for name in deleted[:-1]:
        assert store.events.count(("download", name)) == 2


@pytest.mark.parametrize("flags", [[], ["--files-only"]])
def test_foreign_payload_appearing_during_readback(cli, store, pushed, flags):
    omit_part_hashes(store)

    def download(**kw):
        path = store.download(**kw)
        if kw["file_path"].endswith(".part"):
            store.data["data/parts/unrelated"] = b"keep"
        return path

    store.api.download_file.side_effect = download
    cli("clean", REPO, "--yes", *flags, rc=8)
    store.api.delete_files.assert_not_called()
    store.api.delete_repo.assert_not_called()
    assert len(store.data) == 4


def test_repo_deletion_plan_includes_initial_files(cli, store, src):
    store.data["README.md"] = b"default"
    cli("push", src, "--transfer-id", "demo")
    preview = cli("clean", REPO)
    assert preview["delete_repo"] and preview["paths"] == sorted(store.data)
    result = cli("clean", REPO, "--yes")
    assert result["repo_deleted"] and result["deleted_count"] == len(preview["paths"])
    assert not store.data


def test_numeric_orphan_replacement_is_blocked(cli, store):
    part = "data/parts/000000.part"
    store.data[part] = b"alpha"

    def replace(**kw):
        old = store.files(**kw)
        store.data[part] = b"other"
        return old

    store.api.list_repo_files.side_effect = replace
    cli("clean", REPO, "--force-no-manifest", "--endpoint", "cn", "--yes", rc=8)
    store.api.delete_files.assert_not_called()
    store.api.delete_repo.assert_not_called()


def test_cleanup_rechecks_parts_on_forbidden_fallback(cli, store, pushed):
    def deny(**kw):
        store.data["data/parts/000000.part"] = b"other"
        raise HTTP(403)

    store.api.delete_repo.side_effect = deny
    cli("clean", REPO, "--yes", rc=8)
    store.api.delete_files.assert_not_called()


def test_clean_preflights_all_batches_then_rechecks_before_next_batch(
    cli, store, src, capsys
):
    for index in range(99):
        (src / f"f{index:02}").write_bytes(b"a")
    cli("push", src, "--transfer-id", "demo", "--mode", "raw")
    last = "data/parts/000100.part"
    original = store.data[last]
    other = b"x" * len(original)
    args = ["clean", REPO, "--yes", "--files-only"]
    store.data[last] = other
    cli(*args, rc=8)
    store.api.delete_files.assert_not_called()
    store.data[last] = original

    def replace_after_batch(**kw):
        response = store.delete(**kw)
        store.data[last] = other
        return response

    store.api.delete_files.side_effect = replace_after_batch
    assert main([*args, "--json"]) == 8
    result = json.loads(capsys.readouterr().out)["data"]
    assert result["partial_deletion"] and result["deleted_count"] == 100
    assert set(store.data) == {last, "manifest.json"} and store.data[last] == other
    store.api.delete_files.assert_called_once()


def test_unconfirmed_deletion_is_not_replayed(cli, store, pushed, capsys):
    def disconnect(**kw):
        response = store.delete(**kw)
        store.api.list_repo_files.side_effect = HTTP(503)
        return response

    store.api.delete_files.side_effect = disconnect
    assert main(["clean", REPO, "--yes", "--files-only", "--json"]) == 6
    result = json.loads(capsys.readouterr().out)["data"]
    assert result["deleted_count"] == 0 and result["deletion_unconfirmed"]
    assert set(store.data) == {"manifest.json"}
    store.api.delete_files.assert_called_once()


@pytest.mark.parametrize("fail_on_manifest", [False, True])
def test_partial_cleanup_report_and_resume(
    cli, store, pushed, capsys, fail_on_manifest
):
    def partial(**kw):
        if fail_on_manifest:
            if kw["file_paths"] != ["manifest.json"]:
                return store.delete(**kw)
        else:
            del store.data[kw["file_paths"][0]]
        raise HTTP(403)

    store.api.delete_files.side_effect = partial
    args = ["clean", REPO, "--yes", "--files-only"]
    assert main([*args, "--json"]) == 3
    payload = json.loads(capsys.readouterr().out)
    data = payload["data"]
    assert (
        data["deleted_count"] == 3 - len(store.data) == (2 if fail_on_manifest else 1)
    )
    assert data["partial_deletion"] and not data["files_deleted"]
    assert "manifest.json" in store.data
    store.api.delete_files.side_effect = store.delete
    assert cli(*args)["deleted_count"] == 3 - data["deleted_count"]
    assert not store.data


@pytest.mark.parametrize("cmd", ["status", "clean", "ls", "pull", "push"])
def test_transient_read_and_listing_retries(cli, store, tmp_path, src, cmd):
    repo = ["--repo", "alice/share"] if cmd == "ls" else []
    push = ["push", src, "--transfer-id", "demo", *repo]
    cli(*push)
    attempts = {"read": 0, "list": 0}

    def transient(method, name):
        def call(**kw):
            attempts[name] += 1
            if attempts[name] == 1:
                raise HTTP(503)
            return method(**kw)

        return call

    store.api.download_file.side_effect = transient(store.download, "read")
    store.api.list_repo_files.side_effect = transient(store.files, "list")
    args = {
        "status": ["status", REPO],
        "clean": ["clean", REPO],
        "ls": ["ls", *repo],
        "pull": ["pull", REPO, tmp_path / "out"],
        "push": push,
    }[cmd]
    cli(*args, "--retries", 1)
    assert attempts["read"] >= 2
    if cmd != "pull":
        assert attempts["list"] >= 2


@pytest.mark.parametrize("cmd", ["status", "clean", "ls"])
def test_listing_retry_budget(cli, store, pushed, cmd):
    args = [cmd, "--repo", "alice/share"] if cmd == "ls" else [cmd, REPO]
    store.api.list_repo_files.reset_mock()
    store.api.list_repo_files.side_effect = HTTP(503)
    cli(*args, "--retries", 11, rc=2)
    cli(*args, "--retries", 0, rc=6)
    assert store.api.list_repo_files.call_count == 1
    cli(*args, rc=6)
    assert store.api.list_repo_files.call_count == 5
