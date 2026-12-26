import json
from pathlib import Path

import pytest
from conftest import HTTP, REPO
from modelscope_hub.errors import NotExistError, ServerError

from ms_relay.guardrails import Source
from ms_relay.manifest import digest
from ms_relay.standalone_entry import main

DEFAULTS = {".gitattributes": b"a" * 3818, "README.md": b"r" * 398}


@pytest.mark.parametrize("denied", [False, True])
def test_fresh_dataset_baseline(cli, store, src, denied):
    store.data.update(DEFAULTS)
    cli("push", src, "--transfer-id", "demo")
    assert store.manifest["initial_boilerplate"] == [
        {"path": n, "size_bytes": len(v), "sha256": digest(v)}
        for n, v in DEFAULTS.items()
    ]
    if denied:
        store.api.delete_repo.side_effect = HTTP(403)
    assert cli("clean", REPO)["delete_repo"]
    result = cli("clean", REPO, "--yes")
    store.api.delete_repo.assert_called_once()
    assert result["repo_deleted"] != denied and result["degraded"] == denied
    assert store.data == (DEFAULTS if denied else {})


@pytest.mark.parametrize(
    "case",
    [
        "existing",
        "foreign_before",
        "foreign_after",
        "hash",
        "size",
        "legacy",
        "removed",
        "forged",
    ],
)
def test_no_unsafe_drop(cli, store, src, case):
    store.data.update(DEFAULTS)
    if case == "existing":
        store.api.create_repo.side_effect = HTTP(409)
        store.data["README.md"] = b"user"
    if case == "foreign_before":
        store.data["foreign"] = b"keep"
    cli("push", src, "--transfer-id", "demo")
    m = store.manifest
    if case in ("foreign_before", "existing"):
        assert "initial_boilerplate" not in m
    if case == "foreign_after":
        store.data["new"] = b"extra"
    if case == "hash":
        store.data["README.md"] = b"x" * 398
    if case == "removed":
        del store.data["README.md"]
    if case == "size":
        m["initial_boilerplate"][0]["size_bytes"] += 1
    if case == "legacy":
        del m["initial_boilerplate"]
    if case == "forged":
        store.data["other"] = b"bad"
        m["initial_boilerplate"].append(
            {"path": "other", "sha256": digest(b"bad"), "size_bytes": 3}
        )
    store.alter(m)
    before = store.data.copy()
    info = cli("clean", REPO)
    assert (
        not info["delete_repo"]
        and info["skip_reason"]
        and info["manual_delete_url"].endswith("/settings")
    )
    err = cli("clean", REPO, "--strict-delete", "--yes", rc=8)
    assert info["skip_reason"] in err["message"]
    assert store.data == before
    store.api.delete_files.assert_not_called()
    result = cli("clean", REPO, "--yes")
    assert result["skip_reason"] == info["skip_reason"] and result["files_deleted"]
    store.api.delete_repo.assert_not_called()


def test_strict_shared_and_files_only(cli, src, store):
    cli("push", src, "--repo", "alice/share", "--transfer-id", "demo")
    args = ["clean", "alice/share:demo", "--yes", "--strict-delete"]
    cli(*args, rc=8)
    store.api.delete_files.assert_not_called()
    cli(*args, "--files-only")
    assert not store.data


def test_change_between_listings(cli, store, pushed):
    def listing(**kw):
        result = store.files(**kw)
        store.data["README.md"] = b"new"
        return result

    store.api.list_repo_files.side_effect = listing
    cli("clean", REPO, "--yes", "--strict-delete", rc=8)
    store.api.delete_files.assert_not_called()


@pytest.mark.parametrize(
    "code",
    [
        "QuotaLimitExceed",
        "StorageQuotaExceeded",
        "InsufficientSpace",
        "空间不足",
        "E3027",
    ],
)
def test_quota_not_degraded(cli, store, pushed, code):
    err = HTTP(403)
    err.response_body = {"code": code}
    store.api.delete_repo.side_effect = err
    error = cli("clean", REPO, "--yes", rc=4)
    assert error["retryable"]
    store.api.delete_files.assert_not_called()


QUOTA_REPO = "alice/ms-relay-quota"
QUOTA_URL = "https://modelscope.cn/datasets/" + QUOTA_REPO


@pytest.mark.parametrize("status,code", [(403, None), (400, "10020301011")])
def test_quota_repo_degrades(cli, src, store, status, code):
    cli("push", src, "--transfer-id", "quota")
    err = HTTP(status, QUOTA_URL)
    err.code = code
    store.api.delete_repo.side_effect = err
    result = cli("clean", QUOTA_REPO, "--yes")
    assert result["degraded"] and result["files_deleted"] and not store.data


@pytest.mark.parametrize("tid", ["quota", "quota-10020301011"])
@pytest.mark.parametrize(
    "kind,status,rc,calls", [(NotExistError, 404, 5, 1), (ServerError, 503, 6, 3)]
)
def test_quota_repo_retry(cli, src, store, tid, kind, status, rc, calls):
    repo = f"alice/ms-relay-{tid}"
    store.api.upload_file.side_effect = kind(
        "Upload failed",
        status_code=status,
        url=f"https://modelscope.cn/datasets/{repo}",
    )
    cli("push", src, "--transfer-id", tid, "--retries", 2, rc=rc)
    assert store.api.upload_file.call_count == calls
    assert store.api.upload_file.call_args.kwargs["repo_id"] == repo


