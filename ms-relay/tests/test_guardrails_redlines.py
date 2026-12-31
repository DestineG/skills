import io
import os
import tarfile
from pathlib import Path
from urllib.parse import quote

import pytest
from conftest import HTTP, REPO, TOKEN
from modelscope_hub.errors import APIError

from ms_relay.errors import RelayError
from ms_relay.guardrails import protect, safe_tree
from ms_relay.manifest import digest


def test_no_confirmation(cli, store, pushed, tmp_path):
    assert cli("clean", REPO)["dry_run"]
    assert cli("clean", REPO, "--yes", "--dry-run")["dry_run"]
    before = len(store.events)
    cli("pull", REPO, tmp_path, "--clean", rc=8)
    cli("pull", REPO, tmp_path, "--clean", "--allow-incomplete", "--yes", rc=8)
    assert len(store.events) == before
    cli("clean", "alice/production", "--yes", rc=8)
    cli("clean", REPO, "--transfer-id", "oops", "--yes", rc=8)
    store.api.delete_repo.assert_not_called()
    store.api.delete_files.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("remote_prefix", "relays/"),
        ("site", "ai"),
        ("endpoint", "https://www.modelscope.ai"),
        ("repo_id", "other/production"),
        ("repo_mode", "shared"),
        ("transfer_id", "other"),
        ("tool", "foreign"),
    ],
)
def test_identity(cli, store, pushed, field, value):
    store.alter(dict(store.manifest, **{field: value}))
    cli("clean", REPO, "--yes", rc=8)
    store.api.delete_repo.assert_not_called()
    store.api.delete_files.assert_not_called()


def test_shared_isolation(cli, store, src):
    cli("push", src, "--repo", REPO, "--transfer-id", "demo")
    store.data["relays/demo2/manifest.json"] = b"unrelated"
    cli("clean", REPO + ":demo", "--yes")
    assert store.data == {"relays/demo2/manifest.json": b"unrelated"}
    store.api.delete_repo.assert_not_called()
    assert all(
        n.startswith("relays/demo/")
        for c in store.api.delete_files.call_args_list
        for n in c.kwargs["file_paths"]
    )


@pytest.mark.parametrize("foreign", ["README.md", "data/a[bc]", "relays/demo/other"])
def test_foreign(cli, store, pushed, foreign):
    store.data[foreign] = b"foreign"
    cli("clean", REPO, "--yes", rc=8 if foreign.startswith("data/") else 0)
    store.api.delete_repo.assert_not_called()
    assert store.data[foreign] == b"foreign"
    if foreign.startswith("data/"):
        assert "manifest.json" in store.data


@pytest.mark.parametrize("status", [400, 403])
def test_degrade(cli, store, pushed, status):
    store.api.delete_repo.side_effect = APIError(
        "Delete denied", status_code=status, response_body={"Code": 10020301011}
    )
    cli("clean", REPO, "--yes", "--strict-delete", rc=3)
    assert len(store.data) == 3
    result = cli("clean", REPO, "--yes")
    assert result["degraded"] and result["files_deleted"] and not result["repo_deleted"]
    assert (
        result["manual_delete_url"]
        == "https://www.modelscope.cn/datasets/" + REPO + "/settings"
    )
    assert not store.data and store.api.delete_files.call_args.kwargs["file_paths"] == [
        "manifest.json"
    ]


def test_forbidden_files(cli, store, pushed):
    store.api.delete_files.side_effect = HTTP(403)
    cli("clean", REPO, "--yes", "--files-only", rc=3)
    assert "manifest.json" in store.data


def test_force_orphans(cli, store):
    store.data = {f"data/parts/{i:06d}.part": b"" for i in range(204)}
    extra = {
        "data/parts/a[bc].part": b"x",
        "README.md": b"keep",
        "data/parts/nested/000000.part": b"keep",
    }
    store.data.update(extra)
    args = ("clean", REPO, "--force-no-manifest")
    cli(*args, "--yes", rc=8)
    cli(*args, "--endpoint", "cn", rc=8)
    invalid = "data/parts/../000000.part"
    store.data[invalid] = b"keep"
    cli(*args, "--endpoint", "cn", "--yes", "--retries", 0, rc=6)
    store.api.delete_files.assert_not_called()
    assert store.data.pop(invalid) == b"keep"

    def partial(**kw):
        if len(kw["file_paths"]) > 1:
            del store.data[kw["file_paths"][0]]
            store.api.delete_files.side_effect = store.delete
            raise HTTP(503)

    store.api.delete_files.side_effect = partial
    cli(*args, "--endpoint", "cn", "--yes")
    assert store.data == extra
    assert all(
        not call.args and len(call.kwargs["file_paths"]) <= 100
        for call in store.api.delete_files.call_args_list
    )
    store.api.delete_repo.assert_not_called()


@pytest.mark.parametrize("key", ["ML_INPUT_DIR", "ML_CODE_DIR", "ML_RESUME_DIR"])
def test_protected(cli, src, store, monkeypatch, key):
    monkeypatch.setenv(key, str(src))
    cli("push", src / "a", "--consume", rc=8)
    cli("push", src, "--consume", rc=8)
    store.api.create_repo.assert_not_called()


def test_roots():
    for p in (
        Path.cwd(),
        Path.cwd().parent,
        Path.home(),
        Path.cwd().parents[-1],
        Path("/content").resolve(),
        Path("/content/drive-other/data").resolve(),
    ):
        with pytest.raises(RelayError):
            protect(p)


