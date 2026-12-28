"""Publication and restoration proofs against an offline pair of datasets."""

import gzip
import io
import json
import tarfile
from types import SimpleNamespace

import pytest
from conftest import (
    AI,
    FIRST,
    HTTP,
    SECOND,
    assert_no_deletion,
    failed_data,
    push_receipt,
)

from ms_relay.config import MIB
from ms_relay.errors import RelayError
from ms_relay.manifest import content_digest, digest, location, receipt
from ms_relay.transfer import upload_stage


def _replace_manifest(store, path, manifest):
    store.alter(manifest)
    entry = receipt(manifest, digest(store.data["manifest.json"]))
    path.write_text(json.dumps(entry), encoding="utf8")


@pytest.mark.parametrize(
    "mode,codec",
    [("raw", "none"), ("pack", "none"), ("pack", "gzip"), ("pack", "zstd")],
)
def test_unrestorable_logical_file_is_never_certified(
    cli, dual_store, src, tmp_path, mode, codec
):
    path = push_receipt(
        cli, dual_store, src, tmp_path, "cn", "--mode", mode, "--compress", codec
    )
    manifest = dual_store.manifest
    # The receipt and every volume checksum still match their bytes.
    manifest["files"][0]["sha256"] = digest(b"wrong")
    _replace_manifest(dual_store, path, manifest)
    saved = path.read_bytes()
    error = cli(
        "replicate", "--from-receipt", path, "--to", "ai", "--receipt-out", path, rc=7
    )
    assert error["message"] == (
        "Raw file hash mismatch" if mode == "raw" else "Tar content mismatch"
    )
    assert saved == path.read_bytes() and AI not in dual_store.repos
    assert all(
        name == "manifest.json"
        for op, name in dual_store.site_events["ai"]
        if op == "upload"
    )


def _pax_archive():
    # Build directly in memory so the test does not depend on Windows MAX_PATH.
    prefix = ("\u76ee" * 83 + "/") * 12
    files = []
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w|", format=tarfile.PAX_FORMAT) as archive:
        for index in range(32):
            name = f"{prefix}{index:03}.bin"
            payload = b"x" * (32769 if index < 31 else 32737)
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
            files.append(
                {
                    "relpath": name,
                    "mode": 0o644,
                    "size_bytes": len(payload),
                    "sha256": digest(payload),
                    "split": False,
                    "part_indices": [0],
                }
            )
    return files, buffer.getvalue()


@pytest.mark.parametrize("excess", [False, True])
def test_compressed_long_cjk_pax_members_obey_decoded_limit(
    cli, dual_store, src, tmp_path, excess
):
    source = push_receipt(
        cli,
        dual_store,
        src,
        tmp_path,
        "cn",
        "--mode",
        "pack",
        "--compress",
        "gzip",
        "--part-size",
        "1MiB",
    )
    files, decoded = _pax_archive()
    assert sum(f["size_bytes"] for f in files) == MIB
    assert len(decoded) > MIB + 4096 * len(files) + 10240
    if excess:
        decoded += bytes(MIB)
    raw = gzip.compress(decoded)
    m = dual_store.manifest
    p = m["parts"][0]
    p.update(
        members=[f["relpath"] for f in files], sha256=digest(raw), size_bytes=len(raw)
    )
    m.update(
        files=files,
        total_files=len(files),
        total_source_bytes=MIB,
        total_part_bytes=len(raw),
    )
    dual_store.data[p["remote_path"]] = raw
    _replace_manifest(dual_store, source, m)
    data = cli(
        "replicate", "--from-receipt", source, "--to", "ai", rc=7 if excess else 0
    )
    if excess:
        assert data["message"] == "Oversized replica payload"
        assert AI not in dual_store.repos
    else:
        assert data["content_sha256"] == content_digest(m)
        assert dual_store.repos[AI][p["remote_path"]] == raw


@pytest.mark.parametrize("file", ["config.toml", "token.txt"])
@pytest.mark.parametrize("blank", [b"\n", b"\xef\xbb\xbf \t\r\n"])
def test_whitespace_only_credentials_do_not_block_text(
    cli, dual_store, src, tmp_path, file, blank
):
    payload = b"line one" + blank + b"line two\n"
    (src / "a").write_bytes(payload)
    path = push_receipt(cli, dual_store, src, tmp_path, "cn")
    home = tmp_path / ".config" / "ms-relay"
    home.mkdir(parents=True, exist_ok=True)
    (home / file).write_bytes(blank)
    cli("replicate", "--from-receipt", path, "--to", "ai")
    assert dual_store.repos[AI][FIRST] == payload


