"""Subprocess wrappers for local rclone and colab CLI commands."""

from __future__ import annotations

import base64
import json
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any


class CommandError(RuntimeError):
    """Raised when an external CLI command fails."""

    def __init__(self, cmd: list[str], returncode: int, stdout: str, stderr: str) -> None:
        self.cmd = cmd
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        detail = (stderr or stdout).strip()
        super().__init__(f"Command failed ({returncode}): {' '.join(cmd)}\n{detail}")


def ensure_binary(name: str, install_hint: str) -> str:
    path = shutil.which(name)
    if not path and name == "rclone":
        local_app = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links" / "rclone.exe"
        if local_app.is_file():
            return str(local_app)
    if not path:
        raise FileNotFoundError(f"Required binary '{name}' not found in PATH. {install_hint}")
    return path


def run_local(cmd: list[str], *, capture: bool = True, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        cmd,
        input=input_text,
        text=True,
        capture_output=capture,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise CommandError(cmd, result.returncode, result.stdout or "", result.stderr or "")
    return result


def run_rclone(args: list[str], *, rclone_conf: Path | None = None, capture: bool = True) -> subprocess.CompletedProcess[str]:
    binary = ensure_binary("rclone", "Install with: winget install Rclone.Rclone")
    cmd = [binary]
    if rclone_conf:
        cmd.extend(["--config", str(rclone_conf)])
    cmd.extend(args)
    return run_local(cmd, capture=capture)


def colab_exec_python(
    session: str,
    code: str,
    *,
    capture: bool = True,
    timeout: int = 1800,
) -> subprocess.CompletedProcess[str]:
    """Execute Python code on a Colab session via `colab exec -s <session>` stdin."""
    ensure_binary("colab", "Install with: uv tool install google-colab-cli")
    cmd = ["colab", "exec", "-s", session, "--timeout", str(timeout)]
    return run_local(cmd, capture=capture, input_text=code)


def colab_exec_bash(
    session: str,
    script: str,
    *,
    capture: bool = True,
    timeout: int = 1800,
) -> subprocess.CompletedProcess[str]:
    """Run a bash script on a Colab VM safely through Python subprocess (preserves exit codes)."""
    payload = base64.b64encode(script.encode("utf-8")).decode("ascii")
    py_code = (
        "import base64, subprocess, sys\n"
        f"script = base64.b64decode({payload!r}).decode('utf-8')\n"
        "proc = subprocess.run(['bash', '-euo', 'pipefail', '-c', script])\n"
        "if proc.returncode != 0:\n"
        "    sys.exit(proc.returncode)\n"
    )
    return colab_exec_python(session, py_code, capture=capture, timeout=timeout)


def colab_exec_json(session: str, py_code: str, *, timeout: int = 120) -> Any:
    """Run Python code on Colab that prints a single JSON object after a sentinel marker."""
    marker = "__BRIDGE_JSON__"
    wrapped = (
        "import json as _json\n"
        f"{py_code}\n"
        f"print({marker!r} + _json.dumps(_result, ensure_ascii=False))\n"
    )
    proc = colab_exec_python(session, wrapped, capture=True, timeout=timeout)
    for line in reversed(proc.stdout.splitlines()):
        if marker in line:
            raw = line.split(marker, 1)[1]
            return json.loads(raw)
    raise RuntimeError(f"Expected JSON marker from Colab output, got:\n{proc.stdout}\n{proc.stderr}")


def quote_sh(value: str) -> str:
    return shlex.quote(value)
