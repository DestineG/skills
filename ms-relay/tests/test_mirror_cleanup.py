"""Cross-site preflight, mutation confirmation, and recovery reports."""

import json

import pytest
from conftest import (
    AI,
    FIRST,
    HTTP,
    REPO,
    assert_no_deletion,
    assert_sessions_closed,
    failed_data,
    failure,
    make_mirror,
    push_receipt,
)

from ms_relay.errors import RelayError
from ms_relay.manifest import digest


def omit_identity(api, path, etag=None):
    listing = api.list_repo_files.side_effect

    def list_files(**kw):
        items = listing(**kw)
        for item in items:
            if item.path == path:
                item.sha256 = None
                item.etag = etag
        return items

    api.list_repo_files.side_effect = list_files


@pytest.mark.parametrize("second", [b"first", b"third"])
def test_files_only_preflight_locks_action_and_boilerplate_digest(
    cli, dual_store, src, tmp_path, capsys, second
):
    dual_store.data["README.md"] = b"first"
    source = push_receipt(cli, dual_store, src, tmp_path, "cn")
    both = make_mirror(cli, dual_store, source, tmp_path)
    dual_store.data["README.md"] = b"other"
    omit_identity(dual_store.api, "README.md")
    peer = dual_store.apis["ai"]
    listing = peer.list_repo_files.side_effect

    def change_during_peer_preflight(**kw):
        dual_store.data["README.md"] = second
        return listing(**kw)

    peer.list_repo_files.side_effect = change_during_peer_preflight
    data = failed_data(
        capsys, "clean", "--from-receipt", both, "--site", "all", "--yes", rc=8
    )
    assert "plan changed" in data["sites"]["cn"]["error"]["message"]
    assert data["skipped_sites"] == ["ai"]
    assert not data["partial_deletion"] and not data["partial_site_cleanup"]
    assert not data["deleted_count"] and not data["deletion_unconfirmed"]
    assert_no_deletion(dual_store)


@pytest.mark.parametrize(
    "etag", [None, True, "   ", 'W/"x"', "W/*", "*", '"*"', '""', '"broken', "x"]
)
@pytest.mark.parametrize("flags", [[], ["--files-only"]])
def test_immediate_predelete_rehash_blocks_unidentified_swap(
    cli, store, pushed, flags, etag
):
    omit_identity(store.api, FIRST, etag)

    def swap_after_read(**kw):
        path = store.download(**kw)
        if kw["file_path"] == FIRST:
            store.data[FIRST] = b"other"
        return path

    store.api.download_file.side_effect = swap_after_read
    cli("clean", REPO, "--yes", *flags, rc=8)
    assert store.events.count(("download", FIRST)) == 2
    assert store.data[FIRST] == b"other"
    assert_no_deletion(store)


@pytest.mark.parametrize("etag", ['"opaque-v1"', digest(b"alpha")])
def test_stable_strong_etag_keeps_initial_hashless_readback(cli, store, pushed, etag):
    omit_identity(store.api, FIRST, etag)
    result = cli("clean", REPO, "--yes")
    assert result["repo_deleted"]
    assert store.events.count(("download", FIRST)) == 1


def test_revalidate_after_ambiguous_orphan_batch(capsys, store):
    first, second = FIRST, "data/parts/000001.part"
    store.data = {first: b"alpha", second: b"other"}

    def lost_ack(**kw):
        del store.data[first]
        store.data[second] = b"newer"
        raise TimeoutError

    store.api.delete_files.side_effect = lost_ack
    data = failed_data(
        capsys, "clean", REPO, "--force-no-manifest", "--endpoint", "cn", "--yes", rc=6
    )
    assert data["deleted_paths"] == [first]
    assert data["deletion_unconfirmed"] and data["unconfirmed_paths"] == [second]
    assert store.data == {second: b"newer"}
    store.api.delete_files.assert_called_once()


