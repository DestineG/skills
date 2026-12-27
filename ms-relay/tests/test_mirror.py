"""Offline, end-to-end checks for cross-site replication and v2 operations."""

import errno
import json
import os
import threading
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import HTTP, REPO, TOKENS, assert_no_tokens

from ms_relay import hub, transfer
from ms_relay.manifest import digest
from ms_relay.standalone_entry import main

CN = ("cn", REPO)
AI = ("ai", "bob/ms-relay-demo")
FIRST = "data/parts/000000.part"
SECOND = "data/parts/000001.part"


def reset_history(store):
    store.calls.clear()
    for site, api in store.apis.items():
        api.reset_mock()
        store.site_events[site].clear()


def failed_data(capsys, *args, rc):
    """Inspect structured recovery details as well as the public exit status."""
    code = main([*map(str, args), "--json"])
    out, err = capsys.readouterr()
    assert_no_tokens(out + err)
    assert len(out.splitlines()) == 1
    response = json.loads(out)
    assert code == rc and not response["ok"], (code, response, err)
    return response["data"]


def assert_no_deletion(store):
    for api in store.apis.values():
        api.delete_repo.assert_not_called()
        api.delete_files.assert_not_called()


def push_receipt(cli, store, src, tmp_path, site, *extra):
    path = tmp_path / "original.json"
    cli(
        "push",
        src,
        "--endpoint",
        site,
        "--transfer-id",
        "demo",
        "--receipt-out",
        path,
        *extra,
    )
    reset_history(store)
    return path


@pytest.fixture
def original(cli, dual_store, src, tmp_path):
    return push_receipt(cli, dual_store, src, tmp_path, "cn")


@pytest.fixture
def mirror(cli, dual_store, original, tmp_path):
    path = tmp_path / "mirror.json"
    cli("replicate", "--from-receipt", original, "--to", "ai", "--receipt-out", path)
    reset_history(dual_store)
    return path


@pytest.mark.parametrize("source,target,mode", [(CN, AI, "raw"), (AI, CN, "pack")])
def test_replicate_preserves_content_and_modes(
    cli, dual_store, src, tmp_path, source, target, mode
):
    opts = ["--compress", "gzip"] if mode == "pack" else []
    path = push_receipt(
        cli, dual_store, src, tmp_path, source[0], "--mode", mode, *opts
    )
    remote = dual_store.repos[source]
    manifest = json.loads(remote["manifest.json"])
    # Simulate an executable uploaded on Unix, even on Windows test hosts.
    manifest["files"][0]["mode"] = 0o751
    remote["manifest.json"] = json.dumps(manifest).encode()
    v1 = json.loads(path.read_bytes())
    v1["manifest_sha256"] = digest(remote["manifest.json"])
    path.write_text(json.dumps(v1))
    before = remote.copy()
    result = cli(
        "replicate",
        "--from-receipt",
        path,
        "--to",
        target[0],
        "--receipt-out",
        path,
        "--tmp-dir",
        tmp_path / "scratch",
        "--workers",
        2,
        "--stall-timeout",
        1,
        "--retries",
        0,
        "--visibility",
        "private",
    )
    assert sorted(dual_store.calls) == sorted(TOKENS.items())
    assert_no_deletion(dual_store)
    dual_store.apis[source[0]].upload_file.assert_not_called()
    assert dual_store.repos[source] == before
    assert result == json.loads(path.read_bytes())
    assert_no_tokens(path.read_text())
    assert result["schema_version"] == 2
    assert result["endpoints"][source[0]] == v1
    replica = result["endpoints"][target[0]]
    assert replica["repo_id"] == target[1] and replica["transfer_id"] == "demo"
    copied = dual_store.repos[target]
    assert replica["manifest_sha256"] == digest(copied["manifest.json"])
    clone = json.loads(copied["manifest.json"])
    for key in (
        "files",
        "mode",
        "compress",
        "part_size_bytes",
        "source_kind",
        "source_name",
    ):
        assert clone[key] == manifest[key]
    for part in manifest["parts"]:
        name = part["remote_path"]
        assert copied[name] == before[name]
    dest = tmp_path / "restored"
    data = cli("pull", dest, "--from-receipt", path, "--endpoint", target[0])
    assert data["site"] == target[0] and data["restored"] == 2
    assert (dest / "a").read_bytes() == b"alpha"
    assert (dest / "manifest.json").read_bytes() == b"user payload"


def test_replicate_from_single_site_v2(cli, dual_store, mirror):
    partial = json.loads(mirror.read_bytes())
    del partial["endpoints"]["ai"]
    mirror.write_text(json.dumps(partial))
    result = cli(
        "replicate",
        "--from-receipt",
        mirror,
        "--to",
        "ai",
        "--repo",
        "bob/shared",
        "--transfer-id",
        "copy",
    )
    assert result["content_sha256"] == partial["content_sha256"]
    assert result["endpoints"]["cn"] == partial["endpoints"]["cn"]
    ai = result["endpoints"]["ai"]
    assert ai["repo_id"] == "bob/shared" and ai["remote_prefix"] == "relays/copy/"
    assert dual_store.repos["ai", "bob/shared"]["relays/copy/" + FIRST] == b"alpha"
    assert partial == json.loads(mirror.read_bytes())


def test_v2_replicate_checks_source_content_even_with_a_matching_v1_digest(
    cli, dual_store, mirror
):
    partial = json.loads(mirror.read_bytes())
    del partial["endpoints"]["ai"]
    changed = dual_store.manifest
    changed["files"][0]["mode"] ^= 0o100
    dual_store.alter(changed)
    partial["endpoints"]["cn"]["manifest_sha256"] = digest(
        dual_store.data["manifest.json"]
    )
    mirror.write_text(json.dumps(partial))
    cli("replicate", "--from-receipt", mirror, "--to", "ai", "--repo", "bob/new", rc=7)
    dual_store.apis["ai"].create_repo.assert_not_called()
    dual_store.apis["ai"].upload_file.assert_not_called()
    assert_no_deletion(dual_store)


@pytest.mark.parametrize("existing", ["manifest.json", FIRST])
def test_replicate_preserves_a_conflicting_target(cli, dual_store, original, existing):
    dual_store.repos[AI] = {existing: b"foreign"}
    api = dual_store.apis["ai"]
    api.create_repo.side_effect = HTTP(409)
    before = deepcopy(dual_store.repos)
    cli("replicate", "--from-receipt", original, "--to", "ai", rc=8)
    api.upload_file.assert_not_called()
    assert_no_deletion(dual_store)
    assert dual_store.repos == before


