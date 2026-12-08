"""Unit tests for safety guardrails (B5) and static hygiene checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from colab_drive_bridge.guards import (
    require_sync_confirmation,
    validate_drive_rm_target,
    validate_remote_path_no_traversal,
    validate_snapshot_name,
    validate_tag,
    validate_vm_path,
)
from colab_drive_bridge.results import ExitCode, GuardrailError


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        "/content/drive",
        "/content/drive/",
        "/content/drive/MyDrive/models",
        "//content/drive/MyDrive/ckpt",
        "/content/foo/../bar",
        "/content/work/../../etc/passwd",
        "../secret",
    ],
)
def test_validate_vm_path_rejects_fuse_and_traversal(bad_path: str) -> None:
    with pytest.raises(GuardrailError) as exc_info:
        validate_vm_path(bad_path)
    assert exc_info.value.exit_code == ExitCode.GUARDRAIL


@pytest.mark.parametrize(
    "good_path",
    [
        "/content/output",
        "/content/.venv",
        "/content/driver_logs",
        "/content/models/my 'quoted' $model",
        "/tmp/work",
    ],
)
def test_validate_vm_path_allows_local_ssd(good_path: str) -> None:
    assert validate_vm_path(good_path) == good_path


@pytest.mark.parametrize(
    "raw_path,resolved",
    [
        ("", "gdrive:colab_hub"),
        ("   ", "gdrive:colab_hub"),
        ("/", "gdrive:"),
        ("/colab_hub", "gdrive:colab_hub"),
        ("/colab_hub/", "gdrive:colab_hub/"),
        ("gdrive:", "gdrive:"),
        ("gdrive:/", "gdrive:/"),
        ("gdrive:colab_hub", "gdrive:colab_hub"),
        ("gdrive:colab_hub/", "gdrive:colab_hub/"),
        ("models/../secret", "gdrive:colab_hub/models/../secret"),
        ("/a/../b", "gdrive:a/../b"),
    ],
)
def test_validate_drive_rm_target_blocks_catastrophic_deletes(raw_path: str, resolved: str) -> None:
    with pytest.raises(GuardrailError) as exc_info:
        validate_drive_rm_target(raw_path, resolved, remote_name="gdrive", hub_root="colab_hub")
    assert exc_info.value.exit_code == ExitCode.GUARDRAIL


def test_validate_drive_rm_target_allows_concrete_subpaths() -> None:
    validate_drive_rm_target(
        "outputs/run-01",
        "gdrive:colab_hub/outputs/run-01",
        remote_name="gdrive",
        hub_root="colab_hub",
    )
    validate_drive_rm_target(
        "/MyFolder/old-file.bin",
        "gdrive:MyFolder/old-file.bin",
        remote_name="gdrive",
        hub_root="colab_hub",
    )


def test_validate_remote_path_no_traversal() -> None:
    assert validate_remote_path_no_traversal("models/flux") == "models/flux"
    assert validate_remote_path_no_traversal("gdrive:colab_hub/a/b") == "gdrive:colab_hub/a/b"
    with pytest.raises(GuardrailError):
        validate_remote_path_no_traversal("models/../other")
    with pytest.raises(GuardrailError):
        validate_remote_path_no_traversal("gdrive:colab_hub/../root")


def test_require_sync_confirmation() -> None:
    require_sync_confirmation(sync=False, yes=False)
    require_sync_confirmation(sync=True, yes=True)
    with pytest.raises(GuardrailError) as exc_info:
        require_sync_confirmation(sync=True, yes=False)
    assert exc_info.value.exit_code == ExitCode.GUARDRAIL


def test_validate_tag_and_snapshot_name() -> None:
    assert validate_tag("run-01_a.b") == "run-01_a.b"
    for bad in ("", "..", ".", "a/b", "tag with spaces", "a;rm -rf /"):
        with pytest.raises(GuardrailError):
            validate_tag(bad)

    assert validate_snapshot_name("py312-torch") == "py312-torch"
    for bad in ("", ".", "..", "a/b", "a\\b", "../escape"):
        with pytest.raises(GuardrailError):
            validate_snapshot_name(bad)


def test_static_no_drivemount_in_source() -> None:
    src_dir = Path(__file__).resolve().parent.parent / "src" / "colab_drive_bridge"
    for py_file in src_dir.glob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert "drivemount" not in text, f"Forbidden 'drivemount' reference in {py_file.name}"
