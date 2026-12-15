"""Configuration and path helpers for colab-drive-bridge."""

from __future__ import annotations

import configparser
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from colab_drive_bridge.results import BridgeError, ExitCode

VALID_BACKENDS: tuple[str, ...] = ("rclone", "drive-api")


def validate_backend(value: str | None) -> str:
    """Normalize and validate VM transfer backend (`rclone` or `drive-api`)."""
    raw = (value or os.environ.get("COLAB_BRIDGE_BACKEND") or "rclone").strip().lower()
    if raw not in VALID_BACKENDS:
        raise BridgeError(
            f"Invalid backend {raw!r}; expected one of {', '.join(VALID_BACKENDS)}.",
            error_class="USAGE",
            exit_code=ExitCode.USAGE,
            retryable=False,
        )
    return raw


@dataclass(frozen=True)
class BridgeConfig:
    """Runtime settings for the Colab <-> Google Drive bridge."""

    remote_name: str = "gdrive"
    hub_root: str = "colab_hub"
    rclone_conf: Path | None = None
    colab_config: str | None = None
    exec_timeout: int = 1800
    backend: str = "rclone"

    @classmethod
    def from_env(
        cls,
        remote_name: str | None = None,
        hub_root: str | None = None,
        rclone_conf: str | None = None,
        colab_config: str | None = None,
        exec_timeout: int | None = None,
        backend: str | None = None,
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
        eff_backend = validate_backend(backend)
        return cls(
            remote_name=r_name,
            hub_root=h_root,
            rclone_conf=conf_path,
            colab_config=c_cfg or None,
            exec_timeout=e_timeout,
            backend=eff_backend,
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


def extract_drive_oauth_from_rclone_conf(conf_path: Path, remote_name: str) -> dict[str, Any]:
    """Extract Google Drive OAuth2 credentials from `[remote_name]` in local `rclone.conf`.

    Returned payload is meant to be uploaded to `/tmp/cdb/drive_oauth.json` (`0600`) on the VM
    and NEVER printed to logs or embedded in `colab exec` commands.
    """
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(conf_path, encoding="utf-8")
    except Exception as exc:
        raise BridgeError(
            f"Failed to parse local rclone.conf ({conf_path}): {exc}",
            error_class="AUTH",
            exit_code=ExitCode.AUTH,
            retryable=False,
        ) from exc

    if not parser.has_section(remote_name):
        raise BridgeError(
            f"Remote section '[{remote_name}]' not found in {conf_path}.",
            error_class="AUTH",
            exit_code=ExitCode.AUTH,
            retryable=False,
        )

    client_id = parser.get(remote_name, "client_id", fallback="").strip()
    client_secret = parser.get(remote_name, "client_secret", fallback="").strip()
    root_folder_id = parser.get(remote_name, "root_folder_id", fallback="").strip()
    raw_token = parser.get(remote_name, "token", fallback="").strip()

    if not raw_token:
        raise BridgeError(
            f"Remote '[{remote_name}]' in {conf_path} has no OAuth token field.",
            error_class="AUTH",
            exit_code=ExitCode.AUTH,
            retryable=False,
        )
    try:
        token_obj = json.loads(raw_token)
    except json.JSONDecodeError as exc:
        raise BridgeError(
            f"Remote '[{remote_name}]' token in {conf_path} is not valid JSON.",
            error_class="AUTH",
            exit_code=ExitCode.AUTH,
            retryable=False,
        ) from exc
    if not isinstance(token_obj, dict):
        raise BridgeError(
            f"Remote '[{remote_name}]' token in {conf_path} must be a JSON object.",
            error_class="AUTH",
            exit_code=ExitCode.AUTH,
            retryable=False,
        )

    refresh_token = str(token_obj.get("refresh_token") or "").strip()
    if not refresh_token:
        raise BridgeError(
            f"Remote '[{remote_name}]' token in {conf_path} is missing 'refresh_token'. "
            "Re-authenticate with `rclone config reconnect`.",
            error_class="AUTH",
            exit_code=ExitCode.AUTH,
            retryable=False,
        )
    if not client_id or not client_secret:
        raise BridgeError(
            f"Remote '[{remote_name}]' in {conf_path} is missing 'client_id' or 'client_secret'. "
            "The 'drive-api' backend requires a Google OAuth client_id and client_secret in rclone.conf.",
            error_class="AUTH",
            exit_code=ExitCode.AUTH,
            retryable=False,
        )

    payload: dict[str, Any] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    if root_folder_id:
        payload["root_folder_id"] = root_folder_id
    return payload
