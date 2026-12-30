"""Read-only checks and relocatable MCP configuration. No installs or config edits."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def _bundle_root(root=None):
    if root:
        return Path(root).resolve()
    here = Path(__file__).resolve()
    for candidate in (here.parents[3], here.parents[1]):
        if (candidate / "assets" / "wos-mcp").is_dir():
            return candidate
    return here.parents[1]


def executable(name):
    path = shutil.which(name)
    if not path:
        return dict(found=False)
    try:
        result = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
        return dict(found=True, path=path, version=(result.stdout or result.stderr).strip().splitlines()[0])
    except (OSError, subprocess.TimeoutExpired, IndexError):
        return dict(found=True, path=path, version="unknown")


def inspect(root=None):
    bundle = _bundle_root(root)
    connector = bundle / "assets" / "wos-mcp"
    venv_py = bundle / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    chrome = []
    for p in [
        Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    ]:
        if p.is_file():
            chrome.append(str(p))
    linux = shutil.which("google-chrome") or shutil.which("chromium")
    if linux:
        chrome.append(linux)
    cmd = str(venv_py) if venv_py.is_file() else (shutil.which("uv") or "uv")
    args = ["-B", "-m", "wos_mcp"] if venv_py.is_file() else ["--directory", str(connector), "run", "wos-mcp"]
    toml = (
        "[mcp_servers.wos-search]\n"
        f"command = {json.dumps(cmd)}\n"
        f"args = {json.dumps(args, ensure_ascii=False)}\n"
        "startup_timeout_sec = 60\n"
        "tool_timeout_sec = 120\n"
    )
    return dict(
        python=dict(path=sys.executable, version=sys.version.split()[0], supported=sys.version_info >= (3, 11)),
        tools={name: executable(name) for name in ("uv", "node", "npm", "npx", "codex")},
        chrome_candidates=chrome,
        bundle_root=str(bundle),
        venv_ready=venv_py.is_file(),
        connector=str(connector),
        connector_complete=all(
            (connector / p).is_file() for p in ("pyproject.toml", "requirements.lock", "src/wos_mcp/server.py")
        ),
        suggested_mcp_toml=toml,
        note="Read-only; does not verify Chrome login, WoS subscription or tool availability in this session.",
    )


if __name__ == "__main__":
    print(json.dumps(inspect(), ensure_ascii=False, indent=2))
