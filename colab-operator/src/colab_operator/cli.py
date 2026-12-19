"""Typer CLI for colab-operator with unified JSON output and exit codes."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

import typer

from colab_operator.acquire import acquire_session
from colab_operator.colab import (
    build_subprocess_env,
    exec_code_checked,
    list_sessions,
    run_colab,
    stop_orphans,
    stop_session,
)
from colab_operator.config import OperatorConfig, load_config, parse_duration
from colab_operator.errors import (
    ErrorClass,
    ExitCode,
    OperatorError,
    make_error_payload,
    make_success_payload,
)
from colab_operator.jobs import (
    DEFAULT_JOB_CWD,
    DEFAULT_JOBS_BASE_DIR,
    MAX_PROGRESS_TIMEOUT_S,
    job_kill,
    job_progress,
    job_wait,
    launch_job,
    parse_env_file,
    parse_env_pairs,
)
from colab_operator.ownership import (
    DEFAULT_ACCOUNT_LOCK_TIMEOUT_S,
    resolve_account_lock_timeout_s,
)
from colab_operator.usage import get_usage

app = typer.Typer(
    name="colab-operator",
    help="Windows-enhanced Colab VM lifecycle and remote job operator.",
    no_args_is_help=True,
    add_completion=False,
)
job_app = typer.Typer(
    name="job",
    help="Manage VM-side detached background jobs.",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(job_app, name="job")


def _emit_json(payload: dict[str, Any]) -> None:
    # stdout must contain ONLY the JSON object when --json is enabled.
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _execute_command(
    cmd_name: str,
    as_json: bool,
    verbose: bool,
    fn: Callable[[], Any],
    human_formatter: Callable[[Any], str] | None = None,
) -> None:
    start = time.monotonic()
    try:
        data = fn()
        duration = time.monotonic() - start
        if as_json:
            _emit_json(make_success_payload(cmd_name, data, duration))
        else:
            if human_formatter is not None:
                text = human_formatter(data)
                if text:
                    sys.stdout.write(text.rstrip("\n") + "\n")
            else:
                sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        raise typer.Exit(code=int(ExitCode.OK))
    except typer.Exit:
        raise
    except OperatorError as exc:
        if as_json:
            _emit_json(
                make_error_payload(
                    cmd_name,
                    exc.error_class,
                    exc.message,
                    exc.retryable,
                    data=exc.details or None,
                )
            )
        else:
            sys.stderr.write(f"[{exc.error_class.value}] {exc.message}\n")
        if verbose:
            import traceback

            traceback.print_exc(file=sys.stderr)
        raise typer.Exit(code=int(exc.exit_code))
    except Exception as exc:
        if as_json:
            _emit_json(make_error_payload(cmd_name, ErrorClass.UNKNOWN, str(exc), False))
        else:
            sys.stderr.write(f"[UNKNOWN] {exc}\n")
        if verbose:
            import traceback

            traceback.print_exc(file=sys.stderr)
        raise typer.Exit(code=int(ExitCode.UNKNOWN))


def _load_cfg(
    proxy: str | None,
    colab_bin: str | None,
    colab_config: str | None,
    auth: str | None,
) -> OperatorConfig:
    return load_config(
        proxy=proxy,
        colab_bin=colab_bin,
        colab_config=colab_config,
        auth=auth,
    )


@app.command("usage")
def cmd_usage(
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON to stdout."),
    proxy: str | None = typer.Option(None, "--proxy", help="HTTP/HTTPS proxy URL for colab CLI."),
    colab_bin: str | None = typer.Option(None, "--colab-bin", help="Explicit path to colab binary."),
    colab_config: str | None = typer.Option(None, "--colab-config", help="Path to colab session state JSON."),
    auth: str | None = typer.Option(None, "--auth", help="Colab auth mode: oauth2 or adc."),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Print traceback on error."),
) -> None:
    """Show Colab account compute-unit balance, usage rate, and active assignments."""

    def _run() -> dict[str, Any]:
        cfg = _load_cfg(proxy, colab_bin, colab_config, auth)
        return get_usage(config=cfg).to_dict()

    def _fmt(d: dict[str, Any]) -> str:
        return (
            f"Balance: {d['balance']:.2f} CU | "
            f"Rate: {d['rate_per_hr']:.2f}/hr | "
            f"Active: {d['active_assignments']}"
        )

    _execute_command("usage", as_json, verbose, _run, _fmt)


@app.command("sessions")
def cmd_sessions(
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON to stdout."),
    proxy: str | None = typer.Option(None, "--proxy", help="HTTP/HTTPS proxy URL."),
    colab_bin: str | None = typer.Option(None, "--colab-bin", help="Explicit path to colab binary."),
    colab_config: str | None = typer.Option(None, "--colab-config", help="Path to colab session state JSON."),
    auth: str | None = typer.Option(None, "--auth", help="Colab auth mode: oauth2 or adc."),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Print traceback on error."),
) -> None:
    """List active Colab sessions and highlight managed (mlr-/prep-) prefixes."""

    def _run() -> dict[str, Any]:
        cfg = _load_cfg(proxy, colab_bin, colab_config, auth)
        items = list_sessions(config=cfg)
        return {"sessions": items, "count": len(items)}

    def _fmt(d: dict[str, Any]) -> str:
        if not d["sessions"]:
            return "No active sessions."
        lines = []
        for s in d["sessions"]:
            tag = f" [{s['managed_prefix']}*]" if s.get("managed_prefix") else ""
            lines.append(f"- {s['name']} (gpu={s.get('gpu') or '?'}, status={s.get('status') or '?'}){tag}")
        return "\n".join(lines)

    _execute_command("sessions", as_json, verbose, _run, _fmt)


@app.command("acquire")
def cmd_acquire(
    session: str = typer.Option(..., "-s", "--session", help="Session name to create."),
    priority: str = typer.Option(..., "--priority", help="Comma-separated accelerator priority, e.g. H100,G4,A100 or CPU."),
    high_mem: bool = typer.Option(False, "--high-mem", help="Request high-RAM machine shape."),
    max_wait: str = typer.Option("4h", "--max-wait", help="Max wait duration (e.g. 4h, 30m, 120s)."),
    poll: str = typer.Option("120s", "--poll", help="Sleep interval between rounds (e.g. 120s, 2m)."),
    report_every: str = typer.Option("10m", "--report-every", help="Stderr progress report interval."),
    max_rate: float | None = typer.Option(None, "--max-rate", help="Reject GPU if usage rate exceeds this CU/hr."),
    unlock: str | None = typer.Option(
        None,
        "--unlock",
        help="Delayed unlock thresholds per accelerator, e.g. A100=45m,L4=90m (supports s/m/h).",
    ),
    status_file: Path | None = typer.Option(None, "--status-file", help="Write periodic JSON status to this path."),
    reuse: bool = typer.Option(False, "--reuse", help="Reuse session if it already exists."),
    sibling_config: list[Path] = typer.Option(
        [],
        "--sibling-config",
        help=(
            "Path to a sibling `colab --config` session JSON sharing the same Google account "
            "(repeatable; merges with COLAB_OPERATOR_SIBLING_CONFIGS)."
        ),
    ),
    sibling_config_dir: Path | None = typer.Option(
        None,
        "--sibling-config-dir",
        help=(
            "Directory of sibling `colab --config` JSON files "
            "(falls back to COLAB_OPERATOR_SIBLING_CONFIG_DIR; excludes own config and settings.json)."
        ),
    ),
    sibling_recheck: str = typer.Option(
        "3s",
        "--sibling-recheck",
        help="Grace wait before re-checking sibling configs on TRANSIENT orphan check (e.g. 3s, 0s disables).",
    ),
    account_lock: Path | None = typer.Option(
        None,
        "--account-lock",
        help=(
            "Optional local advisory file lock serializing only the `colab new` window across "
            "concurrent processes (falls back to COLAB_OPERATOR_ACCOUNT_LOCK)."
        ),
    ),
    account_lock_timeout: str | None = typer.Option(
        None,
        "--account-lock-timeout",
        help=(
            f"Max wait for --account-lock before timing out (e.g. 10m, 15m; "
            f"falls back to COLAB_OPERATOR_ACCOUNT_LOCK_TIMEOUT, "
            f"default: {int(DEFAULT_ACCOUNT_LOCK_TIMEOUT_S)}s; "
            "still bounded by remaining --max-wait)."
        ),
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON to stdout."),
    proxy: str | None = typer.Option(None, "--proxy", help="HTTP/HTTPS proxy URL."),
    colab_bin: str | None = typer.Option(None, "--colab-bin", help="Explicit path to colab binary."),
    colab_config: str | None = typer.Option(None, "--colab-config", help="Path to colab session state JSON."),
    auth: str | None = typer.Option(None, "--auth", help="Colab auth mode: oauth2 or adc."),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Print traceback on error."),
) -> None:
    """Acquire a Colab GPU or CPU VM following a priority list with verification."""

    def _run() -> dict[str, Any]:
        cfg = _load_cfg(proxy, colab_bin, colab_config, auth)
        return acquire_session(
            session=session,
            priority=priority,
            high_mem=high_mem,
            max_wait_s=parse_duration(max_wait),
            poll_s=parse_duration(poll),
            report_every_s=parse_duration(report_every),
            max_rate=max_rate,
            unlock=unlock,
            status_file=status_file,
            reuse=reuse,
            sibling_configs=sibling_config or None,
            sibling_config_dir=sibling_config_dir,
            sibling_recheck_s=parse_duration(sibling_recheck),
            account_lock=account_lock,
            account_lock_timeout_s=resolve_account_lock_timeout_s(account_lock_timeout),
            config=cfg,
        )

    def _fmt(d: dict[str, Any]) -> str:
        return (
            f"Acquired session '{d['session']}' "
            f"(gpu={d['gpu']}, nvidia_smi={d['nvidia_smi_name'] or 'N/A'}, waited={d['waited_s']}s)"
        )

    _execute_command("acquire", as_json, verbose, _run, _fmt)


@app.command("stop")
def cmd_stop(
    session: str | None = typer.Option(None, "-s", "--session", help="Session name to stop."),
    verify: bool = typer.Option(True, "--verify/--no-verify", help="Verify session disappeared via `colab sessions`."),
    retries: int = typer.Option(5, "--retries", help="Verification polling retries."),
    orphans: bool = typer.Option(False, "--orphans", help="Stop all active sessions matching --prefix."),
    prefix: str | None = typer.Option(None, "--prefix", help="Session name prefix for --orphans (e.g. mlr-)."),
    exclude: list[str] = typer.Option([], "--exclude", help="Session names to exclude when using --orphans."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON to stdout."),
    proxy: str | None = typer.Option(None, "--proxy", help="HTTP/HTTPS proxy URL."),
    colab_bin: str | None = typer.Option(None, "--colab-bin", help="Explicit path to colab binary."),
    colab_config: str | None = typer.Option(None, "--colab-config", help="Path to colab session state JSON."),
    auth: str | None = typer.Option(None, "--auth", help="Colab auth mode: oauth2 or adc."),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Print traceback on error."),
) -> None:
    """Stop a Colab session (idempotent, with verification) or sweep orphan sessions by prefix."""

    def _run() -> dict[str, Any]:
        cfg = _load_cfg(proxy, colab_bin, colab_config, auth)
        if orphans:
            if not prefix:
                raise OperatorError(
                    ErrorClass.GUARDRAIL,
                    "--orphans requires a non-empty --prefix (e.g. --prefix mlr-).",
                    exit_code=ExitCode.GUARDRAIL,
                )
            return stop_orphans(
                prefix=prefix,
                exclude=exclude,
                config=cfg,
                verify=verify,
                retries=retries,
            )
        if not session:
            raise OperatorError(
                ErrorClass.USAGE,
                "Specify either -s/--session NAME or --orphans --prefix PREFIX.",
            )
        return stop_session(
            session=session,
            config=cfg,
            verify=verify,
            retries=retries,
        )

    _execute_command("stop", as_json, verbose, _run)


@app.command("exec")
def cmd_exec(
    session: str = typer.Option(..., "-s", "--session", help="Session name."),
    code: str | None = typer.Option(None, "-c", "--code", help="Inline Python/IPython code to execute."),
    file: Path | None = typer.Option(None, "-f", "--file", help="Path to local Python file to execute."),
    timeout: float = typer.Option(60.0, "--timeout", help="Idle-output timeout in seconds (explicitly passed to colab exec)."),
    env: list[str] = typer.Option([], "--env", help="Remote env vars as KEY=VALUE (repeatable)."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON to stdout."),
    proxy: str | None = typer.Option(None, "--proxy", help="HTTP/HTTPS proxy URL."),
    colab_bin: str | None = typer.Option(None, "--colab-bin", help="Explicit path to colab binary."),
    colab_config: str | None = typer.Option(None, "--colab-config", help="Path to colab session state JSON."),
    auth: str | None = typer.Option(None, "--auth", help="Colab auth mode: oauth2 or adc."),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Print traceback on error."),
) -> None:
    """Execute short code on a Colab session with explicit `--timeout` and proxy env."""

    def _run() -> dict[str, Any]:
        if bool(code) == bool(file):
            raise OperatorError(
                ErrorClass.USAGE,
                "Provide exactly one of -c/--code or -f/--file.",
            )
        src_code = code if code is not None else file.read_text(encoding="utf-8")  # type: ignore[union-attr]
        cfg = _load_cfg(proxy, colab_bin, colab_config, auth)
        res = exec_code_checked(
            session=session,
            code=src_code,
            config=cfg,
            timeout_s=timeout,
            env_vars=env,
        )
        return {
            "session": session,
            "returncode": res.returncode,
            "stdout": res.stdout,
            "stderr": res.stderr,
            "duration_s": round(res.duration_s, 3),
        }

    def _fmt(d: dict[str, Any]) -> str:
        return d["stdout"]

    _execute_command("exec", as_json, verbose, _run, _fmt)


@app.command("doctor")
def cmd_doctor(
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON to stdout."),
    proxy: str | None = typer.Option(None, "--proxy", help="HTTP/HTTPS proxy URL."),
    colab_bin: str | None = typer.Option(None, "--colab-bin", help="Explicit path to colab binary."),
    colab_config: str | None = typer.Option(None, "--colab-config", help="Path to colab session state JSON."),
    auth: str | None = typer.Option(None, "--auth", help="Colab auth mode: oauth2 or adc."),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Print traceback on error."),
) -> None:
    """Check colab binary, authentication (`colab usage`), proxy connectivity, rclone, gh, and uv."""

    def _run() -> dict[str, Any]:
        cfg = _load_cfg(proxy, colab_bin, colab_config, auth)
        checks: dict[str, Any] = {
            "colab_bin": {"path": cfg.colab_bin, "ok": False},
            "auth_usage": {"ok": False},
            "oauth_endpoint": {"ok": False, "proxy": cfg.proxy},
            "tools": {},
        }

        # 1. Check colab binary reachable.
        try:
            run_colab(["--help"], config=cfg, timeout_s=15.0, retries=0)
            checks["colab_bin"]["ok"] = True
        except OperatorError as exc:
            checks["colab_bin"]["error"] = exc.message

        # 2. Check auth via `colab usage` (colab sessions swallows auth errors when local state is empty).
        try:
            usage_info = get_usage(config=cfg, timeout_s=30.0)
            checks["auth_usage"] = {"ok": True, **usage_info.to_dict()}
        except OperatorError as exc:
            checks["auth_usage"] = {
                "ok": False,
                "error_class": exc.error_class.value,
                "message": exc.message,
            }

        # 3. Check proxy / OAuth2 endpoint reachability via HEAD request.
        try:
            req = urllib.request.Request("https://oauth2.googleapis.com", method="HEAD")
            proxies = {"http": cfg.proxy, "https": cfg.proxy} if cfg.proxy else None
            opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
            try:
                with opener.open(req, timeout=10) as resp:
                    checks["oauth_endpoint"]["status"] = resp.status
                    checks["oauth_endpoint"]["ok"] = True
            except urllib.error.HTTPError as http_err:
                # 404/405 from oauth2.googleapis.com root still proves TLS + proxy connectivity.
                checks["oauth_endpoint"]["status"] = http_err.code
                checks["oauth_endpoint"]["ok"] = True
        except Exception as exc:
            checks["oauth_endpoint"]["error"] = str(exc)

        # 4. Check auxiliary tools.
        sub_env = build_subprocess_env(cfg)
        for tool in ("rclone", "gh", "uv"):
            path = shutil.which(tool, path=sub_env.get("PATH"))
            version_str = None
            if path:
                try:
                    proc = subprocess.run(
                        [path, "--version"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=10,
                        env=sub_env,
                        check=False,
                    )
                    if proc.returncode == 0:
                        version_str = (proc.stdout or proc.stderr).splitlines()[0].strip()
                except Exception:
                    pass
            checks["tools"][tool] = {"ok": bool(path), "path": path, "version": version_str}

        checks["healthy"] = bool(
            checks["colab_bin"]["ok"]
            and checks["auth_usage"]["ok"]
            and checks["oauth_endpoint"]["ok"]
        )
        return checks

    _execute_command("doctor", as_json, verbose, _run)


@job_app.command("launch")
def cmd_job_launch(
    session: str = typer.Option(..., "-s", "--session", help="Target Colab session name."),
    job: str = typer.Option(..., "--job", help="Unique job identifier."),
    cmd: str = typer.Option(..., "--cmd", help="Shell command to run in background on the VM."),
    cwd: str = typer.Option(DEFAULT_JOB_CWD, "--cwd", help="Working directory on the VM."),
    env: list[str] = typer.Option([], "--env", help="Environment variables KEY=VALUE (written to chmod 600 file, never logged)."),
    env_file: Path | None = typer.Option(
        None,
        "--env-file",
        help="Local file with KEY=VALUE (or `export KEY=VALUE`) lines; preferred for secrets so values never appear on the command line.",
    ),
    venv: str | None = typer.Option(None, "--venv", help="Virtualenv path on VM (prepends <venv>/bin to PATH)."),
    base_dir: str = typer.Option(DEFAULT_JOBS_BASE_DIR, "--base-dir", help="Remote base directory for job state."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON to stdout."),
    proxy: str | None = typer.Option(None, "--proxy", help="HTTP/HTTPS proxy URL."),
    colab_bin: str | None = typer.Option(None, "--colab-bin", help="Explicit path to colab binary."),
    colab_config: str | None = typer.Option(None, "--colab-config", help="Path to colab session state JSON."),
    auth: str | None = typer.Option(None, "--auth", help="Colab auth mode: oauth2 or adc."),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Print traceback on error."),
) -> None:
    """Launch a detached background job on the VM."""

    def _run() -> dict[str, Any]:
        cfg = _load_cfg(proxy, colab_bin, colab_config, auth)
        env_map: dict[str, str] = {}
        if env_file is not None:
            env_map.update(parse_env_file(env_file))
        if env:
            env_map.update(parse_env_pairs(env))
        return launch_job(
            session=session,
            job=job,
            cmd=cmd,
            cwd=cwd,
            env_vars=env_map,
            venv=venv,
            base_dir=base_dir,
            config=cfg,
        )

    _execute_command("job.launch", as_json, verbose, _run)


@job_app.command("progress")
def cmd_job_progress(
    session: str = typer.Option(..., "-s", "--session", help="Target Colab session name."),
    job: str = typer.Option(..., "--job", help="Job identifier."),
    lines: int = typer.Option(40, "--lines", help="Number of trailing log lines to return."),
    timeout: float = typer.Option(MAX_PROGRESS_TIMEOUT_S, "--timeout", help="Max exec timeout in seconds (clamped <= 60s)."),
    base_dir: str = typer.Option(DEFAULT_JOBS_BASE_DIR, "--base-dir", help="Remote base directory for job state."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON to stdout."),
    proxy: str | None = typer.Option(None, "--proxy", help="HTTP/HTTPS proxy URL."),
    colab_bin: str | None = typer.Option(None, "--colab-bin", help="Explicit path to colab binary."),
    colab_config: str | None = typer.Option(None, "--colab-config", help="Path to colab session state JSON."),
    auth: str | None = typer.Option(None, "--auth", help="Colab auth mode: oauth2 or adc."),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Print traceback on error."),
) -> None:
    """Inspect a background job's state, exit code, heartbeat age, log tail, and GPU metrics (<= 60s)."""

    def _run() -> dict[str, Any]:
        cfg = _load_cfg(proxy, colab_bin, colab_config, auth)
        return job_progress(
            session=session,
            job=job,
            lines=lines,
            timeout_s=timeout,
            base_dir=base_dir,
            config=cfg,
        )

    _execute_command("job.progress", as_json, verbose, _run)


