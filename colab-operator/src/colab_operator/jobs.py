"""VM-side background job lifecycle: launch, progress, wait, and graceful kill."""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from colab_operator.colab import ColabResult, exec_code, run_colab, upload_file
from colab_operator.config import OperatorConfig
from colab_operator.errors import ErrorClass, ExitCode, OperatorError

DEFAULT_JOBS_BASE_DIR = "/content/mlr/jobs"
DEFAULT_JOB_CWD = "/content/mlr/code"
MAX_PROGRESS_TIMEOUT_S = 60.0
GRACEFUL_STOP_EXIT_CODE = 75

_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXPORT_PREFIX_RE = re.compile(r"^export\s+(.+)$")
_LAUNCH_MARKER = "COLAB_OP_JOB_LAUNCH::"
_ALREADY_RUNNING_MARKER = "COLAB_OP_JOB_ALREADY_RUNNING::"
_PROGRESS_MARKER = "COLAB_OP_JOB_PROGRESS::"
_KILL_MARKER = "COLAB_OP_JOB_KILL::"


def validate_job_name(job: str) -> str:
    """Validate job identifier to prevent path traversal or shell injection."""
    cleaned = (job or "").strip()
    if not cleaned or ".." in cleaned or not _JOB_NAME_RE.match(cleaned):
        raise OperatorError(
            ErrorClass.GUARDRAIL,
            f"Invalid job name '{job}'. Must match [A-Za-z0-9][A-Za-z0-9._-]{{0,127}}.",
            exit_code=ExitCode.GUARDRAIL,
        )
    return cleaned


def parse_env_pairs(env_items: list[str] | None) -> dict[str, str]:
    """Parse KEY=VALUE pairs into a dictionary."""
    result: dict[str, str] = {}
    for item in env_items or ():
        if "=" not in item:
            raise OperatorError(
                ErrorClass.USAGE,
                f"Invalid --env entry '{item}'. Expected KEY=VALUE.",
            )
        key, val = item.split("=", 1)
        key = key.strip()
        if not key or not _ENV_KEY_RE.match(key):
            raise OperatorError(
                ErrorClass.USAGE,
                f"Invalid environment variable name '{key}'.",
            )
        result[key] = val
    return result


def parse_env_file(env_file: str | Path) -> dict[str, str]:
    """Parse a local KEY=VALUE env file (ignoring blank lines and `#` comments).

    Supports both raw `KEY=VALUE` and shell-style `export KEY=VALUE` lines,
    as well as matching single- or double-quoted values.
    """
    path = Path(env_file)
    if not path.is_file():
        raise OperatorError(
            ErrorClass.USAGE,
            f"Env file not found: '{path}'.",
        )
    try:
        content = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise OperatorError(
            ErrorClass.USAGE,
            f"Failed to read env file '{path}': {exc}",
        ) from exc

    result: dict[str, str] = {}
    for lineno, raw in enumerate(content.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m_export = _EXPORT_PREFIX_RE.match(line)
        if m_export:
            line = m_export.group(1).lstrip()
        if "=" not in line:
            raise OperatorError(
                ErrorClass.USAGE,
                f"Invalid env file entry at line {lineno} of '{path}'. Expected KEY=VALUE.",
            )
        key, val = line.split("=", 1)
        key = key.strip()
        if not key or not _ENV_KEY_RE.match(key):
            raise OperatorError(
                ErrorClass.USAGE,
                f"Invalid environment variable name '{key}' at line {lineno} of '{path}'.",
            )
        if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
            inner = val[1:-1]
            if "'" not in inner or "'\\''" in inner:
                val = inner.replace("'\\''", "'")
        elif len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]
        result[key] = val
    return result


def render_env_file(env_vars: Mapping[str, str]) -> str:
    """Render a POSIX shell-sourceable env file with strict single-quote escaping."""
    lines = ["# Managed by colab-operator (chmod 600)"]
    for key, val in env_vars.items():
        lines.append(f"export {key}={shlex.quote(val)}")
    return "\n".join(lines) + "\n"