@pytest.mark.parametrize(
    "case,rc",
    [
        ("present", 7),
        ("network", 6),
        ("denied", 3),
        ("lost_ack", 6),
        ("text404", 5),
        ("text403", 3),
    ],
)
def test_repo_absence_must_be_confirmed_before_next_site(
    dual_store, mirror, capsys, case, rc
):
    api = dual_store.api

    def unconfirmed(**kw):
        if case == "text404":
            api.get_repo.side_effect = TimeoutError(
                "timed out while inspecting HTTP 404 counter"
            )
        if case == "text403":
            raise TimeoutError("timed out while inspecting HTTP 403 counter")
        if case == "network":
            api.get_repo.side_effect = TimeoutError
        if case == "denied":
            api.get_repo.side_effect = HTTP(403)
        if case == "lost_ack":
            dual_store.drop(**kw)
            dual_store.data["other"] = b"replacement"
            dual_store.dropped.clear()
            raise TimeoutError

    api.delete_repo.side_effect = unconfirmed
    data = failed_data(
        capsys, "clean", "--from-receipt", mirror, "--yes", "--site", "all", rc=rc
    )
    cn = data["sites"]["cn"]
    assert data["deletion_unconfirmed"] and cn["deletion_unconfirmed"]
    assert not cn["repo_deleted"] and cn["deleted_count"] == 0
    assert "manifest.json" in cn["unconfirmed_paths"] and "confirmation_error" in cn
    assert data["partial_deletion"] and data["skipped_sites"] == ["ai"]
    api.delete_repo.assert_called_once()
    api.delete_files.assert_not_called()
    dual_store.apis["ai"].delete_repo.assert_not_called()
    if case == "lost_ack":
        assert dual_store.data == {"other": b"replacement"}


def test_lost_repo_ack_confirms_absence_but_stops(dual_store, mirror, capsys):
    def lost(**kw):
        dual_store.drop(**kw)
        raise TimeoutError

    dual_store.api.delete_repo.side_effect = lost
    data = failed_data(
        capsys, "clean", "--from-receipt", mirror, "--yes", "--site", "all", rc=6
    )
    assert data["sites"]["cn"]["repo_deleted"] and not data["deletion_unconfirmed"]
    assert data["deleted_count"] == 3 and data["skipped_sites"] == ["ai"]
    assert set(dual_store.repos) == {AI}


@pytest.mark.parametrize("etag", [None, True, "   ", 'W/"same"'])
@pytest.mark.parametrize("survivor", ["manifest.json", FIRST])
def test_lost_ack_keeps_identityless_replacement_uncertain(
    dual_store, mirror, capsys, survivor, etag
):
    api = dual_store.api
    if survivor == "manifest.json":
        # Resume a cleanup that already deleted the payloads.
        dual_store.data = {survivor: dual_store.data[survivor]}
    omit_identity(api, survivor, etag)
    replacement = b"x" * len(dual_store.data[survivor])

    def replace_and_disconnect(**kw):
        assert survivor in kw["file_paths"]
        dual_store.data[survivor] = replacement
        raise TimeoutError

    api.delete_files.side_effect = replace_and_disconnect
    data = failed_data(
        capsys,
        "clean",
        "--from-receipt",
        mirror,
        "--yes",
        "--site",
        "all",
        "--files-only",
        rc=6,
    )
    cn = data["sites"]["cn"]
    assert data["deletion_unconfirmed"] and cn["deletion_unconfirmed"]
    assert cn["unconfirmed_paths"] == [survivor] and cn["deleted_count"] == 0
    assert data["partial_site_cleanup"] and data["partial_deletion"]
    assert data["skipped_sites"] == ["ai"] and dual_store.data[survivor] == replacement
    api.delete_files.assert_called_once()
    dual_store.apis["ai"].delete_files.assert_not_called()


def test_interrupted_forbidden_delete_cannot_fall_back(dual_store, mirror, capsys):
    def interrupted(**kw):
        raise HTTP(403) from KeyboardInterrupt()

    dual_store.api.delete_repo.side_effect = interrupted
    data = failed_data(
        capsys, "clean", "--from-receipt", mirror, "--yes", "--site", "all", rc=1
    )
    cn = data["sites"]["cn"]
    assert cn["error"]["class"] == "UNKNOWN" and cn["deletion_unconfirmed"]
    assert data["skipped_sites"] == ["ai"] and not cn["degraded"]
    dual_store.api.delete_repo.assert_called_once()
    dual_store.api.delete_files.assert_not_called()
    dual_store.apis["ai"].delete_repo.assert_not_called()


@pytest.mark.parametrize("sibling,rc", [(TimeoutError, 1), (EOFError, 7)])
def test_grouped_interrupt_stops_mirror_delete_and_closes_both_hubs(
    dual_store, mirror, capsys, sibling, rc
):
    dual_store.api.delete_repo.side_effect = BaseExceptionGroup(
        "private SDK details", [KeyboardInterrupt(), sibling()]
    )
    report = failure(
        capsys, "clean", "--from-receipt", mirror, "--site", "all", "--yes", rc=rc
    )
    assert not report["error"]["retryable"] and "private SDK details" not in str(report)
    data = report["data"]
    assert data["skipped_sites"] == ["ai"] and data["partial_site_cleanup"]
    cn = data["sites"]["cn"]
    assert cn["error"]["class"] == ("UNKNOWN" if rc == 1 else "INTEGRITY")
    assert cn["deletion_unconfirmed"] and not cn["repo_deleted"]
    dual_store.api.delete_repo.assert_called_once()
    dual_store.api.delete_files.assert_not_called()
    dual_store.apis["ai"].delete_repo.assert_not_called()
    dual_store.apis["ai"].delete_files.assert_not_called()
    for api in dual_store.apis.values():
        assert_sessions_closed(api)