@job_app.command("wait")
def cmd_job_wait(
    session: str = typer.Option(..., "-s", "--session", help="Target Colab session name."),
    job: str = typer.Option(..., "--job", help="Job identifier."),
    poll: str = typer.Option("300s", "--poll", help="Polling interval (e.g. 300s, 5m)."),
    report_every: str = typer.Option("15m", "--report-every", help="Stderr progress report interval."),
    max_wait: str | None = typer.Option(None, "--max-wait", help="Optional maximum wait duration."),
    keepalive: str = typer.Option(
        "60s",
        "--keepalive",
        help="Lightweight kernel keepalive ping interval when --poll exceeds this value (0s disables).",
    ),
    disconnect_threshold: int = typer.Option(
        2,
        "--disconnect-threshold",
        min=1,
        help="Fast-fail immediately after this many consecutive 404/401 session-lost/auth errors (default: 2).",
    ),
    lines: int = typer.Option(40, "--lines", help="Trailing log lines in final report."),
    base_dir: str = typer.Option(DEFAULT_JOBS_BASE_DIR, "--base-dir", help="Remote base directory for job state."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON to stdout."),
    proxy: str | None = typer.Option(None, "--proxy", help="HTTP/HTTPS proxy URL."),
    colab_bin: str | None = typer.Option(None, "--colab-bin", help="Explicit path to colab binary."),
    colab_config: str | None = typer.Option(None, "--colab-config", help="Path to colab session state JSON."),
    auth: str | None = typer.Option(None, "--auth", help="Colab auth mode: oauth2 or adc."),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Print traceback on error."),
) -> None:
    """Wait for a VM background job to finish (keepalive pings + 2x 404/401 fast-fail; exits 5 on NOT_FOUND)."""

    def _run() -> dict[str, Any]:
        cfg = _load_cfg(proxy, colab_bin, colab_config, auth)
        return job_wait(
            session=session,
            job=job,
            poll_s=parse_duration(poll),
            report_every_s=parse_duration(report_every),
            max_wait_s=parse_duration(max_wait) if max_wait else None,
            keepalive_s=parse_duration(keepalive),
            disconnect_threshold=disconnect_threshold,
            lines=lines,
            base_dir=base_dir,
            config=cfg,
        )

    _execute_command("job.wait", as_json, verbose, _run)


@job_app.command("kill")
def cmd_job_kill(
    session: str = typer.Option(..., "-s", "--session", help="Target Colab session name."),
    job: str = typer.Option(..., "--job", help="Job identifier."),
    grace: str = typer.Option("120s", "--grace", help="Grace period after touching STOP before SIGTERM/SIGKILL."),
    base_dir: str = typer.Option(DEFAULT_JOBS_BASE_DIR, "--base-dir", help="Remote base directory for job state."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON to stdout."),
    proxy: str | None = typer.Option(None, "--proxy", help="HTTP/HTTPS proxy URL."),
    colab_bin: str | None = typer.Option(None, "--colab-bin", help="Explicit path to colab binary."),
    colab_config: str | None = typer.Option(None, "--colab-config", help="Path to colab session state JSON."),
    auth: str | None = typer.Option(None, "--auth", help="Colab auth mode: oauth2 or adc."),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Print traceback on error."),
) -> None:
    """Gracefully stop a VM background job (touch STOP -> wait grace -> SIGTERM/SIGKILL PGID)."""

    def _run() -> dict[str, Any]:
        cfg = _load_cfg(proxy, colab_bin, colab_config, auth)
        return job_kill(
            session=session,
            job=job,
            grace_s=parse_duration(grace),
            base_dir=base_dir,
            config=cfg,
        )

    _execute_command("job.kill", as_json, verbose, _run)


if __name__ == "__main__":
    app()