def test_target_default_repo_is_shared_and_blocks_strict_all_sites_cleanup(
    cli, dual_store, original, tmp_path
):
    cfg = tmp_path / "settings.toml"
    cfg.write_text(
        '[sites.cn]\ndefault_repo="alice/other"\n[sites.ai]\ndefault_repo="bob/shared"'
    )
    dual_store.apis["ai"].get_repo.side_effect = lambda repo_id, repo_type: (
        SimpleNamespace(repo_id=repo_id, visibility="public")
    )
    args = ["replicate", "--from-receipt", original, "--to", "ai", "--config", cfg]
    result = cli(*args, "--visibility", "public", "--receipt-out", original)
    target = result["endpoints"]["ai"]
    assert target["repo_id"] == "bob/shared" and target["repo_mode"] == "shared"
    payloads = dual_store.repos["ai", "bob/shared"]
    assert json.loads(payloads[target["manifest_path"]])["visibility"] == "public"
    assert dual_store.manifest["visibility"] == "private"
    clean = ["clean", "--from-receipt", original, "--yes", "--site", "all"]
    cli(*clean, "--strict-delete", rc=8)
    assert_no_deletion(dual_store)
    done = cli(*clean)
    assert done["sites"]["cn"]["repo_deleted"]
    assert done["sites"]["ai"]["skip_reason"] == "SHARED_REPOSITORY"
    assert dual_store.repos == {("ai", "bob/shared"): {}}


def test_replicate_preview_is_read_only(cli, dual_store, original):
    before = original.read_bytes()
    data = cli(
        "replicate",
        "--from-receipt",
        original,
        "--receipt-out",
        original,
        "--to",
        "ai",
        "--dry-run",
        "--namespace",
        "team",
        "--transfer-id",
        "copy",
    )
    assert data["dry_run"] and data["target"]["repo_id"] == "team/ms-relay-copy"
    assert data["total_parts"] == 2
    assert data["total_part_bytes"] == dual_store.manifest["total_part_bytes"]
    assert len(data["content_sha256"]) == 64
    assert sorted(dual_store.calls) == sorted(TOKENS.items())
    assert original.read_bytes() == before
    assert_no_deletion(dual_store)
    for api in dual_store.apis.values():
        api.create_repo.assert_not_called()
        api.upload_file.assert_not_called()


def test_replicate_usage_errors_are_local(cli, dual_store, original):
    args = ["replicate", "--from-receipt", original]
    cli(*args, rc=2)
    cli(*args, "--to", "cn", rc=2)
    cli(*args, "--to", "auto", rc=2)
    for invalid in (
        ["--consume"],
        ["--endpoint", "auto"],
        ["--endpoint", "cn"],
        ["--repo", "bob/shared", "--namespace", "bob"],
        ["--workers", 0],
        ["--workers", 17],
        ["--stall-timeout", "inf"],
        ["--stall-timeout", 0],
        ["--retries", -1],
        ["--retries", 11],
        ["--receipt-out", ""],
        ["--token-file", ""],
        ["--token-file-cn", ""],
        ["--token-file-ai", ""],
        ["--config", ""],
    ):
        cli(*args, "--to", "ai", *invalid, rc=2)
    assert not dual_store.calls


@pytest.mark.parametrize("site", ["cn", "ai"])
def test_replicate_needs_independent_credentials(
    cli, dual_store, original, monkeypatch, site
):
    monkeypatch.delenv("MODELSCOPE_API_TOKEN_" + site.upper())
    args = ["replicate", "--from-receipt", original, "--to", "ai"]
    assert site in cli(*args, rc=3)["message"]
    assert not dual_store.calls


@pytest.mark.parametrize("option", ["--token-file-cn", "--token-file-ai", "--config"])
def test_replicate_cannot_overwrite_credentials(
    cli, dual_store, original, tmp_path, option
):
    protected = tmp_path / "protected"
    value = 'endpoint="auto"' if option == "--config" else TOKENS[option[-2:]]
    protected.write_text(value)
    cli(
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        option,
        protected,
        "--receipt-out",
        protected,
        rc=8,
    )
    assert protected.read_text() == value
    assert not dual_store.calls


@pytest.mark.parametrize("kind", ["fresh", "existing", "shared"])
def test_target_boilerplate_comes_only_from_new_ephemeral_dataset(
    cli, dual_store, src, tmp_path, kind
):
    dual_store.data["README.md"] = b"original"
    path = push_receipt(cli, dual_store, src, tmp_path, "cn")
    shared = kind == "shared"
    target = ("ai", "bob/shared") if shared else AI
    opts = ["--repo", target[1]] if shared else []
    data = dual_store.repos[target] = {"README.md": b"target"}
    if kind == "existing":
        dual_store.apis["ai"].create_repo.side_effect = HTTP(409)
    result = cli("replicate", "--from-receipt", path, "--to", "ai", *opts)
    control = result["endpoints"]["ai"]["manifest_path"]
    manifest = json.loads(data[control])
    if kind == "fresh":
        assert manifest["initial_boilerplate"] == [
            {"path": "README.md", "size_bytes": 6, "sha256": digest(b"target")}
        ]
    else:
        assert "initial_boilerplate" not in manifest


@pytest.mark.parametrize("kind", ["fresh", "forbidden", "shared"])
def test_partial_upload_rolls_back_owned_target_only(
    dual_store, original, capsys, kind
):
    before = original.read_bytes()
    source = dual_store.repos[CN].copy()
    shared = kind == "shared"
    target = ("ai", "bob/shared") if shared else AI
    opts = ["--repo", target[1]] if shared else []
    initial = {"README.md": b"keep"}
    if shared:
        initial["relays/other/" + FIRST] = b"foreign"
    dual_store.repos[target] = initial.copy()
    api = dual_store.apis["ai"]
    upload = api.upload_file.side_effect

    def fail_second(**kw):
        if kw["path_in_repo"].endswith(SECOND):
            raise HTTP(503, TOKENS["ai"])
        upload(**kw)

    api.upload_file.side_effect = fail_second
    if kind == "forbidden":
        api.delete_repo.side_effect = HTTP(403)
    data = failed_data(
        capsys,
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        *opts,
        "--receipt-out",
        original,
        "--workers",
        1,
        "--retries",
        0,
        rc=6,
    )
    assert data["target"]["repo_id"] == target[1]
    assert data["rollback"]["repo_deleted"] == (kind == "fresh")
    assert any(
        name.endswith(FIRST)
        for op, name in dual_store.site_events["ai"]
        if op == "upload"
    )
    if shared:
        api.delete_repo.assert_not_called()
    else:
        api.delete_repo.assert_called_once()
    if kind == "fresh":
        assert target not in dual_store.repos
    else:
        assert api.delete_files.called
        assert data["rollback"]["files_deleted"]
        assert dual_store.repos[target] == initial
    assert dual_store.repos[CN] == source
    assert original.read_bytes() == before
    dual_store.api.delete_files.assert_not_called()
    dual_store.api.delete_repo.assert_not_called()