@pytest.mark.parametrize(
    "kind,status,rc", [(NotExistError, 404, 5), (ServerError, 503, 6)]
)
def test_code_in_repo_never_degrades(cli, src, store, kind, status, rc):
    cli("push", src, "--transfer-id", "quota-10020301011")
    before = store.data.copy()
    store.api.delete_repo.side_effect = kind(
        "Delete failed", status_code=status, url=QUOTA_URL + "-10020301011"
    )
    cli("clean", QUOTA_REPO + "-10020301011", "--yes", rc=rc)
    store.api.delete_repo.assert_called_once()
    store.api.delete_files.assert_not_called()
    assert store.data == before


def test_auto_id_and_partial_receipt(cli, store, src, tmp_path, capsys, monkeypatch):
    receipt = tmp_path / "receipt.json"
    store.fail = "data/parts/000001.part"
    unlink = Source.unlink

    def check_before_unlink(self):
        assert json.loads(receipt.read_bytes())["state"] == "in_progress"
        unlink(self)

    monkeypatch.setattr(Source, "unlink", check_before_unlink)
    args = ["push", str(src), "--consume", "--receipt-out", str(receipt)]
    assert main(args + ["--json"]) == 3
    data = json.loads(capsys.readouterr().out)["data"]
    partial = json.loads(receipt.read_bytes())
    for key in ("transfer_id", "repo_id", "site", "endpoint"):
        assert partial[key] == store.manifest[key] == data[key]
    assert "--transfer-id " + data["transfer_id"] in data["resume_hint"]
    assert not (src / "a").exists()
    store.fail = None
    cli(*args, "--transfer-id", data["transfer_id"], "--resume")
    assert json.loads(receipt.read_bytes())["manifest_sha256"] == digest(
        store.data["manifest.json"]
    )


def test_stale_push_files_only_in_current_plan(cli, store, tmp_path, src, monkeypatch):
    base = tmp_path / "scratch"
    folder = base / (
        ".ms-relay-push-" + digest(b"cn\0alice/ms-relay-demo\0\0demo")[:16]
    )
    folder.mkdir(parents=True)
    untouched = [base / "000001.part", folder / "custom", folder / "999999.part"]
    stale = [folder / f"{i:06d}.part" for i in range(2)]
    for p in untouched + stale:
        p.write_bytes(b"old")
    checks = []

    def space(path, size):
        checks.append(path)
        assert not any(p.exists() for p in stale)

    monkeypatch.setattr("ms_relay.packer.disk_check", space)
    cli("push", src, "--tmp-dir", base, "--transfer-id", "demo", "--resume")
    assert len(checks) == 2
    for p in untouched:
        assert p.read_bytes() == b"old"
    assert not any(p.exists() for p in stale)
    assert [
        c.kwargs["path_or_fileobj"]
        for c in store.api.upload_file.call_args_list
        if c.kwargs["path_in_repo"].endswith(".part")
    ] == stale


def test_skipped_parts_preserved_cache_isolated(cli, store, tmp_path, pushed):
    root = tmp_path / "out"
    args = ["pull", REPO, root]
    cli(*args, "--keep-staging")
    stage = next((root / ".ms-relay-staging").rglob("000000")).parent
    other = stage.parent / "obsolete"
    other.mkdir()
    (other / "000000").touch()
    (stage / "keep").touch()
    (stage / "other-job").mkdir()
    (stage / "other-job" / "keep").write_bytes(b"busy")
    lock = (stage / ".active.lock").stat()
    assert cli(*args)["skipped"] == 2
    assert (stage / ".active.lock").stat().st_ino == lock.st_ino
    assert (stage / "other-job" / "keep").read_bytes() == b"busy"
    assert (stage / "keep").exists()
    assert (stage / "000000").read_bytes() == b"alpha"
    assert (other / "000000").exists()
    (root / "a").unlink()
    assert cli(*args)["restored"] == 1
    assert (stage / "000000").read_bytes() == b"alpha"
    caches = [
        Path(c.kwargs["cache_dir"])
        for c in store.api.download_file.call_args_list
        if c.kwargs["file_path"].endswith(".part")
    ]
    assert len(set(caches)) == 2 and all(p.is_relative_to(stage) for p in caches)


@pytest.mark.parametrize("empty", [True, False])
def test_no_remote_request_without_source(cli, store, tmp_path, empty):
    p = tmp_path / "src"
    if empty:
        p.mkdir()
    cli("push", p, rc=7)
    cli("push", p, "--transfer-id", "demo", rc=7)
    store.api.whoami.assert_not_called()
    store.api.create_repo.assert_not_called()


def test_explicit_resume_when_all_sources_consumed(cli, src, store):
    args = ["push", src, "--transfer-id", "demo", "--consume"]
    initial = cli(*args)
    assert not list(src.iterdir())
    assert cli(*args, "--resume")["manifest_sha256"] == initial["manifest_sha256"]


def test_ls_errors_are_local(cli, store, src):
    cli("ls", rc=2)
    store.api.whoami.assert_not_called()
    cli(
        "push",
        src,
        "--repo",
        "alice/share",
        "--transfer-id",
        "demo",
        "--note",
        "fold/3",
    )
    store.data["relays/badd/manifest.json"] = b"{"
    bad, good = cli("ls", "--repo", "alice/share")["transfers"]
    assert bad["state"] == "error" and bad["transfer_id"] == "badd"
    assert good["state"] == "complete"
