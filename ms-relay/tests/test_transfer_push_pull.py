import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import HTTP, REPO
from ms_relay.config import MIB
from ms_relay.manifest import auto_mode, digest


@pytest.mark.parametrize(
    "count,small,depth,expected",
    [(20, 10, 3, "raw"), (21, 10, 3, "pack"), (20, 11, 3, "pack"), (1, 0, 4, "pack")],
)
def test_auto(count, small, depth, expected):
    files = [
        dict(relpath="d/" * depth + str(i), size_bytes=MIB - (i < small))
        for i in range(count)
    ]
    assert auto_mode("directory", files) == expected
    assert auto_mode("file", files) == "raw"


@pytest.mark.parametrize(
    "mode,compression", [("raw", "none"), ("pack", "none"), ("pack", "gzip")]
)
def test_roundtrip(cli, src, store, tmp_path, mode, compression):
    (src / "空").write_bytes(b"")
    (src / "nested").mkdir()
    (src / "nested" / "数据").write_bytes(b"xyz")
    receipt = tmp_path / "receipt.json"
    cli(
        "push",
        src,
        "--mode",
        mode,
        "--compress",
        compression,
        "--transfer-id",
        "demo",
        "--receipt-out",
        receipt,
    )
    assert store.manifest["state"] == "complete"
    assert all(
        n == "manifest.json" or n.startswith("data/parts/00000") for n in store.data
    )
    assert cli("status", "--from-receipt", receipt)["missing_parts"] == []
    dest = tmp_path / "out"
    cli("pull", dest, "--from-receipt", receipt)
    assert cli("pull", REPO, dest)["skipped"] == 4
    assert not (dest / ".ms-relay-staging").exists()
    for file in src.rglob("*"):
        if file.is_file():
            assert (dest / file.relative_to(src)).read_bytes() == file.read_bytes()
    assert len(store.dirs) == len(set(store.dirs))
    store.api.delete_files.assert_not_called()
    store.api.delete_repo.assert_not_called()
    store.alter(dict(store.manifest, note="tamper"))
    cli("clean", "--from-receipt", receipt, "--yes", rc=8)


def test_sliced_consume_checkpoint(cli, store, tmp_path):
    src = tmp_path / "blob"
    data = b"a" * MIB + b"b" * MIB + b"c"
    src.write_bytes(data)
    seen = []

    def upload(**kw):
        assert src.exists()
        if kw["path_in_repo"] == "manifest.json":
            m = json.loads(kw["path_or_fileobj"])
            seen.append(m["state"])
            assert (m["state"] == "complete") == all(
                p["state"] == "uploaded" for p in m["parts"]
            )
        store.upload(**kw)

    store.api.upload_file.side_effect = upload
    cli("push", src, "--transfer-id", "demo", "--part-size", "1MiB", "--consume")
    assert not src.exists() and seen == ["in_progress"] * 3 + ["complete"]
    assert set(store.data) == {
        "manifest.json",
        *(f"data/parts/{i:06}.part" for i in range(3)),
    }
    dest = tmp_path / "dest"
    barrier = threading.Barrier(3, timeout=5)

    def download(**kw):
        if kw["file_path"] != "manifest.json":
            assert kw["expected_sha256"] and kw["file_size"] > 0
            barrier.wait()
        return store.download(**kw)

    store.api.download_file.side_effect = download
    cli("pull", REPO, dest, "--workers", 3)
    assert (dest / "blob").read_bytes() == data


@pytest.mark.parametrize("missing", [True, False])
def test_consume_resume(cli, store, src, tmp_path, missing):
    args = ["push", src, "--transfer-id", "demo", "--consume"]
    store.fail = "data/parts/000001.part"
    cli(*args, rc=3)
    assert not (src / "a").exists() and (src / "manifest.json").exists()
    assert store.manifest["state"] == "in_progress"
    cli("pull", REPO, tmp_path / "out", rc=7)
    assert cli("pull", REPO, tmp_path / "out", "--allow-incomplete")["restored"] == 1
    store.fail = None
    if missing:
        (src / "manifest.json").unlink()
    cli(*args, rc=7 if missing else 0)
    assert store.events.count(("upload", "data/parts/000000.part")) == 1
    if not missing:
        assert not any(src.iterdir()) and store.manifest["state"] == "complete"