@pytest.mark.parametrize("etag", [None, True, "   ", 'W/"same"'])
def test_post_publication_rehash_detects_same_size_replacement(
    dual_store, original, tmp_path, capsys, etag
):
    api = dual_store.apis["ai"]
    listing = api.list_repo_files.side_effect
    upload = api.upload_file.side_effect
    destination = tmp_path / "mirror.json"

    def no_identity(**kw):
        items = listing(**kw)
        for item in items:
            if item.path == FIRST:
                item.sha256 = None
                item.etag = etag
                item.revision = "master"
        return items

    def swap_on_publication(**kw):
        upload(**kw)
        if (
            kw["path_in_repo"] == "manifest.json"
            and json.loads(kw["path_or_fileobj"])["state"] == "complete"
        ):
            dual_store.repos[AI][FIRST] = b"other"

    api.list_repo_files.side_effect = no_identity
    api.upload_file.side_effect = swap_on_publication
    result = failed_data(
        capsys,
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--receipt-out",
        destination,
        rc=7,
    )
    assert result["rollback"]["error"]["class"] == "GUARDRAIL"
    assert dual_store.repos[AI][FIRST] == b"other"
    assert not destination.exists()
    assert_no_deletion(dual_store)


@pytest.mark.parametrize("path", ["manifest.json", "README.md"])
@pytest.mark.parametrize("reverts", [False, True])
def test_rollback_remembers_replaced_control_and_boilerplate(
    dual_store, original, capsys, path, reverts
):
    api = dual_store.apis["ai"]
    remote = dual_store.repos[AI] = {"README.md": b"template"}
    listing = api.list_repo_files.side_effect
    download = api.download_file.side_effect
    published = False
    seen = []

    def read(**kw):
        nonlocal published
        local = download(**kw)
        if kw["file_path"] == "manifest.json":
            published = json.loads(local.read_bytes())["state"] == "complete"
        return local

    def replace_once(**kw):
        items = listing(**kw)
        for item in items:
            if item.path == path:
                swap = published and (not reverts or "replacement" not in seen)
                item.etag = "replacement" if swap else "initial"
                seen.append(item.etag)
        return items

    api.list_repo_files.side_effect = replace_once
    api.download_file.side_effect = read
    data = failed_data(
        capsys, "replicate", "--from-receipt", original, "--to", "ai", rc=7
    )
    assert "replacement" in seen and seen[0] == "initial"
    assert data["rollback"]["error"]["class"] == "GUARDRAIL"
    assert json.loads(remote["manifest.json"])["state"] == "complete"
    assert_no_deletion(dual_store)


def test_grouped_verification_corruption_permanently_blocks_rollback(
    dual_store, original, capsys
):
    api = dual_store.apis["ai"]
    download = api.download_file.side_effect
    remote = dual_store.repos[AI] = {}

    def fail_once(**kwargs):
        # The last shard has arrived. The next read verifies the target
        # before publication. A later rollback read would succeed.
        if SECOND in remote and kwargs["file_path"] == "manifest.json":
            api.download_file.side_effect = download
            raise BaseExceptionGroup(
                "verification", [KeyboardInterrupt(), RelayError(7, "corruption")]
            )
        return download(**kwargs)

    api.download_file.side_effect = fail_once
    data = failed_data(
        capsys, "replicate", "--from-receipt", original, "--to", "ai", rc=7
    )
    assert data["rollback"]["error"]["class"] == "GUARDRAIL"
    assert set(remote) == {FIRST, SECOND, "manifest.json"}
    assert_no_deletion(dual_store)


def test_dry_run_propagates_listing_not_found(cli, dual_store, original):
    api = dual_store.apis["ai"]
    api.list_repo_files.side_effect = HTTP(404)
    cli("replicate", "--from-receipt", original, "--to", "ai", "--dry-run", rc=5)
    api.get_repo.assert_called_once()
    api.list_repo_files.assert_called_once()
    api.create_repo.assert_not_called()