def test_rollback_failure_preserves_primary_upload_error_and_original_receipt(
    dual_store, original, capsys
):
    before = original.read_bytes()
    api = dual_store.apis["ai"]
    upload = api.upload_file.side_effect

    def denied(**kw):
        if kw["path_in_repo"] == SECOND:
            raise HTTP(403, TOKENS["ai"])
        upload(**kw)

    api.upload_file.side_effect = denied
    api.delete_repo.side_effect = HTTP(503, TOKENS["ai"])
    api.delete_files.side_effect = HTTP(503, TOKENS["ai"])
    args = ["replicate", "--from-receipt", original, "--to", "ai"]
    data = failed_data(capsys, *args, "--receipt-out", original, rc=3)
    assert data["target"]["repo_id"] == AI[1]
    assert data["rollback"]["error"]["class"] == "TRANSIENT"
    api.delete_repo.assert_called_once()
    assert original.read_bytes() == before


def test_lost_upload_ack_rolls_back_committed_shared_part_and_manifest(
    dual_store, original, capsys
):
    target = ("ai", "bob/shared")
    initial = {"relays/other/" + FIRST: b"other transfer"}
    dual_store.repos[target] = initial.copy()
    api = dual_store.apis["ai"]
    api.create_repo.side_effect = HTTP(409)
    upload = api.upload_file.side_effect
    part = "relays/demo/" + FIRST

    def lost_ack(**kw):
        upload(**kw)
        if kw["path_in_repo"] == part:
            raise TimeoutError(TOKENS["ai"])

    api.upload_file.side_effect = lost_ack
    args = ["replicate", "--from-receipt", original, "--to", "ai", "--repo", target[1]]
    data = failed_data(capsys, *args, "--retries", 0, rc=6)
    assert ("upload", part) in dual_store.site_events["ai"]
    assert data["rollback"]["paths"] == [part, "relays/demo/manifest.json"]
    assert dual_store.repos[target] == initial
    api.delete_repo.assert_not_called()


def test_corrupt_source_part_is_retried_before_upload_and_never_published(
    dual_store, original, capsys, tmp_path
):
    dual_store.repos[CN][SECOND] = b"x" * len(dual_store.repos[CN][SECOND])
    before = dual_store.repos[CN].copy()
    dest = tmp_path / "result.json"
    args = ["replicate", "--from-receipt", original, "--to", "ai"]
    result = failed_data(capsys, *args, "--receipt-out", dest, "--retries", 1, rc=7)
    assert result["rollback"]["repo_deleted"]
    assert dual_store.site_events["cn"].count(("download", SECOND)) == 2
    assert ("upload", SECOND) not in dual_store.site_events["ai"]
    assert dual_store.repos == {CN: before}
    assert not dest.exists()


def test_failed_in_place_publication_returns_verified_receipt_for_recovery(
    dual_store, original, capsys, monkeypatch
):
    before = original.read_bytes()
    source = dual_store.repos[CN].copy()
    replace = os.replace

    def fail_publication(src, dest):
        if Path(dest) == original:
            raise PermissionError
        return replace(src, dest)

    monkeypatch.setattr("ms_relay.guardrails.os.replace", fail_publication)
    args = ["replicate", "--from-receipt", original, "--to", "ai"]
    data = failed_data(capsys, *args, "--receipt-out", original, rc=8)
    assert data["target"]["repo_id"] == AI[1]
    assert data["receipt"]["endpoints"]["cn"] == json.loads(before)
    assert data["receipt"]["endpoints"]["ai"]["manifest_sha256"] == digest(
        dual_store.repos[AI]["manifest.json"]
    )
    assert_no_deletion(dual_store)
    assert original.read_bytes() == before
    assert dual_store.repos[CN] == source


def omit_hashes(api):
    listing = api.list_repo_files.side_effect

    def without_hash(**kw):
        items = listing(**kw)
        for item in items:
            if item.path.endswith(".part"):
                item.sha256 = None
        return items

    api.list_repo_files.side_effect = without_hash


@pytest.mark.parametrize("corrupt", [False, True])
def test_replicate_reads_back_unhashed_target_parts(
    cli, dual_store, original, tmp_path, corrupt
):
    api = dual_store.apis["ai"]
    omit_hashes(api)
    upload = api.upload_file.side_effect

    def replace(**kw):
        upload(**kw)
        if kw["path_in_repo"] == FIRST:
            dual_store.repos[AI][FIRST] = b"other"

    if corrupt:
        api.upload_file.side_effect = replace
    dest = tmp_path / "result.json"
    cli(
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--receipt-out",
        dest,
        "--retries",
        0,
        rc=7 if corrupt else 0,
    )
    assert ("download", FIRST) in dual_store.site_events["ai"]
    assert dest.exists() != corrupt


def probe_delays(monkeypatch, store, cn=0.010, ai=0.120):
    clock = threading.local()
    simultaneous = threading.Barrier(2, timeout=2)
    monkeypatch.setattr(
        hub, "time", SimpleNamespace(monotonic=lambda: getattr(clock, "tick", 0.0))
    )
    for site, delay in (("cn", cn), ("ai", ai)):
        api = store.apis[site]

        def whoami(api=api, delay=delay):
            assert api.openapi._timeout == (5, 5)
            simultaneous.wait()
            clock.tick = delay
            return api.whoami.return_value

        api.whoami.side_effect = whoami


@pytest.mark.parametrize(
    "cn,site,reason", [(0.059, "cn", "tie_prefer_cn"), (0.060, "ai", "lowest_latency")]
)
def test_pull_selects_in_parallel_at_50ms_boundary(
    cli, dual_store, mirror, monkeypatch, tmp_path, cn, site, reason
):
    probe_delays(monkeypatch, dual_store, cn, 0.010)
    monkeypatch.setenv("MS_RELAY_ENDPOINT", "ai" if site == "cn" else "cn")
    result = cli("pull", tmp_path / "out", "--from-receipt", mirror)
    assert result["site"] == site and result["selection_reason"] == reason
    assert result["sites"]["cn"]["rtt_ms"] == round(cn * 1000)
    assert result["sites"]["ai"]["rtt_ms"] == 10
    assert result["content_sha256"] == json.loads(mirror.read_bytes())["content_sha256"]
    assert sorted(dual_store.calls) == sorted(TOKENS.items())
    for key, api in dual_store.apis.items():
        api.whoami.assert_called_once()
        assert api.download_file.called == (site == key)