def render_run_script(
    job_dir: str,
    cmd: str,
    *,
    cwd: str = DEFAULT_JOB_CWD,
    venv: str | None = None,
    has_env_file: bool = False,
) -> str:
    """Render VM-side `run.sh` for a background job.

    Guarantees:
    - Never embeds secret values from `--env` into `run.sh` (sources `job_dir/env` silently instead).
    - Exports `MLR_JOB_DIR` and `MLR_STOP_FILE="$JOB_DIR/STOP"` for cooperative shutdown.
    - Never uses `source activate`; injects `<venv>/bin` into `PATH` and sets `MLR_VENV_PYTHON`.
    - Maintains a periodic heartbeat file while the command runs.
    - Atomically records the exact exit code (including 75 for graceful STOP).
    """
    q_job_dir = shlex.quote(job_dir)
    q_cwd = shlex.quote(cwd)

    lines = [
        "#!/usr/bin/env bash",
        "set -uo pipefail",
        f"JOB_DIR={q_job_dir}",
        f"WORK_DIR={q_cwd}",
        'export MLR_JOB_DIR="$JOB_DIR"',
        'export MLR_STOP_FILE="$JOB_DIR/STOP"',
        'mkdir -p "$JOB_DIR" "$WORK_DIR"',
        'cd "$WORK_DIR"',
    ]

    if venv:
        venv_clean = venv.rstrip("/")
        q_venv_bin = shlex.quote(f"{venv_clean}/bin")
        q_venv_py = shlex.quote(f"{venv_clean}/bin/python")
        lines.extend(
            [
                f'export PATH={q_venv_bin}:"$PATH"',
                f"export MLR_VENV_PYTHON={q_venv_py}",
            ]
        )

    if has_env_file:
        lines.extend(
            [
                'if [ -f "$JOB_DIR/env" ]; then',
                "  set -a",
                '  . "$JOB_DIR/env"',
                "  set +a",
                "fi",
            ]
        )

    lines.extend(
        [
            'touch "$JOB_DIR/heartbeat"',
            "(",
            "  while true; do",
            '    touch "$JOB_DIR/heartbeat"',
            "    sleep 15",
            "  done",
            ") &",
            "HB_PID=$!",
            "cleanup_hb() {",
            '  kill "$HB_PID" 2>/dev/null || true',
            "}",
            "trap cleanup_hb EXIT",
            "set +e",
            cmd,
            "RC=$?",
            "set -e",
            'printf "%s\\n" "$RC" > "$JOB_DIR/exit_code.tmp"',
            'mv -f "$JOB_DIR/exit_code.tmp" "$JOB_DIR/exit_code"',
            'touch "$JOB_DIR/heartbeat"',
            'exit "$RC"',
        ]
    )
    return "\n".join(lines) + "\n"


def _extract_marked_json(stdout: str, marker: str, context: str) -> dict[str, Any]:
    for line in reversed((stdout or "").splitlines()):
        if marker in line:
            raw = line.split(marker, 1)[1].strip()
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError as exc:
                raise OperatorError(
                    ErrorClass.UNKNOWN,
                    f"Malformed JSON from remote {context}: {exc}",
                    raw_output=stdout,
                ) from exc
    raise OperatorError(
        ErrorClass.UNKNOWN,
        f"Missing expected output marker '{marker}' from remote {context}.",
        raw_output=stdout,
    )


def _proc_alive_helper_py() -> str:
    """Return remote Python helper checking `/proc/<pid>/stat` so zombies ('Z') are NOT treated as alive."""
    return """
def _is_proc_alive(pid):
    stat_path = f"/proc/{pid}/stat"
    if not os.path.isfile(stat_path):
        return False
    try:
        raw = open(stat_path, "r", encoding="utf-8", errors="replace").read()
        rparen = raw.rfind(")")
        if rparen == -1:
            return False
        fields = raw[rparen + 1:].strip().split()
        if not fields:
            return False
        state_char = fields[0]
        if state_char in ("Z", "X", "x"):
            return False
        return True
    except Exception:
        return False
""".strip()