@pytest.mark.parametrize(
    "contradiction", ["listing", "readback", "reverted", "duplicate"]
)
def test_replaced_checkpoint_never_authorizes_rollback(
    dual_store, original, capsys, contradiction
):
    api = dual_store.apis["ai"]
    upload, listing = api.upload_file.side_effect, api.list_repo_files.side_effect
    remote = dual_store.repos[AI] = {}
    name = "manifest.json"
    complete = previous = None
    observed = []

    def replace_checkpoint(**kw):
        nonlocal previous, complete
        raw = kw["path_or_fileobj"]
        if kw["path_in_repo"] == name and json.loads(raw)["state"] == "complete":
            previous, complete = remote[name], raw
        upload(**kw)
        if complete:
            remote[name] = previous

    def replaced_identity(**kw):
        items = listing(**kw)
        for item in items:
            if item.path != name:
                continue
            item.etag = "checkpoint"
            if complete and (
                not observed or contradiction not in ("reverted", "duplicate")
            ):
                item.etag = "replacement"
                observed.append(item.etag)
                if contradiction == "duplicate":
                    return [*items, item]
                if contradiction == "readback" and len(observed) == 1:
                    # Only the byte read contradicts the completed publication.
                    item.size, item.sha256 = len(complete), digest(complete)
        return items

    api.upload_file.side_effect = replace_checkpoint
    api.list_repo_files.side_effect = replaced_identity
    code = 8 if contradiction == "duplicate" else 7
    data = failed_data(
        capsys, "replicate", "--from-receipt", original, "--to", "ai", rc=code
    )
    assert observed and remote[name] == previous != complete
    assert data["rollback"]["error"]["class"] == "GUARDRAIL"
    assert_no_deletion(dual_store)


def test_hashless_manifest_swapped_during_final_part_read(
    cli, dual_store, original, tmp_path
):
    api = dual_store.apis["ai"]
    listing, download = api.list_repo_files.side_effect, api.download_file.side_effect
    dest = tmp_path / "out"

    def hashless(**kw):
        items = listing(**kw)
        for item in items:
            item.sha256 = None
        return items

    def swap(**kw):
        path = download(**kw)
        remote = dual_store.repos[AI]
        raw = remote["manifest.json"]
        if kw["file_path"] == FIRST and json.loads(raw)["state"] == "complete":
            remote["manifest.json"] = raw.replace(b'"private"', b'"foreign"')
        return path

    api.list_repo_files.side_effect = hashless
    api.download_file.side_effect = swap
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
    assert not dest.exists() and b'"foreign"' in dual_store.repos[AI]["manifest.json"]
    assert_no_deletion(dual_store)


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("case", ["file", "ancestor", "overlap"])
def test_invalid_replica_stage_rejected_before_clients(
    cli, dual_store, original, tmp_path, dry, case
):
    base = tmp_path / "base"
    args = ["--dry-run"] if dry else []
    if case == "overlap":
        stage = upload_stage(
            SimpleNamespace(tmp_dir=base), location("ai", AI[1], "demo", False)
        )
        args.extend(["--namespace", "bob", "--receipt-out", stage / "receipt.json"])
    else:
        base.write_bytes(b"keep")
        if case == "ancestor":
            base = base / "missing"
    cli(
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--tmp-dir",
        base,
        *args,
        rc=8,
    )
    assert not dual_store.calls


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("relative", ["out.json", "missing/out.json"])
def test_receipt_file_ancestor_rejected_before_connections(
    cli, dual_store, original, tmp_path, dry_run, relative
):
    ancestor = tmp_path / "README.md"
    ancestor.write_bytes(b"keep")
    opts = ["--dry-run"] if dry_run else []
    cli(
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--receipt-out",
        ancestor / relative,
        *opts,
        rc=8,
    )
    assert not dual_store.calls and ancestor.read_bytes() == b"keep"


def test_dry_run_checks_stage_derived_from_authenticated_user(
    cli, dual_store, original, tmp_path
):
    stage = upload_stage(
        SimpleNamespace(tmp_dir=tmp_path), location("ai", AI[1], "demo", False)
    )
    cli(
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--dry-run",
        "--receipt-out",
        stage / "out",
        rc=8,
    )
    assert not stage.exists()
    dual_store.apis["ai"].create_repo.assert_not_called()