@pytest.mark.parametrize("pin", [False, True])
def test_pull_connects_directly_for_one_credential_or_explicit_site(
    cli, dual_store, mirror, tmp_path, monkeypatch, pin
):
    if not pin:
        monkeypatch.delenv("MODELSCOPE_API_TOKEN_CN")
    opts = ["--endpoint", "ai"] if pin else []
    args = ["pull", tmp_path / "out", "--from-receipt", mirror, *opts]
    assert cli(*args)["site"] == "ai"
    assert dual_store.calls == [("ai", TOKENS["ai"])]
    reset_history(dual_store)
    dual_store.apis["ai"].download_file.side_effect = HTTP(404)
    cli(*args, rc=5)
    assert dual_store.calls == [("ai", TOKENS["ai"])]


def test_no_mirror_credentials_means_no_connection(
    cli, dual_store, mirror, monkeypatch, tmp_path
):
    for site in TOKENS:
        monkeypatch.delenv("MODELSCOPE_API_TOKEN_" + site.upper())
    cli("pull", tmp_path / "out", "--from-receipt", mirror, rc=3)
    cli("status", "--from-receipt", mirror, rc=3)
    cli("clean", "--from-receipt", mirror, "--yes", "--site", "all", rc=3)
    assert not dual_store.calls


def test_missing_pinned_site_is_rejected_before_connecting(
    cli, dual_store, mirror, tmp_path
):
    single = json.loads(mirror.read_bytes())
    del single["endpoints"]["ai"]
    mirror.write_text(json.dumps(single))
    args = ["--from-receipt", mirror, "--endpoint", "ai"]
    cli("pull", tmp_path / "out", *args, rc=8)
    cli("status", *args, rc=8)
    cli("clean", *args, "--yes", rc=8)
    assert not dual_store.calls
    assert cli("pull", tmp_path / "out", "--from-receipt", mirror)["site"] == "cn"
    assert dual_store.calls == [("cn", TOKENS["cn"])]


@pytest.mark.parametrize(
    "status,kind,primary,keep",
    [
        (400, "UNAVAILABLE", "cn", False),
        (404, "NOT_FOUND", "ai", True),
        (503, "TRANSIENT", "cn", False),
    ],
)
def test_pull_failover_uses_independent_staging(
    cli, dual_store, mirror, tmp_path, monkeypatch, status, kind, primary, keep
):
    delays = (0.01, 0.12) if primary == "cn" else (0.12, 0.01)
    probe_delays(monkeypatch, dual_store, *delays)
    dest = tmp_path / "out"
    api = dual_store.apis[primary]
    original_download = api.download_file.side_effect

    def fail_second_part(**kw):
        if kw["file_path"] == SECOND:
            assert not (dest / "a").exists()
            raise HTTP(status, TOKENS[primary])
        return original_download(**kw)

    api.download_file.side_effect = fail_second_part
    result = cli(
        "pull",
        dest,
        "--from-receipt",
        mirror,
        "--workers",
        1,
        "--retries",
        0,
        "--tmp-dir",
        tmp_path / "stage",
        *(["--keep-staging"] if keep else []),
    )
    switched = result["failover"]
    assert switched["from"] == primary
    assert switched["to"] == result["site"] != primary
    assert switched["error"]["class"] == kind
    assert not result["sites"][primary]["ok"]
    assert (dest / "a").read_bytes() == b"alpha"
    assert (dest / "manifest.json").read_bytes() == b"user payload"
    stages = set()
    for site, api in dual_store.apis.items():
        (folder,) = [
            Path(call.kwargs["local_dir"])
            for call in api.download_file.call_args_list
            if call.kwargs["file_path"] == FIRST
        ]
        stage = folder.parent
        stages.add(stage)
        expected = {".active.lock"}
        if keep:
            expected.add("000000")
            if site != primary:
                expected.add("000001")
        assert {item.name for item in stage.iterdir()} == expected
    assert len(stages) == 2


def test_concurrent_corruption_takes_priority_over_retryable_download_error(
    cli, dual_store, mirror, tmp_path, monkeypatch
):
    probe_delays(monkeypatch, dual_store)
    dual_store.repos[CN][SECOND] = b"corrupt"
    download = dual_store.api.download_file.side_effect
    both = threading.Barrier(2, timeout=2)

    def concurrent_failure(**kw):
        if kw["file_path"].endswith(".part"):
            both.wait()
            if kw["file_path"] == FIRST:
                raise HTTP(503)
        return download(**kw)

    dual_store.api.download_file.side_effect = concurrent_failure
    args = ["pull", tmp_path / "out", "--from-receipt", mirror]
    cli(*args, "--workers", 2, "--retries", 0, rc=7)
    dual_store.apis["ai"].download_file.assert_not_called()


@pytest.mark.parametrize("rc", [3, 7, 8])
def test_pull_does_not_retry_auth_corruption_or_receipt_mismatch_on_peer(
    cli, dual_store, mirror, tmp_path, monkeypatch, rc
):
    probe_delays(monkeypatch, dual_store)
    if rc == 3:
        dual_store.api.download_file.side_effect = HTTP(403)
    elif rc == 7:
        dual_store.repos[CN][FIRST] = b"other"
    else:
        dual_store.repos[CN]["manifest.json"] += b" "
    dest = tmp_path / "out"
    cli("pull", dest, "--from-receipt", mirror, "--retries", 0, rc=rc)
    assert not (dest / "a").exists()
    dual_store.apis["ai"].download_file.assert_not_called()


def test_pull_cannot_switch_after_restore_starts(
    cli, dual_store, mirror, tmp_path, monkeypatch
):
    probe_delays(monkeypatch, dual_store)
    restore = transfer.restore

    def interrupt_after_publish(*args, **kw):
        restore(*args, **kw)
        raise HTTP(503)

    monkeypatch.setattr(transfer, "restore", interrupt_after_publish)
    dest = tmp_path / "out"
    cli("pull", dest, "--from-receipt", mirror, "--retries", 0, rc=6)
    assert (dest / "a").read_bytes() == b"alpha"
    dual_store.apis["ai"].download_file.assert_not_called()
    assert_no_deletion(dual_store)


def test_status_distinguishes_incomplete_parts_from_failed_site(
    cli, dual_store, mirror, capsys
):
    args = ["status", "--from-receipt", mirror]
    both = cli(*args)
    assert both["all_complete"] and both["any_complete"]
    assert set(both["sites"]) == {"cn", "ai"}
    assert all(site["complete"] for site in both["sites"].values())
    del dual_store.repos[AI][FIRST]
    partial = cli(*args)
    assert not partial["all_complete"] and partial["any_complete"]
    assert partial["sites"]["cn"]["complete"]
    assert not partial["sites"]["ai"]["complete"]
    assert partial["sites"]["ai"]["missing_parts"] == [0]
    del dual_store.repos[AI]["manifest.json"]
    failed = failed_data(capsys, *args, rc=5)
    assert failed["sites"]["ai"]["error"]["class"] == "NOT_FOUND"
    assert failed["sites"]["cn"]["complete"]
    assert not failed["all_complete"] and failed["any_complete"]


