"""Shared subprocess JSON runner for calling sibling skills without Python imports."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from colab_ml_runner.errors import EXIT_TO_ERROR_CLASS, ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import redact_and_truncate_tail, redact_argv
from colab_ml_runner.observability import STDERR_TAIL_MAX_BYTES, get_current_observer, infer_tool_and_op

if TYPE_CHECKING:
    from colab_ml_runner.observability import RunObserver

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
    observer: "RunObserver | None" = None,
    tool: str | None = None,
    op: str | None = None,
) -> dict[str, Any]:
    """Run a skill CLI with `--json`, parse stdout JSON, and raise RunnerError on failure."""
    env = build_clean_env(env_extra)
    obs = observer if observer is not None else get_current_observer()
    inferred_tool, inferred_op = infer_tool_and_op(argv)
    eff_tool = tool or inferred_tool
    eff_op = op or inferred_op
    t0 = time.monotonic()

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
        dur_ms = (time.monotonic() - t0) * 1000.0
        if obs is not None:
            obs.record_subproc(
                tool=eff_tool,
                op=eff_op,
                argv=argv,
                dur_ms=dur_ms,
                rc=None,
                ok=False,
                err_class=ErrorClass.UNKNOWN.value,
                retryable=False,
                stderr=str(exc),
                env=env_extra,
            )
        raise RunnerError(
            ErrorClass.UNKNOWN,
            f"Executable not found: {argv[0]}",
            exit_code=ExitCode.UNKNOWN,
        ) from exc
    except subprocess.TimeoutExpired as exc:
        dur_ms = (time.monotonic() - t0) * 1000.0
        raw_stderr = exc.stderr if exc.stderr is not None else exc.output
        stderr_tail = redact_and_truncate_tail(raw_stderr, max_bytes=STDERR_TAIL_MAX_BYTES, env=env_extra)
        if obs is not None:
            obs.record_subproc(
                tool=eff_tool,
                op=eff_op,
                argv=argv,
                dur_ms=dur_ms,
                rc=None,
                ok=False,
                err_class=ErrorClass.TRANSIENT.value,
                retryable=True,
                stderr=raw_stderr,
                env=env_extra,
                meta={"timeout_s": timeout_s, "timed_out": True},
            )
        red_head = " ".join(redact_argv(argv[:6], env_extra))
        raise RunnerError(
            ErrorClass.TRANSIENT,
            f"Subprocess timed out after {timeout_s:.0f}s: {red_head}",
            exit_code=ExitCode.TRANSIENT,
            retryable=True,
            details={"timeout_s": timeout_s, "stderr_tail": stderr_tail} if stderr_tail else {"timeout_s": timeout_s},
        ) from exc

    dur_ms = (time.monotonic() - t0) * 1000.0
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
        if obs is not None:
            obs.record_subproc(
                tool=eff_tool,
                op=eff_op,
                argv=argv,
                dur_ms=dur_ms,
                rc=0,
                ok=True,
                stderr=stderr,
                env=env_extra,
            )
        data = payload.get("data")
        return data if isinstance(data, dict) else {"value": data}

    if payload and payload.get("ok") is False:
        err = payload.get("error") or {}
        err_cls = err.get("class") or EXIT_TO_ERROR_CLASS.get(proc.returncode, ErrorClass.UNKNOWN).value
        msg = err.get("message") or stderr or f"Command failed with exit code {proc.returncode}"
        retryable = bool(err.get("retryable", False))
        code = proc.returncode if proc.returncode in range(1, 11) else int(ExitCode.UNKNOWN)
        details = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if obs is not None:
            obs.record_subproc(
                tool=eff_tool,
                op=eff_op,
                argv=argv,
                dur_ms=dur_ms,
                rc=proc.returncode,
                ok=False,
                err_class=str(err_cls),
                retryable=retryable,
                stderr=stderr or msg,
                env=env_extra,
            )
        raise RunnerError(
            err_cls,
            msg,
            exit_code=code,
            retryable=retryable,
            details=details,
        )

    if proc.returncode == 0 and payload is None:
        if obs is not None:
            obs.record_subproc(
                tool=eff_tool,
                op=eff_op,
                argv=argv,
                dur_ms=dur_ms,
                rc=0,
                ok=False,
                err_class=ErrorClass.UNKNOWN.value,
                retryable=False,
                stderr=stderr or stdout[:512],
                env=env_extra,
                meta={"invalid_json": True},
            )
        raise RunnerError(
            ErrorClass.UNKNOWN,
            f"Skill command returned exit 0 without valid JSON stdout: {stdout[:200]}",
            exit_code=ExitCode.UNKNOWN,
        )

    err_cls_enum = EXIT_TO_ERROR_CLASS.get(proc.returncode, ErrorClass.UNKNOWN)
    retryable_flag = err_cls_enum == ErrorClass.TRANSIENT
    if obs is not None:
        obs.record_subproc(
            tool=eff_tool,
            op=eff_op,
            argv=argv,
            dur_ms=dur_ms,
            rc=proc.returncode,
            ok=False,
            err_class=err_cls_enum.value,
            retryable=retryable_flag,
            stderr=stderr or stdout,
            env=env_extra,
        )
    raise RunnerError(
        err_cls_enum,
        stderr or stdout or f"Subprocess failed with exit code {proc.returncode}",
        exit_code=proc.returncode if proc.returncode in range(1, 11) else int(ExitCode.UNKNOWN),
        retryable=retryable_flag,
    )
