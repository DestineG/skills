"""Offline checks for content identity and receipt dispatch, before SDK setup."""

import json

import pytest

from ms_relay.config import SITES
from ms_relay.errors import RelayError
from ms_relay.manifest import (
    content_digest,
    location,
    read_locator,
    receipt,
    validate_mirror,
)

STAMP = "2026-12-27T14:50:00+00:00"


@pytest.fixture
def inventory():
    return {
        "source_name": "样本",
        "source_kind": "directory",
        "total_files": 2,
        "total_source_bytes": 10,
        "files": [
            {"relpath": "文.txt", "size_bytes": 7, "mode": 0o644, "sha256": "2" * 64},
            {"relpath": "A/run", "size_bytes": 3, "mode": 0o755, "sha256": "1" * 64},
        ],
    }


def test_content_digest_golden(inventory):
    expected = "5546d9cd459d1bca0f5420de3eeb67932e9b77bfd2355f051b3ff311e564e468"
    assert content_digest(inventory) == expected
    assert inventory["files"][0]["relpath"] == "文.txt"
    inventory["files"].reverse()
    inventory["files"][0].update(split=True, part_indices=[0, 1])
    for site in SITES:
        inventory.update(location(site, "owner/shared", site + "42", True))
        inventory.update(mode="pack", parts=[{}], total_parts=1, completed_at=STAMP)
        assert content_digest(inventory) == expected


@pytest.mark.parametrize(
    "key,value",
    [
        ("source_name", "样本2"),
        ("source_kind", "file"),
        ("total_files", 1),
        ("total_source_bytes", 11),
        ("relpath", "a/run"),
        ("size_bytes", 4),
        ("mode", 0o644),
        ("sha256", "0" * 64),
    ],
)
def test_content_digest_includes_each_identity_field(inventory, key, value):
    before = content_digest(inventory)
    record = inventory if key in inventory else inventory["files"][1]
    record[key] = value
    assert content_digest(inventory) != before


@pytest.fixture
def mirror_receipt(inventory):
    totals = {"total_files": 2, "total_source_bytes": 10}
    entries = {}
    for site in SITES:
        loc = location(site, "owner/shared", site + "42", True)
        m = dict(loc, mode="raw", total_parts=2, completed_at=STAMP, **totals)
        entries[site] = receipt(m, "a" * 64)
    return dict(
        schema_version=2,
        content_sha256=content_digest(inventory),
        source_name=inventory["source_name"],
        source_kind=inventory["source_kind"],
        replicated_at="2026-12-27T14:50:00Z",
        endpoints=entries,
        **totals,
    )


def test_v2_accepts_one_or_two_sites(mirror_receipt, tmp_path):
    path = tmp_path / "receipt.json"
    for count in (2, 1):
        path.write_text(json.dumps(mirror_receipt))
        assert read_locator(path) == (None, mirror_receipt)
        assert len(mirror_receipt["endpoints"]) == count
        mirror_receipt["endpoints"].popitem()


@pytest.mark.parametrize(
    "key,value",
    [
        ("extra", 1),
        ("source_name", "../source"),
        ("source_name", "a/b"),
        ("source_kind", "tree"),
        ("source_kind", "file"),
        ("total_files", 2.0),
        ("total_source_bytes", 10.0),
        ("replicated_at", "2026-12-27T14:50:00+01:00"),
        ("replicated_at", "2026-12-27T14:50:00"),
        ("replicated_at", "invalid"),
        ("content_sha256", "A" * 64),
        ("content_sha256", "0" * 63),
        ("endpoints", {}),
        ("endpoints", []),
        ("endpoints", {"unknown": {}}),
        ("endpoints", {"ai": None}),
    ],
)
def test_strict_mirror_fields(mirror_receipt, key, value):
    mirror_receipt[key] = value
    with pytest.raises(RelayError) as caught:
        validate_mirror(mirror_receipt)
    assert caught.value.exit_code == 8


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"endpoint": SITES["cn"]}, 8),
        ({"site": "cn", "endpoint": SITES["cn"]}, 8),
        ({"total_files": 1}, 8),
        ({"total_source_bytes": 9}, 8),
        ({"schema_version": True}, 7),
        ({"schema_version": 2}, 7),
        ({"remote_prefix": "relays/cn42/"}, 8),
        ({"manifest_path": "manifest.json"}, 8),
        ({"manifest_sha256": None}, 8),
        ({"completed_at": None}, 8),
        ({"state": "in_progress"}, 8),
    ],
)
def test_unused_endpoint_validated_before_config(
    cli, dual_store, tmp_path, mirror_receipt, changes, code
):
    mirror_receipt["endpoints"]["ai"].update(changes)
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(mirror_receipt))
    cli(
        "status",
        "--from-receipt",
        path,
        "--endpoint",
        "cn",
        "--config",
        tmp_path / "nonexistent",
        rc=code,
    )
    assert not dual_store.calls


@pytest.mark.parametrize("version", [True, False, 1.0, 2.0, 3, "2", None])
def test_unsupported_version_rejected_locally(mirror_receipt, tmp_path, version):
    path = tmp_path / "receipt.json"
    for obj in (mirror_receipt["endpoints"]["cn"], mirror_receipt):
        path.write_text(json.dumps(dict(obj, schema_version=version)))
        with pytest.raises(RelayError) as caught:
            read_locator(path)
        assert caught.value.exit_code == 7


def test_mirror_cannot_resume_push(cli, dual_store, src, tmp_path, mirror_receipt):
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(mirror_receipt))
    cli("push", src, "--resume-from", path, "--config", tmp_path / "nonexistent", rc=8)
    assert not dual_store.calls
