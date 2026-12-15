"""Subprocess wrappers for local rclone and colab CLI commands."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any, TextIO

from colab_drive_bridge.remote import quote_sh, wrap_bash_in_python

__all__ = [
    "CommandError",
    "build_subprocess_env",
    "ensure_binary",
    "colab_cmd_prefix",
    "parse_remote_rc",
    "run_local",
    "run_rclone",
    "colab_upload",
    "colab_stop",
    "colab_exec_python",
    "colab_exec_bash",
    "colab_exec_json",
    "quote_sh",
]

_RC_RE = re.compile(r"__CDB_RC__=(-?\d+)")
_TEE_BUFFER_LINES = 400


class CommandError(RuntimeError):
    """Raised when an external CLI command fails."""

    def __init__(self, cmd: list[str], returncode: int, stdout: str, stderr: str) -> None:
        self.cmd = cmd
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        detail = (stderr or stdout).strip()
        super().__init__(f"Command failed ({returncode}): {' '.join(cmd)}\n{detail}")


def build_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a clean subprocess environment per shared contract (§2 & B-d).

    - Strips `VIRTUAL_ENV` to prevent nested venv conflicts.
    - Enforces `PYTHONIOENCODING=utf-8` and `NO_COLOR=1`.
    - Mirrors `COLAB_OP_PROXY` into `HTTP_PROXY`/`HTTPS_PROXY` + `NO_PROXY`
      for parity with `colab-operator` (OAuth refresh stability on Windows).
    """
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"

    proxy = os.environ.get("COLAB_OP_PROXY", "").strip()
    if proxy:
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy
        env["http_proxy"] = proxy
        env["https_proxy"] = proxy
        existing_no = env.get("NO_PROXY") or env.get("no_proxy") or ""
        parts = [p.strip() for p in existing_no.split(",") if p.strip()]
        for host in ("localhost", "127.0.0.1", "::1"):
            if host not in parts:
                parts.append(host)
        no_proxy_val = ",".join(parts)
        env["NO_PROXY"] = no_proxy_val
        env["no_proxy"] = no_proxy_val

    if extra:
        env.update(extra)
    return env


def ensure_binary(name: str, install_hint: str) -> str:
    """Resolve an external binary (`colab` or `rclone`) deterministically."""
    if name == "colab":
        if env_bin := os.environ.get("COLAB_BIN"):
            if Path(env_bin).is_file():
                return env_bin
        for candidate in (
            Path.home() / ".local" / "bin" / "colab.exe",
            Path.home() / ".local" / "bin" / "colab",
        ):
            if candidate.is_file():
                return str(candidate)
    elif name == "rclone":
        if env_bin := os.environ.get("RCLONE_BIN"):
            if Path(env_bin).is_file():
                return env_bin

    path = shutil.which(name)
    if not path and name == "rclone":
        local_app = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links" / "rclone.exe"
        if local_app.is_file():
            return str(local_app)
    if not path:
        raise FileNotFoundError(f"Required binary '{name}' not found in PATH. {install_hint}")
    return path


def colab_cmd_prefix(colab_config: str | None = None) -> list[str]:
    """Build `[colab_bin, (--config <path>)?, (--auth <mode>)?]` respecting env."""
    binary = ensure_binary("colab", "Install with: uv tool install google-colab-cli")
    cfg = colab_config if colab_config is not None else os.environ.get("COLAB_CLI_CONFIG")
    cmd = [binary]
    if cfg:
        cmd.extend(["--config", cfg])
    auth = os.environ.get("COLAB_OP_AUTH", "").strip()
    if auth:
        cmd.extend(["--auth", auth])
    return cmd


def parse_remote_rc(stdout: str) -> int | None:
    """Extract the remote bash exit code from the `__CDB_RC__=<rc>` sentinel line."""
    for line in reversed(stdout.splitlines()):
        m = _RC_RE.search(line)
        if m:
            return int(m.group(1))
    return None