def test_one_volume(cli, store, src, tmp_path):
    folder = tmp_path / "parts"
    for n in range(3):
        (src / str(n)).write_bytes(b"x" * MIB)

    def upload(**kw):
        if kw["path_in_repo"] != "manifest.json":
            part = kw["path_or_fileobj"]
            assert {p for p in folder.rglob("*") if p.is_file()} == {
                part,
                part.parent / ".active.lock",
            }
        store.upload(**kw)

    store.api.upload_file.side_effect = upload
    store.fail = "data/parts/000002.tar.gz"
    cli(
        "push",
        src,
        "--tmp-dir",
        folder,
        "--part-size",
        "1MiB",
        "--mode",
        "pack",
        "--compress",
        "gzip",
        rc=3,
    )
    remaining = [p for p in folder.rglob("*") if p.is_file()]
    assert len(remaining) == 1 and remaining[0].name == ".active.lock"
    assert remaining[0].stat().st_size == 0


@pytest.mark.parametrize("other,rc", [("shareB", 0), ("shareA", 8)])
def test_concurrent_push(cli, store, tmp_path, src, other, rc):
    # Pause the first writer inside upload, while the live part is on disk.
    child = """
import sys
from unittest.mock import patch
from conftest import Store, main
store = Store()
with patch('modelscope_hub.api.HubApi', return_value=store.api):
    code = main(sys.argv[1:])
if code:
    store.api.create_repo.assert_not_called()
else:
    assert store.data['relays/demo/data/parts/000000.part'] == b'other'
sys.exit(code)
"""
    base = tmp_path / "shared"
    second = tmp_path / "second"
    second.write_bytes(b"other")
    args = ["--transfer-id", "demo", "--tmp-dir", str(base), "--resume"]
    results = []

    def upload(**kw):
        if kw["path_in_repo"].endswith("000000.part"):
            active = kw["path_or_fileobj"]
            assert active.read_bytes() == b"alpha"
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    child,
                    "push",
                    str(second),
                    "--repo",
                    f"alice/{other}",
                    *args,
                    "--json",
                ],
                cwd=Path(__file__).parent,
                capture_output=True,
                timeout=30,
                check=False,
            )
            results.append(result)
            assert active.read_bytes() == b"alpha"
        store.upload(**kw)

    store.api.upload_file.side_effect = upload
    cli("push", src, "--repo", "alice/shareA", *args)
    assert len(results) == 1
    result = results[0]
    assert result.returncode == rc, (result.stdout, result.stderr)
    if rc:
        assert json.loads(result.stdout)["error"]["class"] == "GUARDRAIL"
    assert store.data["relays/demo/data/parts/000000.part"] == b"alpha"
    assert not list(base.rglob("*.part"))
    assert len(list(base.rglob(".active.lock"))) == (1 if rc else 2)


def test_push_cleanup_rejects_replaced_volume(cli, store, tmp_path, src):
    replacement = tmp_path / "other"
    replacement.write_bytes(b"foreign")
    replaced = []

    def upload(**kw):
        store.upload(**kw)
        if kw["path_in_repo"].endswith("000000.part"):
            active = kw["path_or_fileobj"]
            replacement.replace(active)
            replaced.append(active)

    store.api.upload_file.side_effect = upload
    cli("push", src, "--transfer-id", "demo", rc=8)
    assert replaced[0].read_bytes() == b"foreign"


def test_disk_space(cli, store, src, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "shutil.disk_usage", lambda folder: SimpleNamespace(free=64 * MIB)
    )
    cli("push", src, "--mode", "pack", "--consume", rc=8)
    assert len(list(src.iterdir())) == 2 and set(store.data) == {"manifest.json"}


def test_pull_retry_staging(cli, store, pushed, tmp_path):
    name = "data/parts/000001.part"
    good = store.data[name]
    store.data[name] = b"x" * len(good)
    args = ("pull", REPO, tmp_path / "out", "--workers", 1)
    cli(*args, "--retries", 1, rc=7)
    assert (
        store.events.count(("download", name)) == 2
        and not (tmp_path / "out/a").exists()
    )
    store.data[name] = good
    cli(*args)
    assert store.events.count(("download", "data/parts/000000.part")) == 1