def launch_job(
    session: str,
    job: str,
    cmd: str,
    *,
    cwd: str = DEFAULT_JOB_CWD,
    env_vars: Mapping[str, str] | None = None,
    env_file: str | Path | None = None,
    venv: str | None = None,
    base_dir: str = DEFAULT_JOBS_BASE_DIR,
    config: OperatorConfig | None = None,
    run_fn: Callable[..., ColabResult] = run_colab,
) -> dict[str, Any]:
    """Launch a detached background job on the Colab VM using `start_new_session=True` + `nohup`.

    - Rejects launching if the same `job` already has a live (non-zombie) process (GUARDRAIL / exit 8).
    - Uploads secrets via `colab upload` to a temporary path (contents API; never logged to colab history
      or IPython In[]), moves into `<job_dir>/env` with `chmod 600`, and deletes the local temp file in `finally`.
    - Survives client disconnect; returns immediately with `{job, session, pid, pgid, log, job_dir}`.
    """
    job_id = validate_job_name(job)
    if not cmd or not cmd.strip():
        raise OperatorError(ErrorClass.USAGE, "Job --cmd cannot be empty.")

    merged_env: dict[str, str] = {}
    if env_file is not None:
        merged_env.update(parse_env_file(env_file))
    if env_vars:
        merged_env.update(env_vars)

    job_dir = f"{base_dir.rstrip('/')}/{job_id}"
    has_env = bool(merged_env)
    run_sh = render_run_script(job_dir, cmd, cwd=cwd, venv=venv, has_env_file=has_env)
    run_sh_b64 = base64.b64encode(run_sh.encode("utf-8")).decode("ascii")

    # O-5: Upload secrets via `colab upload` (never `colab exec --env`), cleaning local temp file in finally.
    remote_upload_path = ""
    if has_env:
        remote_upload_path = f"/content/.colab_op_env_{job_id}.upload"
        env_text = render_env_file(merged_env)
        tmp_fd, tmp_local_path = tempfile.mkstemp(prefix="colab_op_env_", suffix=".env")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(env_text)
            upload_file(
                session,
                tmp_local_path,
                remote_upload_path,
                config=config,
                timeout_s=60.0,
                run_fn=run_fn,
            )
        finally:
            try:
                os.unlink(tmp_local_path)
            except OSError:
                pass

    py_launcher = f"""
import base64, json, os, shutil, subprocess, time

{_proc_alive_helper_py()}

job_dir = {job_dir!r}
os.makedirs(job_dir, exist_ok=True)

# O-6: Refuse duplicate launch if existing job process is still alive (non-zombie).
ec_existing = os.path.join(job_dir, "exit_code")
pgid_existing = os.path.join(job_dir, "pgid")
pid_existing = os.path.join(job_dir, "pid")
if not os.path.isfile(ec_existing):
    for p in (pid_existing, pgid_existing):
        if os.path.isfile(p):
            try:
                existing_id = int(open(p, encoding="utf-8").read().strip())
                if _is_proc_alive(existing_id):
                    print({_ALREADY_RUNNING_MARKER!r} + json.dumps({{"job": {job_id!r}, "pid": existing_id}}), flush=True)
                    raise SystemExit(0)
            except ValueError:
                pass

for stale in ("exit_code", "exit_code.tmp", "STOP"):
    p = os.path.join(job_dir, stale)
    if os.path.exists(p):
        os.remove(p)

run_sh_path = os.path.join(job_dir, "run.sh")
with open(run_sh_path, "wb") as fh:
    fh.write(base64.b64decode({run_sh_b64!r}))
os.chmod(run_sh_path, 0o755)

upload_path = {remote_upload_path!r}
if upload_path:
    candidates = [upload_path, os.path.abspath(upload_path.lstrip("/"))]
    found_src = next((c for c in candidates if os.path.isfile(c)), None)
    if found_src is None:
        raise FileNotFoundError(f"Uploaded env file not found at {{candidates}}")
    env_path = os.path.join(job_dir, "env")
    shutil.move(found_src, env_path)
    os.chmod(env_path, 0o600)

log_path = os.path.join(job_dir, "log")
hb_path = os.path.join(job_dir, "heartbeat")
with open(hb_path, "ab"):
    os.utime(hb_path, None)

log_fh = open(log_path, "wb")
proc = subprocess.Popen(
    ["nohup", "bash", run_sh_path],
    stdin=subprocess.DEVNULL,
    stdout=log_fh,
    stderr=subprocess.STDOUT,
    start_new_session=True,
    close_fds=True,
)
log_fh.close()
pgid = os.getpgid(proc.pid)

with open(os.path.join(job_dir, "pid"), "w", encoding="utf-8") as fh:
    fh.write(str(proc.pid) + "\\n")
with open(os.path.join(job_dir, "pgid"), "w", encoding="utf-8") as fh:
    fh.write(str(pgid) + "\\n")

payload = {{
    "job": {job_id!r},
    "session": {session!r},
    "pid": proc.pid,
    "pgid": pgid,
    "log": log_path,
    "job_dir": job_dir,
}}
print({_LAUNCH_MARKER!r} + json.dumps(payload), flush=True)
""".strip()

    res = exec_code(
        session,
        py_launcher,
        config=config,
        timeout_s=60.0,
        local_timeout_s=75.0,
        retries=1,
        run_fn=run_fn,
    )

    if _ALREADY_RUNNING_MARKER in (res.stdout or ""):
        info = _extract_marked_json(res.stdout, _ALREADY_RUNNING_MARKER, "job launch guard")
        raise OperatorError(
            ErrorClass.GUARDRAIL,
            f"Job '{job_id}' is already running on session '{session}' (pid={info.get('pid')}). "
            f"Kill it first or choose a new job name.",
            exit_code=ExitCode.GUARDRAIL,
            details=info,
        )

    return _extract_marked_json(res.stdout, _LAUNCH_MARKER, "job launch")