@pytest.mark.parametrize("order", [(CN, AI), (AI, CN)])
def test_status_reports_most_severe_failure_in_either_site_order(
    dual_store, mirror, capsys, order
):
    changed, unreachable = order
    dual_store.repos[changed]["manifest.json"] += b" "
    dual_store.apis[unreachable[0]].whoami.side_effect = HTTP(503)
    report = failed_data(capsys, "status", "--from-receipt", mirror, rc=8)
    assert report["sites"][changed[0]]["error"]["class"] == "GUARDRAIL"
    assert report["sites"][unreachable[0]]["error"]["class"] == "TRANSIENT"
    assert not report["all_complete"] and not report["any_complete"]


def test_content_digest_is_verified_before_using_any_replica(
    cli, dual_store, mirror, tmp_path, capsys
):
    bad = json.loads(mirror.read_bytes())
    bad["content_sha256"] = "0" * 64
    mirror.write_text(json.dumps(bad))
    args = ["--from-receipt", mirror]
    report = failed_data(capsys, "status", *args, rc=7)
    assert not report["all_complete"] and not report["any_complete"]
    for site in TOKENS:
        assert report["sites"][site]["error"]["class"] == "INTEGRITY"
    dest = tmp_path / "out"
    cli("pull", dest, *args, rc=7)
    cli("clean", *args, "--site", "all", "--yes", rc=7)
    assert_no_deletion(dual_store)
    assert not (dest / "a").exists()
    for events in dual_store.site_events.values():
        assert ("download", FIRST) not in events


def test_clean_preview_defaults_to_both_even_with_a_configured_endpoint(
    cli, dual_store, mirror, monkeypatch
):
    monkeypatch.setenv("MS_RELAY_ENDPOINT", "ai")
    args = ["clean", "--from-receipt", mirror]
    cli(*args, "--yes", rc=2)
    assert not dual_store.calls
    for opts in ([], ["--dry-run", "--yes"]):
        result = cli(*args, *opts)
        assert set(result["sites"]) == set(TOKENS)
        for key in (CN, AI):
            plan = result["sites"][key[0]]
            assert plan["dry_run"] and plan["delete_repo"]
            assert plan["paths"] == sorted(dual_store.repos[key])
    assert_no_deletion(dual_store)


def test_v2_clean_invalid_selectors_are_rejected_before_authentication(
    cli, dual_store, original, mirror, tmp_path
):
    args = ["clean", "--from-receipt", mirror, "--yes"]
    cli(*args, rc=2)
    cli(*args, "--endpoint", "auto", rc=2)
    cli(*args, "--endpoint", "cn", "--site", "cn", rc=2)
    cli(*args, "--endpoint", "ai", "--force-no-manifest", rc=2)
    cli(*args, "--site", "all", "--force-no-manifest", rc=2)
    cli("clean", "--from-receipt", original, "--site", "cn", rc=2)
    cli("clean", REPO, "--site", "cn", rc=2)
    cli("replicate", "--from-receipt", mirror, "--to", "ai", rc=2)
    pull = ["pull", tmp_path / "out", "--from-receipt", mirror]
    cli(*pull, "--site", "all", rc=2)
    cli(*pull, "--clean", "--yes", rc=2)
    cli(*pull, "--clean", "--yes", "--endpoint", "cn", rc=2)
    assert not dual_store.calls


@pytest.mark.parametrize("flag,site", [("--endpoint", "cn"), ("--site", "ai")])
def test_single_site_clean_does_not_open_other_site(
    cli, dual_store, mirror, flag, site
):
    result = cli("clean", "--from-receipt", mirror, flag, site, "--yes")
    assert dual_store.calls == [(site, TOKENS[site])]
    assert set(result["sites"]) == {site}
    assert result["sites"][site]["repo_deleted"]
    assert set(dual_store.repos) == {AI if site == "cn" else CN}


@pytest.mark.parametrize("failure", ["changed", "readback", "strict", "credential"])
def test_all_sites_preflight_never_deletes_before_second_site_passes(
    cli, dual_store, mirror, monkeypatch, failure
):
    args = ["clean", "--from-receipt", mirror, "--site", "all", "--yes"]
    ai = dual_store.repos[AI]
    if failure == "credential":
        monkeypatch.delenv("MODELSCOPE_API_TOKEN_AI")
    elif failure == "strict":
        ai["README.md"] = b"foreign"
        args.append("--strict-delete")
    else:
        ai[SECOND] = b"x" * len(ai[SECOND])
        if failure == "readback":
            omit_hashes(dual_store.apis["ai"])
    before = deepcopy(dual_store.repos)
    cli(*args, rc=3 if failure == "credential" else 8)
    if failure == "readback":
        assert ("download", SECOND) in dual_store.site_events["ai"]
    assert_no_deletion(dual_store)
    assert dual_store.repos == before


def test_late_site_failure_reports_already_committed_deletions(
    dual_store, mirror, capsys
):
    dual_store.apis["ai"].delete_repo.side_effect = HTTP(503, TOKENS["ai"])
    before = dual_store.repos[AI].copy()
    count = len(dual_store.repos[CN])
    result = failed_data(
        capsys,
        "clean",
        "--from-receipt",
        mirror,
        "--yes",
        "--site",
        "all",
        rc=6,
    )
    assert result["partial_site_cleanup"] and result["partial_deletion"]
    assert result["deleted_count"] == count
    assert result["sites"]["cn"]["repo_deleted"]
    assert result["sites"]["ai"]["error"]["class"] == "TRANSIENT"
    assert dual_store.repos == {AI: before}
    for api in dual_store.apis.values():
        api.delete_repo.assert_called_once()


@pytest.mark.parametrize("selection", ["ai", "all"])
def test_pull_with_cleanup_restores_before_deleting_selected_sites(
    cli, dual_store, mirror, tmp_path, selection
):
    dest = tmp_path / "out"

    def after_restore(site, **kw):
        assert (dest / "a").read_bytes() == b"alpha"
        assert (dest / "manifest.json").read_bytes() == b"user payload"
        return dual_store.drop(site=site, **kw)

    for site, api in dual_store.apis.items():
        api.delete_repo.side_effect = lambda site=site, **kw: after_restore(site, **kw)
    data = cli(
        "pull", dest, "--from-receipt", mirror, "--clean", "--yes", "--site", selection
    )
    expected = set(TOKENS) if selection == "all" else {"ai"}
    assert set(data["clean"]["sites"]) == expected
    assert set(dual_store.repos) == (set() if selection == "all" else {CN})


