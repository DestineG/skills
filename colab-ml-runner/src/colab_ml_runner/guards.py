"""Safety guardrails: exp-branch checks, path isolation, and secret redaction."""

from __future__ import annotations

import re
from typing import Any, Mapping

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError

VALID_GPUS = frozenset({"T4", "L4", "G4", "A100", "H100"})
ALLOWED_DRIVE_PREFIXES = ("cache/", "runs/", "outputs/", "ckpt/", "snapshots/")
_SECRET_NAME_RE = re.compile(r"(TOKEN|SECRET|KEY|PASSWORD)", re.IGNORECASE)
_TASK_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


def validate_exp_branch(branch: str) -> None:
    """Enforce that experiments only run on `exp/*` branches (G2)."""
    if not branch or not branch.startswith("exp/") or len(branch) <= 4:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Refusing to run on non-experiment branch '{branch}'. "
            "Switch to an 'exp/*' branch or pass --create-branch.",
            exit_code=ExitCode.GUARDRAIL,
            details={"branch": branch},
        )


def validate_vm_path(path: str, *, label: str = "VM path") -> None:
    """Reject `/content/drive` paths and path traversal on the Colab VM."""
    if not path or not path.strip():
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"{label} cannot be empty.",
            exit_code=ExitCode.GUARDRAIL,
        )
    norm = path.strip().replace("\\", "/")
    if norm == "/content/drive" or norm.startswith("/content/drive/"):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"{label} '{path}' points inside /content/drive (forbidden; use local SSD + rclone).",
            exit_code=ExitCode.GUARDRAIL,
        )
    parts = [p for p in norm.split("/") if p]
    if ".." in parts:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"{label} '{path}' contains path traversal ('..').",
            exit_code=ExitCode.GUARDRAIL,
        )


def validate_drive_path(path: str, *, label: str = "Drive path") -> None:
    """Ensure Drive writes stay inside the allowed colab_hub/ subdirectories (R5)."""
    if not path or not path.strip():
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"{label} cannot be empty.",
            exit_code=ExitCode.GUARDRAIL,
        )
    norm = path.strip().replace("\\", "/").lstrip("/")
    parts = [p for p in norm.split("/") if p]
    if ".." in parts:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"{label} '{path}' contains path traversal ('..').",
            exit_code=ExitCode.GUARDRAIL,
        )
    if not any(norm.startswith(prefix) for prefix in ALLOWED_DRIVE_PREFIXES):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"{label} '{path}' is outside allowed Drive roots {ALLOWED_DRIVE_PREFIXES}.",
            exit_code=ExitCode.GUARDRAIL,
            details={"path": path, "allowed": list(ALLOWED_DRIVE_PREFIXES)},
        )


def validate_gpu_priority(gpus: list[str]) -> list[str]:
    """Validate GPU names against the strict whitelist."""
    if not gpus:
        raise RunnerError(
            ErrorClass.USAGE,
            "gpu_priority must contain at least one GPU name.",
            exit_code=ExitCode.USAGE,
        )
    cleaned: list[str] = []
    for raw in gpus:
        name = raw.strip().upper()
        if name not in VALID_GPUS:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Invalid GPU name '{raw}'; allowed values: {sorted(VALID_GPUS)}.",
                exit_code=ExitCode.GUARDRAIL,
            )
        if name not in cleaned:
            cleaned.append(name)
    return cleaned


def validate_task_name(task: str) -> str:
    if not _TASK_RE.match(task):
        raise RunnerError(
            ErrorClass.USAGE,
            f"Invalid task name '{task}'; must match {_TASK_RE.pattern}.",
            exit_code=ExitCode.USAGE,
        )
    return task


def make_run_key(task: str, commit_short: str) -> str:
    return f"{task}-{commit_short[:12]}"


def make_run_id(task: str, commit_short: str, gpu: str | None = None) -> str:
    """Stable run_id independent of GPU so cross-GPU resumes/handovers never split outputs/."""
    _ = gpu  # GPU history is recorded in manifest.gpu / manifest.attempts, never in run_id.
    return f"{task}-{commit_short[:12]}"


def is_secret_key(name: str) -> bool:
    return bool(_SECRET_NAME_RE.search(name))


def redact_env(env: Mapping[str, Any]) -> dict[str, str]:
    """Redact values of any env var matching TOKEN|SECRET|KEY|PASSWORD."""
    out: dict[str, str] = {}
    for k, v in env.items():
        out[str(k)] = "***" if is_secret_key(str(k)) else str(v)
    return out


def redact_text_secrets(text: str, env: Mapping[str, str] | None = None) -> str:
    """Replace known secret values and inline KEY=VALUE secrets in text."""
    result = text
    if env:
        for k, v in env.items():
            if v and is_secret_key(k):
                result = result.replace(v, "***")
    # Also redact inline assignments like HF_TOKEN=abc123
    result = re.sub(
        r"(\b[A-Za-z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD)[A-Za-z0-9_]*=)([^\s'\"`]+)",
        r"\1***",
        result,
        flags=re.IGNORECASE,
    )
    return result
