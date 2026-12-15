"""Fail-fast smoke checks (Step A): local PREFLIGHT smoke (0 CU) and VM smoke before large input pulls."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.failure_policy import compute_signature

SMOKE_TAIL_LINES = 40
VM_SMOKE_JOB = "mlr-smoke"


def _tail(text: str, n: int = SMOKE_TAIL_LINES) -> str:
    lines = (text or "").splitlines()
    return "\n".join(lines[-n:])


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=30,
                check=False,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def default_local_runner(
    cmd: str,
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_s: float,
) -> tuple[int | None, str, bool]:
    """Run *cmd* through the platform shell; return ``(returncode, combined_output, timed_out)``.

    On timeout the whole process tree is killed (``taskkill /T`` on Windows, process group on POSIX).
    """
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": dict(env),
        "shell": True,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        out, _ = proc.communicate(timeout=timeout_s)
        return proc.returncode, out or "", False
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, _ = proc.communicate(timeout=30)
        except Exception:
            out = ""
        return None, out or "", True


LocalRunner = Callable[..., tuple[int | None, str, bool]]


def run_local_smoke(
    cmd: str,
    *,
    cwd: Path,
    timeout_min: float,
    runner: LocalRunner | None = None,
    base_env: Mapping[str, str] | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run the host-side PREFLIGHT smoke command; raise a non-retryable GUARDRAIL error on failure."""
    env = dict(base_env if base_env is not None else os.environ)
    env["MLR_SMOKE"] = "1"
    env["MLR_SMOKE_MODE"] = "local"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    run = runner or default_local_runner
    t0 = clock_fn()
    rc, output, timed_out = run(cmd, cwd=cwd, env=env, timeout_s=max(1.0, float(timeout_min) * 60.0))
    duration = clock_fn() - t0
    tail = _tail(output)
    result: dict[str, Any] = {
        "mode": "local",
        "cmd": cmd,
        "cwd": str(cwd),
        "exit_code": rc,
        "timed_out": timed_out,
        "duration_s": round(duration, 3),
    }
    if timed_out:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Local smoke timed out after {timeout_min} min (0 CU spent; no GPU acquired).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={**result, "tail": tail},
        )
    if rc != 0:
        signature, _strong, exc_line = compute_signature(rc, tail)
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Local smoke failed (rc={rc}) — fix before spending CU: {exc_line or 'see tail'}",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={**result, "tail": tail, "signature": signature, "exception": exc_line},
        )
    return result


def build_vm_smoke_env(
    *,
    run_id: str,
    inputs_map: Mapping[str, str],
    mlr_root: str,
    ckpt_dir: str,
    scratch_dir: str,
    code_sha: str | None = None,
    code_rev: str | None = None,
) -> dict[str, str]:
    """Environment for the VM smoke job (mirrors the step env exposed by `mlr_step.py`, minus secrets)."""
    env: dict[str, str] = {
        "MLR_SMOKE": "1",
        "MLR_SMOKE_MODE": "vm",
        "MLR_RUN_ID": run_id,
        "MLR_OUT": f"{mlr_root}/smoke/{run_id}",
        "MLR_CKPT_DIR": ckpt_dir,
        "MLR_SCRATCH_DIR": scratch_dir,
        "MLR_INPUTS_JSON": json.dumps(dict(inputs_map), ensure_ascii=False),
        "HF_HUB_OFFLINE": "1",
        "HF_DATASETS_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "PYTHONUNBUFFERED": "1",
    }
    if code_sha:
        env["MLR_CODE_SHA"] = code_sha
    if code_rev is not None:
        env["MLR_CODE_REV"] = str(code_rev)
    for alias, path in inputs_map.items():
        env[f"MLR_INPUT_{alias}"] = path
    return env


def build_vm_smoke_cmd(cmd: str, *, venv_path: str | None, out_dir: str) -> str:
    """Wrap the user smoke command: ensure `$MLR_OUT` exists and the venv's bin dir is first on PATH."""
    prefix = f"mkdir -p {shlex.quote(out_dir)}"
    if venv_path:
        venv_bin = f"{venv_path.rstrip('/')}/bin"
        prefix += f" && export PATH={shlex.quote(venv_bin)}:\"$PATH\" && export VIRTUAL_ENV={shlex.quote(venv_path)}"
    return f"{prefix} && {cmd}"


def raise_vm_smoke_failure(*, exit_code: Any, tail: str, cmd: str, timed_out: bool = False) -> None:
    signature, _strong, exc_line = compute_signature(exit_code if isinstance(exit_code, int) else None, tail)
    details = {
        "mode": "vm",
        "cmd": cmd,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "tail": _tail(tail),
        "signature": signature,
        "exception": exc_line,
    }
    if timed_out:
        msg = "VM smoke timed out — aborting before pulling large inputs."
    else:
        msg = f"VM smoke failed (rc={exit_code}) — aborting before pulling large inputs: {exc_line or 'see tail'}"
    raise RunnerError(ErrorClass.GUARDRAIL, msg, exit_code=ExitCode.GUARDRAIL, retryable=False, details=details)


__all__ = [
    "VM_SMOKE_JOB",
    "LocalRunner",
    "build_vm_smoke_cmd",
    "build_vm_smoke_env",
    "default_local_runner",
    "raise_vm_smoke_failure",
    "run_local_smoke",
]