def test_hardlink_and_dryrun(cli, src, store):
    assert len(cli("push", src, "--consume", "--dry-run")["would_consume_files"]) == 2
    (src / "hard").hardlink_to(src / "a")
    cli("push", src, "--consume", rc=8)
    store.api.upload_file.assert_not_called()


@pytest.mark.parametrize("kind", ["reparse", "symlink", "duplicate", "readonly"])
def test_fs_guards(cli, store, src, monkeypatch, kind):
    original = Path.lstat

    class Altered:
        def __init__(self, s):
            self.s = s
            self.st_mode = 0o120777 if kind == "symlink" else s.st_mode
            if kind == "reparse":
                self.st_file_attributes = 1024
            if kind == "duplicate":
                self.st_ino = 123

        def __getattr__(self, key):
            return getattr(self.s, key)

    def lstat(path):
        s = original(path)
        return Altered(s) if path.parent == src and kind != "readonly" else s

    monkeypatch.setattr(Path, "lstat", lstat)
    if kind == "readonly":
        monkeypatch.setattr(os, "access", lambda *a: False)
    cli("push", src, "--consume", rc=8)
    store.api.upload_file.assert_not_called()


def test_unlink_revalidation(cli, src, store):
    def upload(**kw):
        store.upload(**kw)
        if kw["path_in_repo"].endswith(".part"):
            p = src / "a"
            old = p.stat()
            p.write_bytes(b"other")
            os.utime(p, ns=(old.st_atime_ns, old.st_mtime_ns))

    store.api.upload_file.side_effect = upload
    cli("push", src, "--consume", rc=7)
    assert (src / "a").read_bytes() == b"other"


@pytest.mark.parametrize("failure", ["size", "sha", "checkpoint"])
def test_no_unverified_unlink(cli, store, src, failure):
    def upload(**kw):
        name = kw["path_in_repo"]
        data = store.repos.setdefault(("cn", kw["repo_id"]), {})
        if name == "manifest.json" and name in data and failure == "checkpoint":
            raise HTTP(403)
        store.upload(**kw)
        if name.endswith(".part") and failure != "checkpoint":
            data[name] = b"other" if failure == "sha" else b""

    store.api.upload_file.side_effect = upload
    cli(
        "push", src, "--consume", "--retries", 0, rc=3 if failure == "checkpoint" else 7
    )
    assert len(list(src.iterdir())) == 2


@pytest.mark.parametrize(
    "name",
    [
        "/x",
        "C:/x",
        "../x",
        "x\\y",
        "a//b",
        "CON",
        "PrN.txt",
        "x/AUX",
        "NUL",
        "LPT9",
        "com1.dat",
        "f:ads",
        "a ",
        "b.",
        "a\0b",
        ".MS-RELAY-staging/x",
        "a" * 256,
    ],
)
def test_bad_relpath(cli, pushed, store, tmp_path, name):
    m = store.manifest
    m["files"][0]["relpath"] = name
    store.alter(m)
    dest = tmp_path / "out"
    cli("pull", REPO, dest, rc=8)
    assert not dest.exists()


@pytest.mark.parametrize(
    "names", [["a", "A"], ["a/b", "A/d"], ["x", "x/z"], ["x/y", "x"]]
)
def test_tree_conflicts(names):
    with pytest.raises(RelayError):
        safe_tree(names)


def test_remote_part_path(cli, pushed, store, tmp_path):
    m = store.manifest
    m["parts"][0]["remote_path"] = "data/../manifest.json"
    store.alter(m)
    cli("clean", REPO, "--yes", rc=8)
    cli("pull", REPO, tmp_path, rc=8)
    store.api.delete_repo.assert_not_called()


@pytest.mark.parametrize(
    "name,kind",
    [
        ("../escape", b"0"),
        ("/absolute", b"0"),
        ("C:/drive", b"0"),
        ("extra", b"0"),
        ("a", b"2"),
        ("a", b"1"),
        ("a", b"6"),
        ("a", b"3"),
        ("a", b"4"),
        ("a", b"0"),
    ],
)
def test_tar_slip(cli, src, store, tmp_path, name, kind):
    cli("push", src, "--transfer-id", "demo", "--mode", "pack")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        tar.add(src / "manifest.json", arcname="manifest.json")
        item = tarfile.TarInfo(name)
        item.type = kind
        tar.addfile(item)
    m = store.manifest
    p = m["parts"][0]
    data = archive.getvalue()
    store.data[p["remote_path"]] = data
    p.update(size_bytes=len(data), sha256=digest(data))
    m["total_part_bytes"] = len(data)
    store.alter(m)
    out = tmp_path / "output"
    cli("pull", REPO, out, rc=8)
    assert not (out / "manifest.json").exists() and not (tmp_path / "escape").exists()


def test_secrets(cli, store, src, tmp_path):
    cli("push", src, "--note", TOKEN, rc=8)
    cli("push", src, "--note", quote(TOKEN, safe=""), rc=8)
    cli("push", src, "--note", "https:" + "//user:pw" + "@host", rc=8)
    cli("push", src, "--token", TOKEN, rc=2)
    key = src / "key"
    key.write_text(TOKEN)
    cli("push", src, "--token-file", key, "--endpoint", "cn", rc=8)
    store.api.create_repo.assert_not_called()