def job_progress(
    session: str,
    job: str,
    *,
    lines: int = 40,
    base_dir: str = DEFAULT_JOBS_BASE_DIR,
    timeout_s: float = MAX_PROGRESS_TIMEOUT_S,
    config: OperatorConfig | None = None,
    run_fn: Callable[..., ColabResult] = run_colab,
) -> dict[str, Any]:
    """Inspect a VM background job in a single short non-blocking exec (guaranteed <= 60s).

    Checks `/proc/<pid>/stat` so zombie ('Z') processes or OOM/SIGKILLed processes without an
    `exit_code` file are accurately reported as `state="exited", lost=True`.
    """
    job_id = validate_job_name(job)
    clamped_timeout = min(max(1.0, float(timeout_s)), MAX_PROGRESS_TIMEOUT_S)
    job_dir = f"{base_dir.rstrip('/')}/{job_id}"
    tail_lines = max(0, int(lines))

    py_inspect = f"""
import json, os, subprocess, time

{_proc_alive_helper_py()}

job_dir = {job_dir!r}
tail_n = {tail_lines}

if not os.path.isdir(job_dir):
    out = {{
        "job": {job_id!r},
        "session": {session!r},
        "state": "missing",
        "exit_code": None,
        "stopped_gracefully": False,
        "lost": False,
        "heartbeat_age_s": None,
        "log_tail": "",
        "gpu": None,
    }}
    print({_PROGRESS_MARKER!r} + json.dumps(out), flush=True)
else:
    exit_code = None
    ec_path = os.path.join(job_dir, "exit_code")
    if os.path.isfile(ec_path):
        try:
            exit_code = int(open(ec_path, encoding="utf-8").read().strip())
        except Exception:
            exit_code = None

    alive = False
    pid_path = os.path.join(job_dir, "pid")
    pgid_path = os.path.join(job_dir, "pgid")
    target_id = None
    for p in (pid_path, pgid_path):
        if os.path.isfile(p):
            try:
                target_id = int(open(p, encoding="utf-8").read().strip())
                break
            except Exception:
                pass
    if target_id is not None:
        alive = _is_proc_alive(target_id)

    lost = False
    if exit_code is not None:
        state = "exited"
    elif alive:
        state = "running"
    else:
        state = "exited"
        lost = True

    hb_age = None
    hb_path = os.path.join(job_dir, "heartbeat")
    if os.path.isfile(hb_path):
        hb_age = round(max(0.0, time.time() - os.path.getmtime(hb_path)), 2)

    log_tail = ""
    log_path = os.path.join(job_dir, "log")
    if os.path.isfile(log_path) and tail_n > 0:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            all_lines = fh.readlines()
        log_tail = "".join(all_lines[-tail_n:])

    gpu_info = None
    try:
        smi = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).strip()
        if smi:
            parts = [p.strip() for p in smi.splitlines()[0].split(",")]
            if len(parts) >= 2:
                gpu_info = {{"util": float(parts[0]), "mem_used": float(parts[1])}}
    except Exception:
        gpu_info = None

    out = {{
        "job": {job_id!r},
        "session": {session!r},
        "state": state,
        "exit_code": exit_code,
        "stopped_gracefully": exit_code == {GRACEFUL_STOP_EXIT_CODE},
        "lost": lost,
        "heartbeat_age_s": hb_age,
        "log_tail": log_tail,
        "gpu": gpu_info,
    }}
    print({_PROGRESS_MARKER!r} + json.dumps(out), flush=True)
""".strip()

    res = exec_code(
        session,
        py_inspect,
        config=config,
        timeout_s=clamped_timeout,
        local_timeout_s=clamped_timeout,
        retries=1,
        run_fn=run_fn,
    )
    data = _extract_marked_json(res.stdout, _PROGRESS_MARKER, "job progress")
    ec = data.get("exit_code")
    data["stopped_gracefully"] = ec == GRACEFUL_STOP_EXIT_CODE
    data.setdefault("lost", False)
    return data