def _tee_stream(
    pipe: TextIO | None,
    dest: TextIO,
    buf: deque[str],
) -> None:
    if pipe is None:
        return
    try:
        for line in pipe:
            buf.append(line)
            if "__CDB_RC__=" not in line:
                try:
                    dest.write(line)
                    dest.flush()
                except Exception:
                    pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def run_local(
    cmd: list[str],
    *,
    capture: bool = True,
    input_text: str | None = None,
    timeout: int | None = None,
    stream_to_stderr: bool = False,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a local CLI command.

    - When `capture=True`: captures full stdout/stderr via `subprocess.run`.
    - When `capture=False`: uses `Popen` tee mode — streams output live to
      `sys.stderr` (if `stream_to_stderr=True`) or `sys.stdout`/`sys.stderr`,
      while buffering the last ~400 lines into `CompletedProcess.stdout/stderr`
      so `__CDB_RC__=` parsing and error classification always have context.
    """
    env = build_subprocess_env(env_extra)

    if capture:
        kwargs: dict[str, Any] = {
            "input": input_text,
            "text": True,
            "capture_output": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
        }
        if timeout is not None:
            kwargs["timeout"] = timeout
        try:
            result = subprocess.run(cmd, **kwargs)
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            raise CommandError(cmd, 124, out, f"Command timed out after {timeout}s. {err}".strip()) from exc

        if result.returncode != 0:
            raise CommandError(cmd, result.returncode, result.stdout or "", result.stderr or "")
        return result

    # Tee streaming mode (capture=False)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    out_buf: deque[str] = deque(maxlen=_TEE_BUFFER_LINES)
    err_buf: deque[str] = deque(maxlen=_TEE_BUFFER_LINES)
    out_dest = sys.stderr if stream_to_stderr else sys.stdout
    t_out = threading.Thread(target=_tee_stream, args=(proc.stdout, out_dest, out_buf), daemon=True)
    t_err = threading.Thread(target=_tee_stream, args=(proc.stderr, sys.stderr, err_buf), daemon=True)
    t_out.start()
    t_err.start()

    if input_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(input_text)
            proc.stdin.close()
        except BrokenPipeError:
            pass

    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        raise CommandError(
            cmd,
            124,
            "".join(out_buf),
            f"Command timed out after {timeout}s. {''.join(err_buf)}".strip(),
        ) from exc

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    stdout_str = "".join(out_buf)
    stderr_str = "".join(err_buf)

    if rc != 0:
        raise CommandError(cmd, rc, stdout_str, stderr_str)
    return subprocess.CompletedProcess(cmd, rc, stdout_str, stderr_str)


def run_rclone(
    args: list[str],
    *,
    rclone_conf: Path | None = None,
    capture: bool = True,
    stream_to_stderr: bool = False,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    binary = ensure_binary("rclone", "Install with: winget install Rclone.Rclone")
    cmd = [binary]
    if rclone_conf:
        cmd.extend(["--config", str(rclone_conf)])
    cmd.extend(args)
    return run_local(cmd, capture=capture, stream_to_stderr=stream_to_stderr, timeout=timeout)


def colab_upload(
    session: str,
    local_path: Path | str,
    remote_path: str,
    *,
    colab_config: str | None = None,
    capture: bool = True,
    stream_to_stderr: bool = False,
    timeout: int | None = 300,
) -> subprocess.CompletedProcess[str]:
    """Upload a local file to a Colab session via `colab upload`."""
    cmd = [
        *colab_cmd_prefix(colab_config),
        "upload",
        "-s",
        session,
        str(local_path),
        remote_path,
    ]
    return run_local(cmd, capture=capture, stream_to_stderr=stream_to_stderr, timeout=timeout)


def colab_stop(
    session: str,
    *,
    colab_config: str | None = None,
    capture: bool = True,
    stream_to_stderr: bool = False,
    timeout: int | None = 120,
) -> subprocess.CompletedProcess[str]:
    """Stop a Colab session via `colab stop -s <session>`."""
    cmd = [*colab_cmd_prefix(colab_config), "stop", "-s", session]
    return run_local(cmd, capture=capture, stream_to_stderr=stream_to_stderr, timeout=timeout)


def colab_exec_python(
    session: str,
    code: str,
    *,
    capture: bool = True,
    timeout: int = 1800,
    local_timeout: int | None = None,
    colab_config: str | None = None,
    stream_to_stderr: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Execute Python code on a Colab session via `colab exec -s <session>` stdin."""
    cmd = [*colab_cmd_prefix(colab_config), "exec", "-s", session, "--timeout", str(timeout)]
    if local_timeout is not None:
        eff_local_timeout: int | None = local_timeout
    elif timeout:
        # Short control execs (<=60s) should fail fast rather than inflating to 120s
        eff_local_timeout = (timeout + 10) if timeout <= 60 else (timeout + 60)
    else:
        eff_local_timeout = None
    return run_local(
        cmd,
        capture=capture,
        input_text=code,
        stream_to_stderr=stream_to_stderr,
        timeout=eff_local_timeout,
    )


def colab_exec_bash(
    session: str,
    script: str,
    *,
    capture: bool = True,
    timeout: int = 1800,
    local_timeout: int | None = None,
    heartbeat_s: int = 20,
    colab_config: str | None = None,
    stream_to_stderr: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a bash script on a Colab VM safely through base64 staging + Popen streaming + heartbeat.

    Because `colab exec` returns exit code 0 even when remote code fails, this
    wrapper ALWAYS parses the `__CDB_RC__=<rc>` sentinel line emitted by
    `wrap_bash_in_python` and raises `CommandError` if missing or non-zero.
    """
    py_code = wrap_bash_in_python(script, heartbeat_s=heartbeat_s)
    proc = colab_exec_python(
        session,
        py_code,
        capture=capture,
        timeout=timeout,
        local_timeout=local_timeout,
        colab_config=colab_config,
        stream_to_stderr=stream_to_stderr,
    )
    remote_rc = parse_remote_rc(proc.stdout)
    if remote_rc is None:
        detail = proc.stderr or proc.stdout or "Missing __CDB_RC__ sentinel from remote bash execution."
        raise CommandError(list(proc.args), 1, proc.stdout, detail)
    if remote_rc != 0:
        raise CommandError(list(proc.args), remote_rc, proc.stdout, proc.stderr)
    return proc


def colab_exec_json(
    session: str,
    py_code: str,
    *,
    timeout: int = 120,
    colab_config: str | None = None,
) -> Any:
    """Run Python code on Colab that prints a single JSON object after a sentinel marker."""
    marker = "__BRIDGE_JSON__"
    wrapped = (
        "import json as _json\n"
        f"{py_code}\n"
        f"print({marker!r} + _json.dumps(_result, ensure_ascii=False))\n"
    )
    proc = colab_exec_python(session, wrapped, capture=True, timeout=timeout, colab_config=colab_config)
    for line in reversed(proc.stdout.splitlines()):
        if marker in line:
            raw = line.split(marker, 1)[1]
            return json.loads(raw)
    raise RuntimeError(f"Expected JSON marker from Colab output, got:\n{proc.stdout}\n{proc.stderr}")