def test_file_source_streams_a_single_verified_part_at_a_time(
    cli, dual_store, tmp_path
):
    src = tmp_path / "executable"
    src.write_bytes(b"1" * (1 << 20) + b"2" * (1 << 20) + b"3")
    path = push_receipt(cli, dual_store, src, tmp_path, "cn", "--part-size", "1MiB")
    original = dual_store.manifest
    original["files"][0]["mode"] = 0o715
    dual_store.alter(original)
    r = json.loads(path.read_bytes())
    r["manifest_sha256"] = digest(dual_store.data["manifest.json"])
    path.write_text(json.dumps(r))
    uploaded = []
    scratch = tmp_path / "stage"
    api = dual_store.apis["ai"]
    upload = api.upload_file.side_effect

    def inspect_upload(**kw):
        item = kw["path_or_fileobj"]
        if isinstance(item, Path):
            assert all(not prev.exists() for prev in uploaded)
            assert item.is_relative_to(scratch)
            uploaded.append(item)
        return upload(**kw)

    api.upload_file.side_effect = inspect_upload
    data = cli("replicate", "--from-receipt", path, "--to", "ai", "--tmp-dir", scratch)
    assert len(uploaded) == 3 and not any(p.exists() for p in uploaded)
    assert [p.name for p in scratch.rglob("*") if p.is_file()] == [".active.lock"]
    target = json.loads(dual_store.repos[AI]["manifest.json"])
    assert data["source_kind"] == target["source_kind"] == "file"
    assert target["files"] == original["files"]


def test_replicate_rejects_incomplete_manifest_before_any_mutation(
    cli, dual_store, original
):
    m = dual_store.manifest
    m["parts"][-1].update(state="pending", sha256=None, uploaded_at=None)
    m.update(state="in_progress", completed_at=None)
    dual_store.alter(m)
    receipt = json.loads(original.read_bytes())
    receipt["manifest_sha256"] = digest(dual_store.data["manifest.json"])
    original.write_text(json.dumps(receipt))
    cli("replicate", "--from-receipt", original, "--to", "ai", rc=7)
    dual_store.apis["ai"].create_repo.assert_not_called()
    assert_no_deletion(dual_store)


def test_rollback_rechecks_ownership_after_readback(dual_store, original, capsys):
    api = dual_store.apis["ai"]
    omit_hashes(api)
    upload = api.upload_file.side_effect
    download = api.download_file.side_effect

    def interrupt(**kw):
        if kw["path_in_repo"] == SECOND:
            raise HTTP(503)
        return upload(**kw)

    def concurrent_write(**kw):
        path = download(**kw)
        if kw["file_path"] == FIRST:
            dual_store.repos[AI]["foreign"] = b"preserve"
        return path

    api.upload_file.side_effect = interrupt
    api.download_file.side_effect = concurrent_write
    result = failed_data(
        capsys,
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--retries",
        0,
        rc=6,
    )
    assert result["rollback"]["error"]["class"] == "GUARDRAIL"
    assert dual_store.repos[AI]["foreign"] == b"preserve"
    assert_no_deletion(dual_store)


def test_corruption_cannot_turn_into_a_transport_failover(
    cli, dual_store, mirror, monkeypatch, tmp_path
):
    probe_delays(monkeypatch, dual_store)
    download = dual_store.api.download_file.side_effect
    attempts = []

    def corrupt_then_unavailable(**kw):
        if kw["file_path"] == FIRST:
            attempts.append(kw["local_dir"])
            if len(attempts) > 1:
                raise HTTP(503)
            dual_store.data[FIRST] = b"other"
        return download(**kw)

    dual_store.api.download_file.side_effect = corrupt_then_unavailable
    cli("pull", tmp_path / "out", "--from-receipt", mirror, "--workers", 1, rc=7)
    assert len(attempts) == 1
    dual_store.apis["ai"].download_file.assert_not_called()


def test_fallback_site_requires_its_own_matching_inventory(
    cli, dual_store, mirror, tmp_path, monkeypatch
):
    probe_delays(monkeypatch, dual_store)
    dual_store.api.download_file.side_effect = HTTP(404)
    m = json.loads(dual_store.repos[AI]["manifest.json"])
    m["files"][0]["mode"] ^= 1
    raw = dual_store.repos[AI]["manifest.json"] = json.dumps(m).encode()
    bad = json.loads(mirror.read_bytes())
    bad["endpoints"]["ai"]["manifest_sha256"] = digest(raw)
    mirror.write_text(json.dumps(bad))
    dest = tmp_path / "out"
    cli("pull", dest, "--from-receipt", mirror, rc=7)
    assert not dest.exists()
    assert dual_store.site_events["ai"] == [("download", "manifest.json")]


def test_selected_site_has_an_independent_transfer_id(cli, dual_store, original):
    cli(
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--transfer-id",
        "copy",
        "--receipt-out",
        original,
    )
    reset_history(dual_store)
    args = ["clean", "--from-receipt", original, "--site", "ai", "--transfer-id"]
    cli(*args, "demo", rc=8)
    assert not dual_store.calls
    assert cli(*args, "copy")["sites"]["ai"]["transfer_id"] == "copy"
    assert_no_deletion(dual_store)


def test_interrupt_cancels_remaining_site_deletions(dual_store, mirror, capsys):
    dual_store.api.delete_repo.side_effect = KeyboardInterrupt
    args = ["clean", "--from-receipt", mirror, "--site", "all", "--yes"]
    result = failed_data(capsys, *args, rc=1)
    assert result["sites"]["cn"]["error"]["class"] == "UNKNOWN"
    assert result["deleted_count"] == 0
    dual_store.apis["ai"].delete_repo.assert_not_called()
    dual_store.apis["ai"].delete_files.assert_not_called()


def test_visibility_change_does_not_publish_a_private_source(cli, dual_store, original):
    m = dual_store.manifest
    m["visibility"] = "public"
    dual_store.alter(m)
    r = json.loads(original.read_bytes())
    r["manifest_sha256"] = digest(dual_store.data["manifest.json"])
    original.write_text(json.dumps(r))
    cli("replicate", "--from-receipt", original, "--to", "ai", rc=8)
    dual_store.apis["ai"].create_repo.assert_not_called()
    dual_store.apis["ai"].upload_file.assert_not_called()


def test_sensitive_v2_metadata_is_blocked_before_probing(
    cli, dual_store, mirror, tmp_path
):
    r = json.loads(mirror.read_bytes())
    r["source_name"] = "sk-" + "a" * 20
    mirror.write_text(json.dumps(r))
    cli("pull", tmp_path / "out", "--from-receipt", mirror, rc=8)
    cli("status", "--from-receipt", mirror, rc=8)
    cli("clean", "--from-receipt", mirror, "--site", "all", "--yes", rc=8)
    assert not dual_store.calls


