"""Unit tests for configuration, rclone.conf inspection, and subprocess env."""

from __future__ import annotations

from pathlib import Path

from colab_drive_bridge import hub_path as top_hub_path
from colab_drive_bridge.config import BridgeConfig, hub_path, rclone_conf_has_custom_client_id
from colab_drive_bridge.runners import build_subprocess_env, colab_cmd_prefix


def test_resolve_remote_defaults() -> None:
    cfg = BridgeConfig(remote_name="gdrive", hub_root="colab_hub")
    assert cfg.resolve_remote("models/flux", default_subdir="files") == "gdrive:colab_hub/files/models/flux"
    assert cfg.resolve_remote("", default_subdir="snapshots") == "gdrive:colab_hub/snapshots"
    assert cfg.resolve_remote("/custom/path", default_subdir="files") == "gdrive:custom/path"
    assert cfg.resolve_remote("other:bucket/dir", default_subdir="files") == "other:bucket/dir"


def test_snapshot_dir() -> None:
    cfg = BridgeConfig(remote_name="gdrive", hub_root="colab_hub")
    assert cfg.snapshot_dir("aitoolkit-py312") == "gdrive:colab_hub/snapshots/aitoolkit-py312"


def test_hub_path_helper_and_method() -> None:
    """P1-3: Unified hub_path() aligns with colab_hub/<rel> without files/ prefix."""
    cfg = BridgeConfig(remote_name="gdrive", hub_root="colab_hub")
    assert cfg.hub_path("ckpt/run-01") == "gdrive:colab_hub/ckpt/run-01"
    assert cfg.hub_path("outputs/run-01/logs") == "gdrive:colab_hub/outputs/run-01/logs"
    assert cfg.hub_path("") == "gdrive:colab_hub"
    assert cfg.hub_path("/raw/drive/path") == "gdrive:raw/drive/path"
    assert cfg.hub_path("other:bucket/dir") == "other:bucket/dir"

    assert hub_path("ckpt/run-01") == "gdrive:colab_hub/ckpt/run-01"
    assert top_hub_path("inputs/ds1", remote_name="myremote:", hub_root="/my_hub/") == "myremote:my_hub/inputs/ds1"


def test_from_env_reads_colab_config_and_timeout(monkeypatch) -> None:
    monkeypatch.setenv("COLAB_BRIDGE_REMOTE", "myremote:")
    monkeypatch.setenv("COLAB_BRIDGE_ROOT", "/my_hub/")
    monkeypatch.setenv("COLAB_CLI_CONFIG", "/tmp/custom-sessions.json")
    monkeypatch.setenv("COLAB_BRIDGE_EXEC_TIMEOUT", "2400")

    cfg = BridgeConfig.from_env()
    assert cfg.remote_name == "myremote"
    assert cfg.hub_root == "my_hub"
    assert cfg.colab_config == "/tmp/custom-sessions.json"
    assert cfg.exec_timeout == 2400


def test_rclone_conf_has_custom_client_id(tmp_path: Path) -> None:
    conf_with = tmp_path / "with_cid.conf"
    conf_with.write_text(
        "[gdrive]\ntype = drive\nclient_id = 12345.apps.googleusercontent.com\nclient_secret = sec\n",
        encoding="utf-8",
    )
    assert rclone_conf_has_custom_client_id(conf_with, "gdrive") is True
    assert rclone_conf_has_custom_client_id(conf_with, "other") is False

    conf_without = tmp_path / "without_cid.conf"
    conf_without.write_text(
        "[gdrive]\ntype = drive\ntoken = {\"refresh_token\":\"secret\"}\n",
        encoding="utf-8",
    )
    assert rclone_conf_has_custom_client_id(conf_without, "gdrive") is False


def test_build_subprocess_env_strips_virtual_env_and_sets_encoding(monkeypatch) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", "/some/nested/.venv")
    monkeypatch.setenv("COLAB_OP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    env = build_subprocess_env({"CUSTOM_KEY": "1"})
    assert "VIRTUAL_ENV" not in env
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["NO_COLOR"] == "1"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert "localhost" in env["NO_PROXY"]
    assert "127.0.0.1" in env["NO_PROXY"]
    assert "::1" in env["NO_PROXY"]
    assert env["CUSTOM_KEY"] == "1"


def test_colab_cmd_prefix_passes_config_and_auth(monkeypatch, tmp_path: Path) -> None:
    fake_colab = tmp_path / "colab.exe"
    fake_colab.write_text("", encoding="utf-8")
    monkeypatch.setenv("COLAB_BIN", str(fake_colab))
    monkeypatch.setenv("COLAB_CLI_CONFIG", "/tmp/iso.json")
    monkeypatch.setenv("COLAB_OP_AUTH", "adc")

    assert colab_cmd_prefix() == [str(fake_colab), "--config", "/tmp/iso.json", "--auth", "adc"]
    assert colab_cmd_prefix("/tmp/override.json") == [
        str(fake_colab),
        "--config",
        "/tmp/override.json",
        "--auth",
        "adc",
    ]
