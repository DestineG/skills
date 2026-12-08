"""Shared subprocess JSON runner for calling sibling skills without Python imports."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from colab_ml_runner.errors import EXIT_TO_ERROR_CLASS, ErrorClass, ExitCode, RunnerError

SKILLS_ROOT = Path(__file__).resolve().parents[4]


def build_clean_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build subprocess environment with UTF-8, NO_COLOR, and no nested VIRTUAL_ENV."""
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    if extra:
        for k, v in extra.items():
            if v is not None:
                env[k] = v
    return env


def run_json_skill_cmd(
    argv: Sequence[str],
    *,
    timeout_s: float = 600.0,
    env_extra: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Run a skill CLI with `--json`, parse stdout JSON, and raise RunnerError on failure."""
    env = build_clean_env(env_extra)
    try:
        proc = runner(
            list(argv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env=env,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RunnerError(
            ErrorClass.UNKNOWN,
            f"Executable not found: {argv[0]}",
            exit_code=ExitCode.UNKNOWN,
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RunnerError(
            ErrorClass.TRANSIENT,
            f"Subprocess timed out after {timeout_s:.0f}s: {' '.join(argv[:6])}",
            exit_code=ExitCode.TRANSIENT,
            retryable=True,
        ) from exc

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()

    payload: dict[str, Any] | None = None
    if stdout:
        # Take last JSON line if any stray preamble occurred, or parse full stdout
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            for line in reversed(stdout.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            payload = parsed
                            break
                    except json.JSONDecodeError:
                        continue

    if proc.returncode == 0 and payload and payload.get("ok") is True:
        data = payload.get("data")
        return data if isinstance(data, dict) else {"value": data}

    if payload and payload.get("ok") is False:
        err = payload.get("error") or {}
        err_cls = err.get("class") or EXIT_TO_ERROR_CLASS.get(proc.returncode, ErrorClass.UNKNOWN).value
        msg = err.get("message") or stderr or f"Command failed with exit code {proc.returncode}"
        retryable = bool(err.get("retryable", False))
        code = proc.returncode if proc.returncode in range(1, 11) else int(ExitCode.UNKNOWN)
        details = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        raise RunnerError(
            err_cls,
            msg,
            exit_code=code,
            retryable=retryable,
            details=details,
        )

    if proc.returncode == 0 and payload is None:
        raise RunnerError(
            ErrorClass.UNKNOWN,
            f"Skill command returned exit 0 without valid JSON stdout: {stdout[:200]}",
            exit_code=ExitCode.UNKNOWN,
        )

    err_cls_enum = EXIT_TO_ERROR_CLASS.get(proc.returncode, ErrorClass.UNKNOWN)
    raise RunnerError(
        err_cls_enum,
        stderr or stdout or f"Subprocess failed with exit code {proc.returncode}",
        exit_code=proc.returncode if proc.returncode in range(1, 11) else int(ExitCode.UNKNOWN),
        retryable=(err_cls_enum == ErrorClass.TRANSIENT),
    )