def job_wait(
    session: str,
    job: str,
    *,
    poll_s: float = 300.0,
    report_every_s: float = 900.0,
    max_wait_s: float | None = None,
    lines: int = 40,
    base_dir: str = DEFAULT_JOBS_BASE_DIR,
    config: OperatorConfig | None = None,
    run_fn: Callable[..., ColabResult] = run_colab,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    stderr_stream: Any = None,
) -> dict[str, Any]:
    """Poll `job_progress` until the job exits, session is preempted (exit 5), or `max_wait_s` expires.

    - Exit code 5 (NOT_FOUND) is reserved strictly for Colab session loss/preemption.
    - If the job directory does not exist (`state == "missing"`), exits 1 (UNKNOWN) with
      `details={"state": "missing", ...}`.
    """
    err_out = stderr_stream if stderr_stream is not None else sys.stderr
    start_ts = clock_fn()
    last_report_ts = start_ts

    consecutive_transient = 0
    while True:
        try:
            info = job_progress(
                session,
                job,
                lines=lines,
                base_dir=base_dir,
                config=config,
                run_fn=run_fn,
            )
            consecutive_transient = 0
        except OperatorError as exc:
            if exc.error_class == ErrorClass.TRANSIENT and consecutive_transient < 5:
                consecutive_transient += 1
                backoff = min(30.0, 2.0 ** consecutive_transient)
                print(
                    f"[job-wait] transient error ({consecutive_transient}/5) polling '{job}': {exc.message}; retrying in {backoff:.0f}s",
                    file=err_out,
                    flush=True,
                )
                sleep_fn(backoff)
                continue
            raise

        state = info.get("state")
        if state == "exited":
            info["waited_s"] = round(max(0.0, clock_fn() - start_ts), 3)
            return info
        if state == "missing":
            raise OperatorError(
                ErrorClass.UNKNOWN,
                f"Job '{job}' directory not found on session '{session}'.",
                exit_code=ExitCode.UNKNOWN,
                details={"state": "missing", "job": job, "session": session},
            )

        elapsed = clock_fn() - start_ts
        if max_wait_s is not None and elapsed >= max_wait_s:
            raise OperatorError(
                ErrorClass.WAIT_TIMEOUT,
                f"Timed out after {elapsed:.1f}s waiting for job '{job}' on session '{session}'.",
                retryable=True,
                exit_code=ExitCode.WAIT_TIMEOUT,
            )

        now_ts = clock_fn()
        if (now_ts - last_report_ts) >= report_every_s:
            gpu = info.get("gpu")
            gpu_str = f"gpu_util={gpu['util']}% mem={gpu['mem_used']}MB" if gpu else "gpu=none"
            print(
                f"[job-wait] job={job} state={state} elapsed={int(elapsed)}s "
                f"hb_age={info.get('heartbeat_age_s')}s {gpu_str}",
                file=err_out,
                flush=True,
            )
            last_report_ts = now_ts

        sleep_for = poll_s
        if max_wait_s is not None:
            sleep_for = min(poll_s, max(0.0, max_wait_s - elapsed))
            if sleep_for <= 0:
                raise OperatorError(
                    ErrorClass.WAIT_TIMEOUT,
                    f"Timed out after {elapsed:.1f}s waiting for job '{job}' on session '{session}'.",
                    retryable=True,
                    exit_code=ExitCode.WAIT_TIMEOUT,
                )
        sleep_fn(sleep_for)


