"""Configuration loading, colab binary discovery, and duration parsing."""

from __future__ import annotations

import math
import os
import re
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from colab_operator.errors import ErrorClass, OperatorError

VALID_AUTH_MODES = frozenset({"oauth2", "adc"})

_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([smhd]?)", re.IGNORECASE)


@dataclass(frozen=True)
class OperatorConfig:
    """Resolved runtime configuration for colab-operator."""

    proxy: str | None = None
    colab_bin: str = "colab"
    colab_config: str | None = None
    auth: str | None = None


def default_config_path(home: Path | None = None) -> Path:
    """Return default config file path: %USERPROFILE%\\.config\\colab-operator\\config.toml."""
    base = home if home is not None else Path.home()
    return base / ".config" / "colab-operator" / "config.toml"


def _strip_venv_from_path(path_value: str, venv_dir: str | None) -> str:
    """Remove active virtualenv bin/Scripts entries from PATH so colab discovery is venv-independent."""
    if not path_value or not venv_dir:
        return path_value
    venv_norm = os.path.normcase(os.path.abspath(venv_dir))
    kept: list[str] = []
    for entry in path_value.split(os.pathsep):
        if not entry:
            continue
        entry_norm = os.path.normcase(os.path.abspath(entry))
        if entry_norm == venv_norm or entry_norm.startswith(venv_norm + os.sep):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def resolve_colab_bin(
    override: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> str:
    """Resolve the `colab` binary path independently of the current Python venv PATH.

    Precedence (per architecture spec §2):
    1. Explicit override (--colab-bin or config.toml colab_bin)
    2. COLAB_BIN environment variable
    3. %USERPROFILE%\\.local\\bin\\colab.exe (or ~/.local/bin/colab)
    4. System PATH excluding active VIRTUAL_ENV directories
    """
    env_map = env if env is not None else os.environ

    if override and override.strip():
        return override.strip()

    env_bin = env_map.get("COLAB_BIN", "").strip()
    if env_bin:
        return env_bin

    base_home = home if home is not None else Path.home()
    local_bin_dir = base_home / ".local" / "bin"
    for candidate_name in ("colab.exe", "colab"):
        candidate = local_bin_dir / candidate_name
        if candidate.is_file():
            return str(candidate)

    raw_path = env_map.get("PATH", "")
    filtered_path = _strip_venv_from_path(raw_path, env_map.get("VIRTUAL_ENV"))
    found = shutil.which("colab", path=filtered_path)
    if found:
        return found

    return "colab"


def _read_toml_config(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except Exception as exc:
        raise OperatorError(
            ErrorClass.USAGE,
            f"Failed to parse config file {path}: {exc}",
        ) from exc

    result: dict[str, str] = {}
    for key in ("proxy", "colab_bin", "colab_config", "auth"):
        val = data.get(key)
        if val is not None and str(val).strip():
            result[key] = str(val).strip()
    return result


def load_config(
    *,
    proxy: str | None = None,
    colab_bin: str | None = None,
    colab_config: str | None = None,
    auth: str | None = None,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> OperatorConfig:
    """Load configuration with precedence: CLI args > env vars > config.toml."""
    env_map = env if env is not None else os.environ
    cfg_path = config_path if config_path is not None else default_config_path(home=home)
    file_cfg = _read_toml_config(cfg_path)

    resolved_proxy = (
        (proxy.strip() if proxy else None)
        or (env_map.get("COLAB_OP_PROXY", "").strip() or None)
        or file_cfg.get("proxy")
    )

    resolved_colab_config = (
        (colab_config.strip() if colab_config else None)
        or (env_map.get("COLAB_CLI_CONFIG", "").strip() or None)
        or (env_map.get("COLAB_OP_CONFIG", "").strip() or None)
        or file_cfg.get("colab_config")
    )

    resolved_auth = (
        (auth.strip().lower() if auth else None)
        or (env_map.get("COLAB_OP_AUTH", "").strip().lower() or None)
        or (file_cfg.get("auth", "").lower() or None)
    )
    if resolved_auth is not None and resolved_auth not in VALID_AUTH_MODES:
        raise OperatorError(
            ErrorClass.USAGE,
            f"Invalid auth mode '{resolved_auth}'. Expected one of: {', '.join(sorted(VALID_AUTH_MODES))}",
        )

    bin_override = (colab_bin.strip() if colab_bin else None) or file_cfg.get("colab_bin")
    # Note: env COLAB_BIN takes precedence over config.toml colab_bin, while CLI arg takes precedence over both.
    if colab_bin and colab_bin.strip():
        resolved_bin = resolve_colab_bin(colab_bin.strip(), env=env_map, home=home)
    elif env_map.get("COLAB_BIN", "").strip():
        resolved_bin = resolve_colab_bin(None, env=env_map, home=home)
    else:
        resolved_bin = resolve_colab_bin(bin_override, env=env_map, home=home)

    return OperatorConfig(
        proxy=resolved_proxy,
        colab_bin=resolved_bin,
        colab_config=resolved_colab_config,
        auth=resolved_auth,
    )


def parse_duration(value: str | int | float) -> float:
    """Parse a duration string such as '4h', '120s', '10m', '1h30m', or plain seconds into float seconds."""
    if isinstance(value, bool):
        raise OperatorError(ErrorClass.USAGE, f"Invalid duration format: '{value}'")
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0:
            raise OperatorError(ErrorClass.USAGE, f"Duration must be non-negative, got {value}")
        return float(value)

    raw = value.strip()
    if not raw:
        raise OperatorError(ErrorClass.USAGE, "Duration cannot be empty")

    multipliers = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    total = 0.0
    pos = 0
    for match in _DURATION_PART_RE.finditer(raw):
        if match.start() != pos:
            raise OperatorError(ErrorClass.USAGE, f"Invalid duration format: '{value}'")
        num_str, unit = match.group(1), match.group(2).lower()
        total += float(num_str) * multipliers[unit]
        pos = match.end()

    if pos != len(raw):
        raise OperatorError(ErrorClass.USAGE, f"Invalid duration format: '{value}'")
    return total