@pytest.mark.parametrize("conflict", ["foreign", "merge", "disk"])
def test_local_guardrails_never_switch_site(
    cli, dual_store, mirror, monkeypatch, tmp_path, conflict
):
    probe_delays(monkeypatch, dual_store)
    dest = tmp_path / "out"
    dest.mkdir()
    if conflict == "disk":

        def no_space(*args, **kwargs):
            raise OSError(errno.ENOSPC, "Insufficient disk space")

        monkeypatch.setattr(transfer, "stage_part", no_space)
    else:
        (dest / ("a" if conflict == "merge" else "unrelated")).write_bytes(b"keep")
    flags = ["--merge"] if conflict == "merge" else []
    cli("pull", dest, "--from-receipt", mirror, *flags, rc=8)
    dual_store.apis["ai"].download_file.assert_not_called()
    assert not (dest / "manifest.json").exists()


def test_corrupt_hashless_target_never_publishes_complete(
    dual_store, original, tmp_path, capsys
):
    api = dual_store.apis["ai"]
    omit_hashes(api)
    upload = api.upload_file.side_effect
    published = []

    def corrupt(**kw):
        upload(**kw)
        if kw["path_in_repo"] == SECOND:
            dual_store.repos[AI][SECOND] = b"x" * len(dual_store.repos[AI][SECOND])
        if kw["path_in_repo"] == "manifest.json":
            published.append(json.loads(kw["path_or_fileobj"])["state"])

    api.upload_file.side_effect = corrupt
    path = tmp_path / "result.json"
    data = failed_data(
        capsys,
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--receipt-out",
        path,
        "--retries",
        0,
        rc=7,
    )
    assert set(published) == {"in_progress"}
    assert json.loads(dual_store.repos[AI]["manifest.json"])["state"] == "in_progress"
    assert data["rollback"]["error"]["class"] == "GUARDRAIL"
    assert_no_deletion(dual_store)
    assert not path.exists()


@pytest.mark.parametrize("when", ["during_readback", "after_publication", "final_read"])
def test_replicate_rechecks_target_inventory(cli, dual_store, original, tmp_path, when):
    api = dual_store.apis["ai"]
    omit_hashes(api)
    listing = api.list_repo_files.side_effect
    download = api.download_file.side_effect
    replaced = False
    complete_reads = 0

    def with_ids(**kw):
        items = listing(**kw)
        for item in items:
            if item.path == FIRST:
                item.blob_id = "new" if replaced else "original"
        return items

    def change_earlier_part(**kw):
        nonlocal replaced, complete_reads
        path = download(**kw)
        if when == "during_readback" and kw["file_path"] == SECOND:
            dual_store.repos[AI].pop(FIRST, None)
        if (
            kw["file_path"] == "manifest.json"
            and json.loads(path.read_bytes())["state"] == "complete"
        ):
            complete_reads += 1
            replaced = when == "after_publication" or complete_reads >= 2
        return path

    api.list_repo_files.side_effect = with_ids
    api.download_file.side_effect = change_earlier_part
    dest = tmp_path / "new.json"
    cli(
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--receipt-out",
        dest,
        rc=7,
    )
    assert not dest.exists()
    if when != "during_readback":
        assert replaced
        assert_no_deletion(dual_store)


def test_replicate_blocks_credential_digest_before_mutation(
    cli, dual_store, src, tmp_path
):
    raw = b'endpoint="auto"\n'
    (src / "a").write_bytes(raw)
    path = push_receipt(cli, dual_store, src, tmp_path, "cn")
    cfg = tmp_path / "new-config"
    cfg.write_bytes(raw)
    cli("replicate", "--from-receipt", path, "--to", "ai", "--config", cfg, rc=8)
    dual_store.apis["ai"].create_repo.assert_not_called()
    dual_store.apis["ai"].upload_file.assert_not_called()
    assert dual_store.events == [("download", "manifest.json")]


@pytest.mark.parametrize(
    "payload", ["raw", "split", "tar", "gzip", "zstd", "config", "encoded"]
)
def test_replicate_scans_payload_before_upload(cli, dual_store, tmp_path, payload):
    secret = b"never+publish/credential"
    needle = secret
    if payload == "config":
        needle = b'endpoint="auto"\n'
    if payload == "encoded":
        needle = b"never%2Bpublish%2Fcredential"
    source = tmp_path / "file"
    prefix = b"x" * ((1 << 20) - 7) if payload == "split" else b"prefix"
    source.write_bytes(prefix + needle + b"suffix")
    opts = ["--part-size", "1MiB"]
    if payload in ("tar", "gzip", "zstd"):
        opts += [
            "--mode",
            "pack",
            "--compress",
            "none" if payload == "tar" else payload,
        ]
    path = push_receipt(cli, dual_store, source, tmp_path, "cn", *opts)
    # Simulate a receiver whose local credentials differ from the uploader.
    legacy = tmp_path / ".config" / "ms-relay" / "token.txt"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(secret)
    args = []
    if payload == "config":
        cfg = tmp_path / "settings"
        cfg.write_bytes(needle)
        args = ["--config", cfg]
    error = cli("replicate", "--from-receipt", path, "--to", "ai", *args, rc=8)
    assert "Credential embedded" in error["message"]
    assert all(
        name == "manifest.json"
        for op, name in dual_store.site_events["ai"]
        if op == "upload"
    )
    assert AI not in dual_store.repos


@pytest.mark.parametrize(
    "flag", ["--namespace", "--repo", "default_repo", "--transfer-id"]
)
def test_replicate_checks_target_options_locally(
    cli, dual_store, original, tmp_path, flag
):
    cfg = tmp_path / "settings"
    cfg.write_text('[sites.ai]\ndefault_repo="bad"')
    args = [flag, "bad/name/path"]
    if flag == "default_repo":
        args = ["--config", cfg]
    if flag == "--transfer-id":
        legacy = tmp_path / ".config" / "ms-relay" / "token.txt"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_bytes(b"private-key")
        args = [flag, "private-key"]
    cli("replicate", "--from-receipt", original, "--to", "ai", *args, rc=8)
    assert not dual_store.calls


def test_replicate_preview_checks_visibility(cli, dual_store, original):
    api = dual_store.apis["ai"]
    api.get_repo.side_effect = lambda repo_id, repo_type: SimpleNamespace(
        repo_id=repo_id, visibility="public"
    )
    args = ["replicate", "--from-receipt", original, "--dry-run", "--to", "ai"]
    cli(*args, rc=8)
    api.get_repo.side_effect = HTTP(404)
    assert cli(*args)["dry_run"]
    api.create_repo.assert_not_called()
    api.upload_file.assert_not_called()


def test_status_leaves_hashless_parts_unverified(cli, dual_store, mirror):
    omit_hashes(dual_store.apis["ai"])
    dual_store.repos[AI][FIRST] = b"other"
    report = cli("status", "--from-receipt", mirror)
    ai = report["sites"]["ai"]
    assert not ai["complete"] and not ai["missing_parts"]
    assert ai["unverified_parts"] == [0, 1]
    assert report["any_complete"] and not report["all_complete"]
    assert dual_store.site_events["ai"] == [("download", "manifest.json")]