def job_kill(
    session: str,
    job: str,
    *,
    grace_s: float = 120.0,
    base_dir: str = DEFAULT_JOBS_BASE_DIR,
    config: OperatorConfig | None = None,
    run_fn: Callable[..., ColabResult] = run_colab,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Gracefully stop a VM job: touch STOP, wait up to `grace_s`, then SIGTERM/SIGKILL process group."""
    job_id = validate_job_name(job)
    job_dir = f"{base_dir.rstrip('/')}/{job_id}"

    py_touch_stop = f"""
import json, os

job_dir = {job_dir!r}
os.makedirs(job_dir, exist_ok=True)
stop_path = os.path.join(job_dir, "STOP")
with open(stop_path, "w", encoding="utf-8") as fh:
    fh.write("STOP\\n")
print({_KILL_MARKER!r} + json.dumps({{"stop_touched": True, "stop_path": stop_path}}), flush=True)
""".strip()

    exec_code(
        session,
        py_touch_stop,
        config=config,
        timeout_s=60.0,
        local_timeout_s=60.0,
        retries=1,
        run_fn=run_fn,
    )

    start_ts = clock_fn()
    while True:
        prog = job_progress(
            session,
            job_id,
            lines=5,
            base_dir=base_dir,
            config=config,
            run_fn=run_fn,
        )
        if prog.get("state") in ("exited", "missing"):
            return {
                "job": job_id,
                "session": session,
                "killed": True,
                "signal_used": "STOP",
                "exit_code": prog.get("exit_code"),
                "stopped_gracefully": prog.get("exit_code") == GRACEFUL_STOP_EXIT_CODE,
            }
        elapsed = clock_fn() - start_ts
        if elapsed >= grace_s:
            break
        sleep_fn(min(5.0, max(0.0, grace_s - elapsed)))

    py_force_kill = f"""
import json, os, signal, time

{_proc_alive_helper_py()}

job_dir = {job_dir!r}
pgid_path = os.path.join(job_dir, "pgid")
signal_used = "NONE"
if os.path.isfile(pgid_path):
    pgid = int(open(pgid_path, encoding="utf-8").read().strip())
    try:
        os.killpg(pgid, signal.SIGTERM)
        signal_used = "SIGTERM"
    except ProcessLookupError:
        pass
    deadline = time.time() + 10.0
    while time.time() < deadline:
        if not _is_proc_alive(pgid):
            break
        time.sleep(0.5)
    else:
        try:
            os.killpg(pgid, signal.SIGKILL)
            signal_used = "SIGKILL"
        except ProcessLookupError:
            pass

exit_code = None
ec_path = os.path.join(job_dir, "exit_code")
if os.path.isfile(ec_path):
    try:
        exit_code = int(open(ec_path, encoding="utf-8").read().strip())
    except Exception:
        pass

print({_KILL_MARKER!r} + json.dumps({{"signal_used": signal_used, "exit_code": exit_code}}), flush=True)
""".strip()

    res = exec_code(
        session,
        py_force_kill,
        config=config,
        timeout_s=60.0,
        local_timeout_s=60.0,
        retries=1,
        run_fn=run_fn,
    )
    info = _extract_marked_json(res.stdout, _KILL_MARKER, "job kill")
    return {
        "job": job_id,
        "session": session,
        "killed": True,
        "signal_used": info.get("signal_used", "SIGTERM"),
        "exit_code": info.get("exit_code"),
        "stopped_gracefully": info.get("exit_code") == GRACEFUL_STOP_EXIT_CODE,
    }
