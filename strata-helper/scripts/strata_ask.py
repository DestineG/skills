#!/usr/bin/env python3
"""Lightweight CLI client for delegating tasks to a self-hosted Strata LLM server.

Zero third-party dependencies (Python stdlib only). Features:
- Multi-profile config (~/.strata-helper.json) + env overrides
- Automatic on-demand SSH local port forwarding (prefers SSH key; reuses open tunnel)
- Long-context (256K) file/directory/stdin packing with file index, line numbers,
  glob include/exclude, binary & symlink guards, and unified character budget
- Retries with exponential backoff for transient errors / single-concurrency queuing
- Truncation detection (finish_reason=length), reasoning output, and speed stats
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path.home() / ".strata-helper.json"
SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
    ".next",
    ".idea",
    ".vscode",
}
BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp",
    ".pdf", ".zip", ".tar", ".gz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".gguf", ".pack",
    ".mp3", ".mp4", ".wav", ".avi", ".mov", ".woff", ".woff2", ".ttf",
}
RETRYABLE_HTTP_CODES = {408, 429, 500, 502, 503, 504}


def load_profile(config_path: Path, profile_name: str | None) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    if config_path.exists():
        cfg = json.loads(config_path.read_text(encoding="utf-8"))

    profiles = cfg.get("profiles", {})
    chosen = profile_name or os.environ.get("STRATA_PROFILE") or cfg.get("default_profile")
    profile: dict[str, Any] = dict(profiles.get(chosen, {})) if chosen else {}

    if os.environ.get("STRATA_BASE_URL"):
        profile["base_url"] = os.environ["STRATA_BASE_URL"]
    if os.environ.get("STRATA_API_KEY"):
        profile["api_key"] = os.environ["STRATA_API_KEY"]
    if os.environ.get("STRATA_MODEL"):
        profile["model"] = os.environ["STRATA_MODEL"]

    profile.setdefault("base_url", "http://127.0.0.1:8080/v1")
    profile.setdefault("timeout", 300)
    profile["_profile_name"] = chosen or "env/default"
    return profile


def is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _build_ssh_auth(
    ssh_cfg: dict[str, Any],
    base_cmd: list[str],
) -> tuple[list[str], dict[str, str], Path | None]:
    """Attach host-key, port, identity, and auth options to an ssh command."""
    cmd = list(base_cmd)
    host_check = "accept-new" if ssh_cfg.get("accept_new_host_key") else "yes"
    cmd.extend(["-o", f"StrictHostKeyChecking={host_check}"])
    if ssh_cfg.get("known_hosts"):
        cmd.extend(["-o", f"UserKnownHostsFile={ssh_cfg['known_hosts']}"])
    if ssh_cfg.get("port"):
        cmd.extend(["-p", str(ssh_cfg["port"])])
    if ssh_cfg.get("identity_file"):
        cmd.extend(["-i", str(ssh_cfg["identity_file"])])

    env = os.environ.copy()
    askpass_path: Path | None = None
    password = ssh_cfg.get("password")
    if password:
        if os.name == "nt":
            fd, tmp_name = tempfile.mkstemp(suffix=".cmd", prefix="strata_ap_")
            os.close(fd)
            askpass_path = Path(tmp_name)
            # Use python to print env var verbatim without cmd.exe '!' delayed-expansion corruption
            env["_STRATA_SSH_PW"] = str(password)
            py_exe = sys.executable.replace('"', '""')
            askpass_path.write_text(
                f'@echo off\r\n"{py_exe}" -c "import os,sys;sys.stdout.write(os.environ[\'_STRATA_SSH_PW\']+\'\\n\')"\r\n',
                encoding="utf-8",
            )
        else:
            fd, tmp_name = tempfile.mkstemp(suffix=".sh", prefix="strata_ap_")
            os.close(fd)
            askpass_path = Path(tmp_name)
            askpass_path.write_text(
                f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(str(password))}\n",
                encoding="utf-8",
            )
            os.chmod(askpass_path, 0o700)
        env["SSH_ASKPASS"] = str(askpass_path)
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["DISPLAY"] = "dummy:0"
    else:
        cmd.extend(["-o", "BatchMode=yes"])

    target = (
        f"{ssh_cfg['user']}@{ssh_cfg['host']}"
        if ssh_cfg.get("user")
        else str(ssh_cfg["host"])
    )
    cmd.append(target)
    return cmd, env, askpass_path


def _mask_secret(secret: str) -> str:
    s = secret.strip()
    if len(s) <= 12:
        return "*" * len(s)
    return f"{s[:10]}...{s[-4:]} (len={len(s)}, pass --reveal-key to print full key)"


def run_remote_service(
    profile: dict[str, Any],
    action: str,
    context_override: str | None = None,
    log_lines: int = 40,
    reveal_key: bool = False,
) -> int:
    """Manage the remote (or local) Strata service via SSH."""
    ssh_cfg = profile.get("ssh") or {}
    if os.name == "nt" and not ssh_cfg.get("host"):
        raise RuntimeError(
            "Local --service commands are unsupported on Windows. "
            "Set ssh.host in the active profile to a Linux SSH target "
            "or run --service directly on a Linux host."
        )

    svc = profile.get("service") or {}
    strata_bin = str(svc.get("strata_bin") or "strata")
    quoted_bin = shlex.quote(strata_bin)
    path_export = 'export PATH="$HOME/.local/bin:/root/.local/bin:$PATH"'

    if action == "status":
        remote_cmd = f"{path_export}; {quoted_bin} launch --status 2>&1; pgrep -af 'strata.*--serve' | grep -v pgrep || true"
        cmd_timeout = 30
    elif action == "key":
        remote_cmd = f"{path_export}; {quoted_bin} launch --show-key"
        cmd_timeout = 30
    elif action == "stop":
        remote_cmd = f"{path_export}; {quoted_bin} launch --stop"
        cmd_timeout = 60
    elif action == "gpu":
        remote_cmd = (
            "nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu --format=csv; "
            "echo '=== MEMORY ==='; "
            "if [ -f /sys/fs/cgroup/memory.current ] && [ -f /sys/fs/cgroup/memory.max ]; then "
            "  python3 -c 'c=int(open(\"/sys/fs/cgroup/memory.current\").read()); "
            "  m=open(\"/sys/fs/cgroup/memory.max\").read().strip(); "
            "  print(f\"cgroup: {c/1073741824:.2f} GiB / \" + (f\"{int(m)/1073741824:.2f} GiB\" if m.isdigit() else m))'; "
            "else free -h; fi"
        )
        cmd_timeout = 30
    elif action == "logs":
        n = max(1, min(500, int(log_lines)))
        custom_log_dir = svc.get("log_dir")
        if custom_log_dir:
            log_search = f'ls -t {shlex.quote(str(custom_log_dir))}/*.log 2>/dev/null | head -n 1'
        else:
            log_search = (
                'ls -t "${XDG_STATE_HOME:-$HOME/.local/state}"/strata/launch/*.engine.log '
                '/strata/logs/*.log 2>/dev/null | head -n 1'
            )
        remote_cmd = (
            f"LOG=$({log_search}); "
            f'if [ -n "$LOG" ]; then echo "=== $LOG ==="; tail -n {n} "$LOG"; else echo "no strata engine log found"; fi'
        )
        cmd_timeout = 30
    elif action in ("start", "restart"):
        model_path = svc.get("model_path")
        if not model_path:
            raise RuntimeError(
                f"Profile '{profile['_profile_name']}' is missing service.model_path in config."
            )
        launch_args = [
            strata_bin, "launch",
            "--model-path", str(model_path),
            "--context", str(context_override or svc.get("context", "256k")),
            "--kv", str(svc.get("kv", "int8")),
            "--gpu", str(svc.get("gpu", "0")),
            "--drafting", str(svc.get("drafting", "dflash2")),
            "--port", str(svc.get("port", 8080)),
        ]
        for extra in svc.get("extra_args", []):
            launch_args.append(str(extra))
        if action == "restart":
            launch_args.append("--restart")
        launch_args.extend(["--no-tui", "--yes"])
        remote_cmd = f"{path_export}; " + " ".join(shlex.quote(a) for a in launch_args)
        cmd_timeout = 240
    else:
        raise RuntimeError(f"Unsupported service action: {action}")

    capture_key = action == "key" and not reveal_key
    if ssh_cfg.get("host"):
        base_cmd = ["ssh", "-o", "ConnectTimeout=15"]
        cmd, env, askpass_path = _build_ssh_auth(ssh_cfg, base_cmd)
        cmd.append(remote_cmd)
        try:
            res = subprocess.run(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if capture_key else None,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=cmd_timeout,
            )
            if capture_key and res.stdout:
                print(_mask_secret(res.stdout))
            return res.returncode
        except subprocess.TimeoutExpired:
            print(
                f"[strata-helper] warn: SSH timed out after {cmd_timeout}s during '--service {action}'. "
                "The remote Strata process may still be loading; check with '--service status' or '--service logs'.",
                file=sys.stderr,
            )
            return 124
        finally:
            if askpass_path is not None:
                try:
                    askpass_path.unlink(missing_ok=True)
                except OSError:
                    pass
    else:
        res = subprocess.run(
            remote_cmd,
            shell=True,
            stdout=subprocess.PIPE if capture_key else None,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=cmd_timeout,
        )
        if capture_key and res.stdout:
            print(_mask_secret(res.stdout))
        return res.returncode


class SSHTunnel:
    """Context manager for on-demand SSH local port forwarding."""

    def __init__(self, ssh_cfg: dict[str, Any] | None) -> None:
        self.ssh_cfg = ssh_cfg
        self.proc: subprocess.Popen[bytes] | None = None
        self.askpass_path: Path | None = None
        self.stderr_path: Path | None = None
        self.stderr_file: Any = None
        self.reused_existing = False

    def __enter__(self) -> "SSHTunnel":
        if not self.ssh_cfg or not self.ssh_cfg.get("host"):
            return self

        local_port = int(self.ssh_cfg.get("local_port", 8080))
        if is_port_open("127.0.0.1", local_port):
            self.reused_existing = True
            return self

        remote_host = self.ssh_cfg.get("remote_host", "127.0.0.1")
        remote_port = int(self.ssh_cfg.get("remote_port", 8080))
        base_cmd = [
            "ssh",
            "-N",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=30",
            "-L", f"127.0.0.1:{local_port}:{remote_host}:{remote_port}",
        ]
        cmd, env, self.askpass_path = _build_ssh_auth(self.ssh_cfg, base_cmd)

        # Redirect stderr to a temp file instead of PIPE to prevent buffer deadlock
        fd_err, err_name = tempfile.mkstemp(suffix=".log", prefix="strata_ssh_")
        os.close(fd_err)
        self.stderr_path = Path(err_name)
        self.stderr_file = self.stderr_path.open("wb")

        self.proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=self.stderr_file,
        )

        deadline = time.time() + 18.0
        while time.time() < deadline:
            if is_port_open("127.0.0.1", local_port, timeout=0.3):
                return self
            if self.proc.poll() is not None:
                err = self._read_stderr()
                self._cleanup()
                raise RuntimeError(f"SSH tunnel failed to start: {err}")
            time.sleep(0.25)

        err = self._read_stderr()
        self._cleanup()
        raise RuntimeError(
            f"Timed out waiting for SSH tunnel on 127.0.0.1:{local_port}"
            + (f" ({err})" if err else "")
        )

    def _read_stderr(self) -> str:
        if self.stderr_file:
            try:
                self.stderr_file.flush()
            except OSError:
                pass
        if self.stderr_path and self.stderr_path.exists():
            try:
                return self.stderr_path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return ""
        return ""

    def _cleanup(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc = None
        if self.stderr_file is not None:
            try:
                self.stderr_file.close()
            except OSError:
                pass
            self.stderr_file = None
        for tmp in (self.askpass_path, self.stderr_path):
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        self.askpass_path = None
        self.stderr_path = None

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cleanup()


def api_request(
    base_url: str,
    path: str,
    api_key: str | None,
    payload: dict[str, Any] | None = None,
    timeout: int = 300,
    retries: int = 2,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            last_err = RuntimeError(f"HTTP {e.code} from {url}: {body}")
            if e.code in RETRYABLE_HTTP_CODES and attempt < retries:
                delay = float(e.headers.get("Retry-After", 0) or (1.5 * (2**attempt)))
                time.sleep(min(delay, 15.0))
                continue
            raise last_err from e
        except (urllib.error.URLError, TimeoutError, ConnectionResetError) as e:
            reason = getattr(e, "reason", str(e))
            last_err = RuntimeError(f"Failed to connect to {url}: {reason}")
            if attempt < retries:
                time.sleep(1.5 * (2**attempt))
                continue
            raise last_err from e

    assert last_err is not None
    raise last_err


def is_binary_file(fp: Path) -> bool:
    if fp.suffix.lower() in BINARY_EXTS:
        return True
    try:
        with fp.open("rb") as f:
            sample = f.read(4096)
        return b"\x00" in sample
    except OSError:
        return True


def matches_filters(fp: Path, includes: list[str], excludes: list[str]) -> bool:
    name = fp.name
    rel = str(fp).replace("\\", "/")
    if includes and not any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat) for pat in includes):
        return False
    if excludes and any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat) for pat in excludes):
        return False
    return True


def format_with_line_numbers(text: str) -> str:
    return "\n".join(f"L{i}: {line}" for i, line in enumerate(text.splitlines(), start=1))


def collect_files(
    paths: list[str],
    max_chars: int,
    line_numbers: bool = True,
    includes: list[str] | None = None,
    excludes: list[str] | None = None,
    max_file_bytes: int = 2_000_000,
) -> tuple[str, list[str]]:
    chunks: list[str] = []
    index_lines: list[str] = []
    included: list[str] = []
    index_header = "=== FILE INDEX ===\n"
    total = len(index_header) + 1  # Blank line between the index and the first file.
    inc = includes or []
    exc = excludes or []

    def add_file(fp: Path) -> None:
        nonlocal total
        if total >= max_chars or fp.is_symlink() or is_binary_file(fp):
            return
        if not matches_filters(fp, inc, exc):
            return
        try:
            st = fp.stat()
            read_limit = min(st.st_size, max_file_bytes, max(4096, (max_chars - total) * 4))
            with fp.open("rb") as f:
                raw_bytes = f.read(read_limit)
            truncated_by_size = st.st_size > read_limit
            text = raw_bytes.decode("utf-8", errors="replace")
        except OSError:
            return

        body = format_with_line_numbers(text) if line_numbers else text
        line_count = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
        header = f"=== FILE: {fp} ({line_count} lines) ===\n"
        index_line = f"- {fp} ({line_count} lines)\n"
        suffix = "\n...[TRUNCATED_FILE_SIZE]...\n\n" if truncated_by_size else "\n\n"
        available = max_chars - total - len(header)
        truncated = len(index_line) + len(body) + len(suffix) > available
        if truncated:
            index_line = f"- {fp} ({line_count} lines, truncated)\n"
            suffix = "\n...[TRUNCATED_BUDGET]...\n\n"
            remaining = available - len(index_line) - len(suffix)
            if remaining <= 0:
                return
            body = body[:remaining]

        block = header + body + suffix
        chunks.append(block)
        included.append(f"{fp} (truncated)" if truncated else str(fp))
        index_lines.append(index_line)
        total += len(index_line) + len(block)

    for raw in paths:
        p = Path(raw)
        if p.is_file():
            add_file(p)
        elif p.is_dir():
            for root, dirs, files in os.walk(p, followlinks=False):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for fn in sorted(files):
                    if total >= max_chars:
                        break
                    add_file(Path(root) / fn)
        else:
            print(f"[warn] path not found: {raw}", file=sys.stderr)

    if not chunks:
        return "", []

    index_block = index_header + "".join(index_lines) + "\n"
    return index_block + "".join(chunks), included


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Call self-hosted Strata LLM endpoint.")
    parser.add_argument("-p", "--prompt", help="User prompt text")
    parser.add_argument("-s", "--system", default="", help="Optional system prompt")
    parser.add_argument("-f", "--file", nargs="+", default=[], help="Files or directories to attach as context")
    parser.add_argument("--include", nargs="+", default=[], help="Glob patterns to include when attaching files")
    parser.add_argument("--exclude", nargs="+", default=[], help="Glob patterns to exclude when attaching files")
    parser.add_argument("--no-line-numbers", action="store_true", help="Disable L<n>: line prefixes on attached files")
    parser.add_argument("--stdin", action="store_true", help="Read additional context from stdin")
    parser.add_argument("--max-chars", type=int, default=400000, help="Total shared character budget for files+stdin+prompt (default: 400000)")
    parser.add_argument("--max-tokens", type=int, default=8192, help="Max completion tokens including reasoning (default: 8192)")
    parser.add_argument("--temperature", type=float, default=0.2, help="Sampling temperature (default: 0.2)")
    parser.add_argument("--model", default="", help="Override model ID")
    parser.add_argument("--profile", default=None, help="Config profile name")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config JSON")
    parser.add_argument("--timeout", type=int, default=None, help="Request timeout in seconds")
    parser.add_argument("--retries", type=int, default=2, help="Retries on transient network/HTTP errors (default: 2)")
    parser.add_argument("--health", action="store_true", help="Check endpoint health and loaded models")
    parser.add_argument(
        "--service",
        choices=["status", "gpu", "logs", "start", "stop", "restart", "key"],
        default=None,
        help="Manage the remote Strata service via SSH (status/gpu/logs/start/stop/restart/key)",
    )
    parser.add_argument("--context", default=None, help="Override context size for --service start|restart (e.g. 128k, 256k)")
    parser.add_argument("--log-lines", type=int, default=40, help="Number of tail lines for --service logs (default: 40)")
    parser.add_argument("--reveal-key", action="store_true", help="Print full plaintext key for --service key (masked by default)")
    parser.add_argument("--show-reasoning", action="store_true", help="Print reasoning_content before final answer")
    parser.add_argument("--no-think", action="store_true", help="Disable thinking mode for fast direct code/text generation")
    parser.add_argument("--stats", action="store_true", help="Print token usage and speed stats to stderr")
    parser.add_argument("--json", action="store_true", help="Print raw JSON response")
    parser.add_argument("--out", type=Path, default=None, help="Write final content to file")
    args = parser.parse_args()

    profile = load_profile(args.config, args.profile)
    if args.service:
        return run_remote_service(
            profile,
            args.service,
            context_override=args.context,
            log_lines=args.log_lines,
            reveal_key=args.reveal_key,
        )

    base_url = str(profile["base_url"])
    api_key = profile.get("api_key") or None
    timeout = args.timeout or int(profile.get("timeout", 300))

    with SSHTunnel(profile.get("ssh")) as tunnel:
        try:
            models_resp = api_request(base_url, "/models", api_key, timeout=30, retries=args.retries)
        except RuntimeError as e:
            if tunnel.reused_existing:
                raise RuntimeError(
                    f"{e} (note: local port was already open; verify it is actually a Strata tunnel)"
                ) from e
            raise

        models = models_resp.get("data", [])
        if args.health:
            out = {
                "profile": profile["_profile_name"],
                "base_url": base_url,
                "models": [
                    {
                        "id": m.get("id"),
                        "context_length": m.get("context_length") or m.get("max_model_len"),
                        "status": m.get("status"),
                    }
                    for m in models
                ],
            }
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0

        if not args.prompt and not args.stdin and not args.file:
            parser.error("Provide --prompt, --file, --stdin, or --health.")

        model_id = args.model or profile.get("model") or (models[0]["id"] if models else "")
        if not model_id:
            raise RuntimeError("No model ID specified and /models returned empty list.")

        ctx_len = next(
            (m.get("context_length") or m.get("max_model_len") for m in models if m.get("id") == model_id),
            None,
        )

        # Shared character budget: reserve space for task prompt first so instructions are never truncated
        prompt_block = f"=== TASK ===\n{args.prompt}\n" if args.prompt else ""
        budget_remaining = max(0, args.max_chars - len(prompt_block))

        context_parts: list[str] = []
        included_files: list[str] = []
        if args.file and budget_remaining > 0:
            file_blob, included_files = collect_files(
                args.file,
                budget_remaining,
                line_numbers=not args.no_line_numbers,
                includes=args.include,
                excludes=args.exclude,
            )
            if file_blob:
                context_parts.append(file_blob)
                budget_remaining = max(0, budget_remaining - len(file_blob))

        stdin_header = "=== STDIN ===\n"
        stdin_limit = budget_remaining - len(stdin_header) - len("\n\n")
        if args.stdin and stdin_limit > 0:
            stdin_text = sys.stdin.read(stdin_limit + 1)
            if stdin_text:
                if len(stdin_text) > stdin_limit:
                    marker = "\n...[STDIN TRUNCATED]...\n"
                    if len(marker) >= stdin_limit:
                        marker = "…"
                    stdin_text = stdin_text[:stdin_limit - len(marker)] + marker
                context_parts.append(stdin_header + stdin_text + "\n\n")

        user_content = "".join(context_parts) + (prompt_block if context_parts else (args.prompt or ""))

        messages: list[dict[str, str]] = []
        if args.system:
            messages.append({"role": "system", "content": args.system})
        messages.append({"role": "user", "content": user_content})

        payload: dict[str, Any] = {
            "model": model_id,
            "messages": messages,
            "max_tokens": args.max_tokens,
            "temperature": args.temperature,
        }
        if args.no_think:
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        t0 = time.time()
        resp = api_request(
            base_url,
            "/chat/completions",
            api_key,
            payload=payload,
            timeout=timeout,
            retries=args.retries,
        )
        elapsed = time.time() - t0

        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return 0

        choice = resp["choices"][0]
        msg = choice["message"]
        finish_reason = choice.get("finish_reason", "")
        content = msg.get("content") or ""
        reasoning = msg.get("reasoning_content") or ""

        if args.show_reasoning and reasoning:
            print("<reasoning>\n" + reasoning.strip() + "\n</reasoning>\n")

        print(content)

        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(content, encoding="utf-8")

        if finish_reason == "length":
            print(
                f"[strata-helper] warn: output truncated (finish_reason=length, max_tokens={args.max_tokens}). "
                "Increase --max-tokens or ask for a more concise response.",
                file=sys.stderr,
            )

        if args.stats:
            usage = resp.get("usage", {})
            timings = resp.get("timings", {})
            p_tok = usage.get("prompt_tokens", 0)
            c_tok = usage.get("completion_tokens", 0)
            r_tok = usage.get("completion_tokens_details", {}).get("reasoning_tokens", 0)
            dec_tps = timings.get("predicted_per_second") or (c_tok / elapsed if elapsed > 0 else 0)
            ctx_info = f"/{ctx_len}" if ctx_len else ""
            print(
                f"[strata-helper] profile={profile['_profile_name']} model={model_id} "
                f"files={len(included_files)} prompt_tok={p_tok}{ctx_info} "
                f"completion_tok={c_tok} (reasoning={r_tok}) finish={finish_reason} "
                f"elapsed={elapsed:.2f}s decode={dec_tps:.1f} tok/s",
                file=sys.stderr,
            )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"[strata-helper] error: {exc}", file=sys.stderr)
        raise SystemExit(1)
