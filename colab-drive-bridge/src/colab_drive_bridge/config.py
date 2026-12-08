"""Configuration and path helpers for colab-drive-bridge."""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class BridgeConfig:
    """Runtime settings for the Colab <-> Google Drive bridge."""

    remote_name: str = "gdrive"
    hub_root: str = "colab_hub"
    rclone_conf: Path | None = None
    colab_config: str | None = None
    exec_timeout: int = 1800

    @classmethod
    def from_env(
        cls,
        remote_name: str | None = None,
        hub_root: str | None = None,
        rclone_conf: str | None = None,
        colab_config: str | None = None,
        exec_timeout: int | None = None,
    ) -> "BridgeConfig":
        r_name = (remote_name or os.environ.get("COLAB_BRIDGE_REMOTE") or "gdrive").rstrip(":")
        h_root = (hub_root or os.environ.get("COLAB_BRIDGE_ROOT") or "colab_hub").strip("/")
        conf_str = rclone_conf or os.environ.get("COLAB_BRIDGE_RCLONE_CONF")
        conf_path = Path(conf_str).expanduser() if conf_str else discover_rclone_conf()
        c_cfg = colab_config if colab_config is not None else os.environ.get("COLAB_CLI_CONFIG")
        if exec_timeout is not None:
            e_timeout = exec_timeout
        else:
            env_to = os.environ.get("COLAB_BRIDGE_EXEC_TIMEOUT")
            e_timeout = int(env_to) if env_to and env_to.isdigit() else 1800
        return cls(
            remote_name=r_name,
            hub_root=h_root,
            rclone_conf=conf_path,
            colab_config=c_cfg or None,
            exec_timeout=e_timeout,
        )

    def resolve_remote(self, path: str = "", default_subdir: str = "") -> str:
        """Resolve a user-supplied Drive path into a full rclone remote spec.

        Rules:
        - If `path` already contains `:` (e.g., `gdrive:my_folder`), return it as-is.
        - If `path` starts with `/`, treat it as relative to Drive root (`gdrive:<path>`).
        - Otherwise, place it under `gdrive:<hub_root>/<default_subdir>/<path>`.
        """
        cleaned = path.strip()
        if ":" in cleaned:
            return cleaned
        if cleaned.startswith("/"):
            return f"{self.remote_name}:{cleaned.lstrip('/')}"
        parts = [p for p in (self.hub_root, default_subdir.strip("/"), cleaned.strip("/")) if p]
        return f"{self.remote_name}:{'/'.join(parts)}"

    def hub_path(self, rel: str = "") -> str:
        """Resolve a path directly under `<remote_name>:<hub_root>/<rel>` (without `files/` prefix).

        If `rel` already contains `:` or starts with `/`, behaves like `resolve_remote(rel)`.
        """
        return self.resolve_remote(rel, default_subdir="")

    def snapshot_dir(self, name: str) -> str:
        safe = name.strip().strip("/")
        return self.resolve_remote(safe, default_subdir="snapshots")


def hub_path(
    rel: str = "",
    *,
    remote_name: str = "gdrive",
    hub_root: str = "colab_hub",
) -> str:
    """Build a canonical `<remote_name>:<hub_root>/<rel>` rclone path shared with colab-ml-runner."""
    cfg = BridgeConfig(
        remote_name=remote_name.rstrip(":"),
        hub_root=hub_root.strip("/"),
    )
    return cfg.hub_path(rel)


def discover_rclone_conf() -> Path | None:
    """Locate the local rclone.conf on Windows, macOS, or Linux."""
    candidates: list[Path] = []
    if env_conf := os.environ.get("RCLONE_CONFIG"):
        candidates.append(Path(env_conf).expanduser())
    if appdata := os.environ.get("APPDATA"):
        candidates.append(Path(appdata) / "rclone" / "rclone.conf")
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        candidates.append(Path(xdg) / "rclone" / "rclone.conf")
    home = Path.home()
    candidates.append(home / ".config" / "rclone" / "rclone.conf")
    candidates.append(home / "rclone.conf")

    for path in candidates:
        if path.is_file():
            return path
    return None


def rclone_conf_has_custom_client_id(conf_path: Path, remote_name: str) -> bool:
    """Return True if `[remote_name]` in rclone.conf defines a non-empty `client_id`."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(conf_path, encoding="utf-8")
    except Exception:
        return False
    if not parser.has_section(remote_name):
        return False
    val = parser.get(remote_name, "client_id", fallback="").strip()
    return bool(val)
