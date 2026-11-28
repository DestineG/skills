"""Unit tests for colab-drive-bridge configuration and CLI."""

from __future__ import annotations

from typer.testing import CliRunner

from colab_drive_bridge.cli import app
from colab_drive_bridge.config import BridgeConfig

runner = CliRunner()


def test_resolve_remote_defaults() -> None:
    cfg = BridgeConfig(remote_name="gdrive", hub_root="colab_hub")
    assert cfg.resolve_remote("models/flux", default_subdir="files") == "gdrive:colab_hub/files/models/flux"
    assert cfg.resolve_remote("", default_subdir="snapshots") == "gdrive:colab_hub/snapshots"
    assert cfg.resolve_remote("/custom/path", default_subdir="files") == "gdrive:custom/path"
    assert cfg.resolve_remote("other:bucket/dir", default_subdir="files") == "other:bucket/dir"


def test_snapshot_dir() -> None:
    cfg = BridgeConfig(remote_name="gdrive", hub_root="colab_hub")
    assert cfg.snapshot_dir("aitoolkit-py312") == "gdrive:colab_hub/snapshots/aitoolkit-py312"


def test_cli_help_commands() -> None:
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    for cmd in ("bootstrap", "push", "pull", "pack", "unpack", "finish", "drive", "watch", "vm-info"):
        assert cmd in res.stdout

    res_drive = runner.invoke(app, ["drive", "--help"])
    assert res_drive.exit_code == 0
    for sub in ("about", "ls", "size", "snapshots", "rm"):
        assert sub in res_drive.stdout