def test_reappearing_payload_on_control_deletion_stops_next_site(
    dual_store, mirror, capsys
):
    def reappear(**kw):
        dual_store.delete(**kw)
        if kw["file_paths"] == ["manifest.json"]:
            dual_store.data[FIRST] = b"foreign"

    dual_store.api.delete_files.side_effect = reappear
    data = failed_data(
        capsys,
        "clean",
        "--from-receipt",
        mirror,
        "--yes",
        "--site",
        "all",
        "--files-only",
        rc=8,
    )
    assert dual_store.data == {FIRST: b"foreign"}
    assert data["skipped_sites"] == ["ai"] and data["partial_site_cleanup"]
    dual_store.apis["ai"].delete_files.assert_not_called()


@pytest.mark.parametrize("cmd", ["status", "clean", "replicate"])
@pytest.mark.parametrize("conflict", ["missing", "size", "sha256"])
def test_manifest_listing_must_match_raw_bytes(
    dual_store, original, cli, tmp_path, cmd, conflict
):
    path = original
    if cmd != "replicate":
        path = make_mirror(cli, dual_store, original, tmp_path)
    api = dual_store.apis["ai"]
    listing = api.list_repo_files.side_effect

    def inconsistent(**kw):
        items = listing(**kw)
        for item in items:
            if item.path != "manifest.json":
                continue
            if conflict == "missing":
                return [entry for entry in items if entry is not item]
            if conflict == "size":
                item.size += 1
            else:
                item.sha256 = digest(b"different")
        return items

    api.list_repo_files.side_effect = inconsistent
    opts = {
        "status": ["--endpoint", "ai"],
        "clean": ["--yes", "--site", "all"],
        "replicate": ["--to", "ai", "--receipt-out", tmp_path / "out"],
    }[cmd]
    code = 7 if cmd != "clean" else 5 if conflict == "missing" else 8
    cli(cmd, "--from-receipt", path, *opts, rc=code)
    assert_no_deletion(dual_store)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("cmd", ["status", "clean"])
@pytest.mark.parametrize("explicit", [False, True])
def test_nested_interrupt_precedes_transient_and_guardrail(
    dual_store, mirror, cli, cmd, explicit
):
    dual_store.api.whoami.side_effect = TimeoutError

    def nested(**kw):
        inner = RelayError(6, "teardown")
        outer = RelayError(8, "wrapped")
        inner.__context__ = KeyboardInterrupt()
        if explicit:
            outer.__cause__ = inner
        else:
            outer.__context__ = inner
        raise outer

    dual_store.apis["ai"].download_file.side_effect = nested
    error = cli(cmd, "--from-receipt", mirror, rc=1)
    assert error["class"] == "UNKNOWN"
    assert_no_deletion(dual_store)


def test_completed_mirror_receipt_survives_two_close_errors(
    dual_store, original, capsys, tmp_path
):
    for api in dual_store.apis.values():
        api.openapi._session.close.side_effect = TimeoutError
    dest = tmp_path / "done.json"
    result = failed_data(
        capsys,
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--receipt-out",
        dest,
        rc=6,
    )
    assert result["receipt"] == json.loads(dest.read_bytes())
    assert result["target"]["repo_id"] == AI[1]
    assert {e["site"] for e in result["close_errors"]} == {"cn", "ai"}
    assert_no_deletion(dual_store)


@pytest.mark.parametrize("cmd", ["status", "pull", "clean"])
@pytest.mark.parametrize("version", [1, 2])
def test_completed_operation_survives_close_error(
    dual_store, original, mirror, capsys, tmp_path, cmd, version
):
    dual_store.api.legacy._session.close.side_effect = TimeoutError
    path = original if version == 1 else mirror
    options = {"pull": [tmp_path / "out"], "clean": ["--yes"], "status": []}
    data = failed_data(
        capsys, cmd, *options[cmd], "--from-receipt", path, "--endpoint", "cn", rc=6
    )
    assert data["close_errors"][0]["site"] == "cn"
    assert data["close_errors"][0]["class"] == "TRANSIENT"
    if cmd == "pull":
        assert data["site"] == "cn" and data["restored"] == 2
        assert (tmp_path / "out" / "a").read_bytes() == b"alpha"
    elif cmd == "clean":
        assert data["deleted_count"] == 3 and set(dual_store.repos) == {AI}
        assert (data if version == 1 else data["sites"]["cn"])["repo_deleted"]
    else:
        assert not (data if version == 1 else data["sites"]["cn"])["missing_parts"]