@pytest.mark.parametrize("status,code", [(403, 3), (404, 5), (503, 6)])
def test_retry_policy(cli, store, pushed, tmp_path, status, code):
    def download(**kw):
        if kw["file_path"] != "manifest.json":
            raise HTTP(status)
        return store.download(**kw)

    store.api.download_file.side_effect = download
    before = store.api.download_file.call_count
    cli("pull", REPO, tmp_path / "out", "--retries", "1", "--workers", 1, rc=code)
    log = store.api.download_file.call_args_list[before:]
    assert sum(c.kwargs["file_path"].endswith("000000.part") for c in log) == (
        2 if status == 503 else 1
    )


def test_resume_no_overwrite(cli, store, src, pushed, tmp_path):
    cli("push", src, "--transfer-id", "demo", "--no-resume", rc=8)
    out = tmp_path / "out"
    out.mkdir()
    (out / "manifest.json").write_bytes(b"prior")
    cli("pull", REPO, out, rc=8)
    assert not (out / "a").exists()
    cli("pull", REPO, out, "--overwrite", "--clean", "--yes")
    assert not store.data and (out / "manifest.json").read_bytes() == b"user payload"


def test_shared_ls(cli, store, src):
    cli("push", src, "--repo", "alice/data", "--transfer-id", "demo")
    assert cli("ls", "--repo", "alice/data")["transfers"][0]["state"] == "complete"
    assert cli("status", "alice/data", "--transfer-id", "demo")["total_parts"] == 2


def test_pack_resume_auto_after_consume(cli, store, src, tmp_path):
    for i in range(10):
        (src / f"tiny{i}").write_bytes(b"x" * 100000)
    (src / "z").write_bytes(b"z" * 100000)
    args = [
        "push",
        src,
        "--transfer-id",
        "demo",
        "--part-size",
        "1MiB",
        "--consume",
        "--compress",
        "gzip",
    ]
    store.fail = "data/parts/000001.tar.gz"
    cli(*args, rc=3)
    assert store.manifest["mode"] == "pack" and len(list(src.iterdir())) == 1
    store.fail = None
    cli(*args)
    assert not list(src.iterdir())
    assert cli("pull", REPO, tmp_path / "dest")["restored"] == 13


def test_incompatible_manifest(cli, store, pushed, tmp_path):
    m = store.manifest
    store.alter(dict(m, schema_version=2))
    cli("status", REPO, rc=7)
    store.alter(dict(m, state="in_progress", completed_at=None))
    cli("pull", REPO, tmp_path, rc=7)
    m["parts"][0]["sha256"] = "invalid"
    store.alter(m)
    cli("clean", REPO, "--yes", rc=7)
    store.api.delete_repo.assert_not_called()


def test_staging_version(cli, store, pushed, tmp_path):
    target = tmp_path / "dest"
    cli("pull", REPO, target, "--keep-staging")
    stage = (
        target
        / ".ms-relay-staging"
        / ("staging-" + digest(b"demo")[:16])
        / pushed["manifest_sha256"][:12]
    )
    assert len(list(stage.iterdir())) == 2
    store.alter(dict(store.manifest, note="next version"))
    (target / "a").unlink()
    cli("pull", REPO, target)
    assert (
        stage.is_dir()
        and store.events.count(("download", "data/parts/000000.part")) == 2
    )


def test_zstd(cli, store, src, tmp_path):
    from ms_relay.packer import zstd_backend

    args = [
        "push",
        src,
        "--transfer-id",
        "demo",
        "--mode",
        "pack",
        "--compress",
        "zstd",
    ]
    if not zstd_backend():
        cli(*args, rc=2)
        store.api.create_repo.assert_not_called()
    else:
        cli(*args)
        assert cli("pull", REPO, tmp_path / "out")["restored"] == 2


def test_large_pack_raw_fallback(cli, src, store, tmp_path):
    (src / "big").write_bytes(b"x" * (MIB + 13))
    cli("push", src, "--transfer-id", "demo", "--part-size", "1MiB", "--mode", "pack")
    assert [p["kind"] for p in store.manifest["parts"]] == [
        "tar_volume",
        "raw_slice",
        "raw_slice",
        "tar_volume",
    ]
    assert cli("pull", REPO, tmp_path / "out")["restored"] == 3
