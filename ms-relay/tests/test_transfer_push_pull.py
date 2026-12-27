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
        {"relpath": "d/" * depth + str(i), "size_bytes": MIB - (i < small)}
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
    staged = [p for p in (dest / ".ms-relay-staging").rglob("*") if p.is_file()]
    assert len(staged) == 1 and staged[0].name == ".active.lock"
    assert staged[0].stat().st_size == 0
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
from conftest import Store, main, TOKEN
import os
os.environ["MODELSCOPE_API_TOKEN_CN"] = TOKEN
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
    args = ["--transfer-id", "demo", "--tmp-dir", str(base)]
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
    base = target / ".ms-relay-staging" / ("staging-" + digest(b"demo")[:16])
    stage = next(base.rglob("000000")).parent
    assert {p.name for p in stage.iterdir()} == {"000000", "000001", ".active.lock"}
    store.alter(dict(store.manifest, note="next version"))
    (target / "a").unlink()
    cli("pull", REPO, target)
    assert (
        (stage / "000000").exists()
        and len(list(base.rglob(".active.lock"))) == 2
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


@pytest.mark.parametrize("hook", ["cancel", "close"])
def test_pull_stall_watchdog_retries_and_succeeds(
    cli, store, pushed, tmp_path, monkeypatch, hook
):
    from ms_relay import transfer
    from ms_relay.hub import Hub

    stopped = threading.Event()
    log = []
    before = set(threading.enumerate())
    old_rmtree = transfer.shutil.rmtree
    first = []

    def cleanup(folder, *args, **kwargs):
        if first and Path(folder) == first[0]:
            log.append("cleanup")
        return old_rmtree(folder, *args, **kwargs)

    def cancel(self):
        if hook == "close" and threading.current_thread() is threading.main_thread():
            log.append("close")
            return
        log.append("cancel")
        stopped.set()

    monkeypatch.setattr(Hub, hook, cancel, raising=False)
    monkeypatch.setattr(transfer.shutil, "rmtree", cleanup)

    def download(**kw):
        if kw["file_path"] == "data/parts/000000.part":
            if not first:
                first.append(Path(kw["local_dir"]))
                assert stopped.wait(3)
                log.append("exit")
                raise ConnectionError("closed")
            log.append("retry")
        return store.download(**kw)

    store.api.download_file.side_effect = download
    out = tmp_path / "out"
    res = cli(
        "pull", REPO, out, "--workers", 1, "--retries", 1, "--stall-timeout", 0.15
    )
    assert res["restored"] == 2
    expected = ["cancel", "exit", "cleanup", "retry"]
    if hook == "close":
        # The successful retry reuses the client. The command still owns it.
        expected.append("close")
    assert log == expected
    assert not set(threading.enumerate()) - before
    assert (out / "a").read_bytes() == b"alpha"


def test_pull_stall_watchdog_exhausted_returns_transient(
    cli, store, pushed, tmp_path, monkeypatch
):
    from ms_relay.hub import Hub

    attempts = []
    monkeypatch.setattr(Hub, "cancel", lambda self: attempts[-1].set(), raising=False)

    def download(**kw):
        if kw["file_path"] == "data/parts/000000.part":
            stopped = threading.Event()
            attempts.append(stopped)
            assert stopped.wait(3)
            raise OSError("cancelled")
        return store.download(**kw)

    store.api.download_file.side_effect = download
    cli(
        "pull",
        REPO,
        tmp_path / "out",
        "--workers",
        1,
        "--retries",
        1,
        "--stall-timeout",
        0.15,
        rc=6,
    )
    assert len(attempts) == 2 and all(e.is_set() for e in attempts)


def test_pull_stall_watchdog_resets_on_byte_progress(
    cli, store, pushed, tmp_path, monkeypatch
):
    from ms_relay.hub import Hub

    cancelled = threading.Event()
    monkeypatch.setattr(Hub, "cancel", lambda self: cancelled.set(), raising=False)

    def download(**kw):
        if kw["file_path"] == "data/parts/000000.part":
            partial = Path(kw["local_dir"]) / (kw["file_path"] + ".incomplete")
            partial.parent.mkdir(parents=True)
            for _ in range(5):
                with partial.open("ab") as fh:
                    fh.write(b"x")
                assert not cancelled.wait(0.07)
        return store.download(**kw)

    store.api.download_file.side_effect = download
    out = tmp_path / "out"
    res = cli(
        "pull",
        REPO,
        out,
        "--workers",
        "1",
        "--retries",
        "0",
        "--stall-timeout",
        "0.25",
    )
    assert res["restored"] == 2
    assert (out / "a").read_bytes() == b"alpha"


def test_pull_merge_new_files_and_conflict_guard(cli, store, pushed, tmp_path):
    out = tmp_path / "merged"
    out.mkdir()
    (out / "batch1_existing.h5").write_bytes(b"year-2000")
    assert "--merge" in cli("pull", REPO, out, rc=8)["message"]
    assert not (out / "a").exists()
    (out / "manifest.json").write_bytes(b"user payload")

    # Merging non-conflicting files into an existing non-empty directory succeeds.
    res = cli("pull", REPO, out, "--merge")
    assert res["restored"] == res["skipped"] == 1
    assert (out / "batch1_existing.h5").read_bytes() == b"year-2000"
    assert (out / "a").read_bytes() == b"alpha"
    assert "--merge" in cli("pull", REPO, out, rc=8)["message"]

    # Conflict on existing file with different content is rejected under --merge without --overwrite.
    (out / "a").write_bytes(b"conflicting")
    cli("pull", REPO, out, "--merge", rc=8)
    assert (out / "a").read_bytes() == b"conflicting"
    assert (out / "batch1_existing.h5").read_bytes() == b"year-2000"

    # Explicit --overwrite resolves the conflict while preserving unrelated existing files.
    res2 = cli("pull", REPO, out, "--merge", "--overwrite")
    assert res2["restored"] == 1
    assert res2["skipped"] == 1
    assert (out / "a").read_bytes() == b"alpha"
    assert (out / "batch1_existing.h5").read_bytes() == b"year-2000"


def test_nested_merge_and_idempotent_repull(cli, store, tmp_path, src):
    (src / "batch").mkdir()
    (src / "batch" / "image").write_bytes(b"image")
    cli("push", src, "--transfer-id", "demo")
    dest = tmp_path / "dest"
    extra = dest / "batch" / "unrelated"
    extra.mkdir(parents=True)
    assert "--merge" in cli("pull", REPO, dest, rc=8)["message"]
    assert not any(
        name.endswith(".part") for op, name in store.events if op == "download"
    )
    assert cli("pull", REPO, dest, "--merge")["restored"] == 3
    (extra / "other").touch()
    assert "--merge" in cli("pull", REPO, dest, rc=8)["message"]
    (extra / "other").unlink()
    extra.rmdir()
    assert cli("pull", REPO, dest)["skipped"] == 3


@pytest.mark.parametrize("same", [True, False])
def test_concurrent_pull(cli, store, pushed, tmp_path, same):
    # Run a second interpreter against the same manifest while a part is live.
    child = """
import json, sys
from unittest.mock import patch
from conftest import Store, main, TOKEN
import os
os.environ["MODELSCOPE_API_TOKEN_CN"] = TOKEN
store = Store()
store.data = {k: bytes.fromhex(v) for k, v in json.load(sys.stdin).items()}
with patch("modelscope_hub.api.HubApi", return_value=store.api):
    sys.exit(main(sys.argv[1:]))
"""
    base = tmp_path / "shared"
    dest = tmp_path / "first"
    second = dest if same else tmp_path / "second"
    options = ["--tmp-dir", str(base), "--workers", "1"]
    procs = []

    def download(**kw):
        path = store.download(**kw)
        if kw["file_path"].endswith("000000.part"):
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    child,
                    "pull",
                    REPO,
                    str(second),
                    *options,
                    "--json",
                ],
                cwd=Path(__file__).parent,
                input=json.dumps({k: v.hex() for k, v in store.data.items()}),
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            procs.append(result)
            assert path.read_bytes() == b"alpha"
        return path

    store.api.download_file.side_effect = download
    cli("pull", REPO, dest, *options)
    assert len(procs) == 1
    assert procs[0].returncode == (8 if same else 0), procs[0].stderr
    if same:
        assert "lock" in json.loads(procs[0].stdout)["error"]["message"]
    assert (second / "a").read_bytes() == (dest / "a").read_bytes() == b"alpha"
    assert len(list(base.rglob(".active.lock"))) == (1 if same else 2)


def test_pull_staging_replacement_is_preserved(
    cli, store, pushed, tmp_path, monkeypatch
):
    from ms_relay import transfer

    restore = transfer.restore
    replaced = []

    def swap(root, parts, records, paths, *args):
        restore(root, parts, records, paths, *args)
        foreign = tmp_path / "foreign"
        foreign.write_bytes(b"other")
        foreign.replace(paths[0])
        replaced.append(paths[0])

    monkeypatch.setattr(transfer, "restore", swap)
    cli("pull", REPO, tmp_path / "out", rc=8)
    assert replaced[0].read_bytes() == b"other"