@pytest.mark.parametrize(
    "failure,code",
    [(TimeoutError, 6), (KeyboardInterrupt, 1), (EOFError, 7), (PermissionError, 8)],
)
def test_destructive_failure_skips_remaining_sites(
    dual_store, mirror, capsys, failure, code
):
    dual_store.api.delete_repo.side_effect = failure
    result = failed_data(
        capsys, "clean", "--from-receipt", mirror, "--site", "all", "--yes", rc=code
    )
    assert result["selected_sites"] == ["cn", "ai"]
    assert result["partial_site_cleanup"] and result["skipped_sites"] == ["ai"]
    assert result["sites"]["cn"]["deletion_unconfirmed"]
    assert result["deletion_unconfirmed"] and result["sites"]["ai"]["skipped"]
    assert result["deleted_count"] == 0
    dual_store.apis["ai"].delete_repo.assert_not_called()
    dual_store.apis["ai"].delete_files.assert_not_called()


@pytest.mark.parametrize("cmd", ["status", "clean"])
def test_interrupt_overrides_previous_transient(cli, dual_store, mirror, cmd):
    dual_store.api.whoami.side_effect = TimeoutError
    dual_store.apis["ai"].download_file.side_effect = KeyboardInterrupt
    error = cli(cmd, "--from-receipt", mirror, rc=1)
    assert error["class"] == "UNKNOWN" and not error["retryable"]
    assert_no_deletion(dual_store)


def test_pull_reports_broken_explicit_credential(cli, dual_store, mirror, tmp_path):
    args = ["pull", tmp_path / "out", "--from-receipt", mirror]
    data = cli(*args, "--token-file-cn", tmp_path / "missing")
    assert data["sites"]["cn"]["error"]["class"] == "AUTH"
    assert data["sites"]["cn"]["token_source"] == "--token-file-cn"
    assert data["selection_reason"] == "fallback_only_healthy"
    assert dual_store.calls == [("ai", TOKENS["ai"])]
    single = cli(*args, "--endpoint", "ai")
    assert single["sites"]["ai"].keys() == data["sites"]["ai"].keys()
    assert single["sites"]["ai"]["username"] == "bob"


def test_clean_failure_preserves_successful_failover(
    dual_store, mirror, capsys, monkeypatch, tmp_path
):
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0))
    dual_store.api.download_file.side_effect = HTTP(404)
    dual_store.apis["ai"].delete_repo.side_effect = TimeoutError
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "a").write_bytes(b"alpha")
    report = failed_data(
        capsys,
        "pull",
        dest,
        "--from-receipt",
        mirror,
        "--clean",
        "--yes",
        "--site",
        "ai",
        "--retries",
        0,
        rc=6,
    )
    assert report["site"] == report["failover"]["to"] == "ai"
    assert report["restored"] == report["skipped"] == 1
    assert (dest / "manifest.json").read_bytes() == b"user payload"
    assert report["clean"]["sites"]["ai"]["deletion_unconfirmed"]
    assert report["clean"]["error"]["class"] == "TRANSIENT"


def test_close_failures_preserve_replication_rollback(dual_store, original, capsys):
    dual_store.repos[CN][FIRST] = b"other"
    for api in dual_store.apis.values():
        api.openapi._session.close.side_effect = TimeoutError
    report = failed_data(
        capsys,
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--retries",
        0,
        rc=7,
    )
    assert report["rollback"]["repo_deleted"] and report["target"]["site"] == "ai"
    assert {e["site"] for e in report["close_errors"]} == {"cn", "ai"}
    assert all(e["class"] == "TRANSIENT" for e in report["close_errors"])


@pytest.mark.parametrize("cmd", ["pull", "status", "clean"])
def test_close_failure_preserves_site_error(dual_store, mirror, capsys, cmd, tmp_path):
    dual_store.api.openapi._read_session.close.side_effect = TimeoutError
    dual_store.data["manifest.json"] += b" "
    args = [tmp_path / "out"] if cmd == "pull" else []
    report = failed_data(
        capsys, cmd, *args, "--from-receipt", mirror, "--endpoint", "cn", rc=8
    )
    assert report["sites"]["cn"]["error"]["class"] == "GUARDRAIL"
    assert report["close_errors"][0]["class"] == "TRANSIENT"
    assert_no_deletion(dual_store)


def test_restore_error_survives_foreign_staging_replacement(
    dual_store, mirror, capsys, tmp_path, monkeypatch
):
    stage = tmp_path / "stage"

    def replace_and_fail(root, parts, records, paths, *args):
        paths[0].write_bytes(b"foreign")
        raise EOFError

    monkeypatch.setattr(transfer, "restore", replace_and_fail)
    report = failed_data(
        capsys,
        "pull",
        tmp_path / "out",
        "--from-receipt",
        mirror,
        "--endpoint",
        "cn",
        "--tmp-dir",
        stage,
        rc=7,
    )
    assert report["sites"]["cn"]["error"]["class"] == "INTEGRITY"
    assert report["cleanup_error"]["class"] == "GUARDRAIL"
    assert next(stage.rglob("000000")).read_bytes() == b"foreign"
    assert not list(stage.rglob("000001"))
    assert_no_deletion(dual_store)


def test_v1_cleanup_failure_preserves_restored_files(
    dual_store, original, capsys, tmp_path
):
    dual_store.api.delete_repo.side_effect = TimeoutError
    dest = tmp_path / "restored"
    report = failed_data(
        capsys, "pull", dest, "--from-receipt", original, "--clean", "--yes", rc=6
    )
    assert report["site"] == "cn" and report["restored"] == 2
    assert report["clean"]["deletion_unconfirmed"]
    assert (dest / "a").read_bytes() == b"alpha"


def test_part_cleanup_error_cannot_trigger_failover(
    dual_store, mirror, capsys, tmp_path, monkeypatch
):
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0))
    dual_store.data[FIRST] = b"other"
    stage = tmp_path / "stage"
    remove = transfer.shutil.rmtree

    def fail_staging_only(folder, *args, **kwargs):
        if Path(folder).is_relative_to(stage):
            raise TimeoutError
        return remove(folder, *args, **kwargs)

    monkeypatch.setattr(transfer.shutil, "rmtree", fail_staging_only)
    report = failed_data(
        capsys,
        "pull",
        tmp_path / "out",
        "--from-receipt",
        mirror,
        "--tmp-dir",
        stage,
        "--workers",
        1,
        rc=7,
    )
    assert report["cleanup_error"]["class"] == "TRANSIENT"
    assert dual_store.events.count(("download", FIRST)) == 1
    dual_store.apis["ai"].download_file.assert_not_called()
