"""Safety guardrails: exp-branch checks, path isolation, and secret redaction."""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError

VALID_GPUS = frozenset({"T4", "L4", "G4", "A100", "H100"})
ALLOWED_DRIVE_PREFIXES = ("cache/", "runs/", "outputs/", "ckpt/", "snapshots/")
_SECRET_NAME_RE = re.compile(r"(TOKEN|SECRET|KEY|PASSWORD)", re.IGNORECASE)
_TASK_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_URL_USERPASS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+):([^\s/]+)@")
_URL_USER_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+)@")
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([^\s'\"`,;}\]]+)")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(['\"]?authorization['\"]?\s*[:=]\s*['\"]?(?:(?:bearer|basic|token)\s+)?)([^\s'\"`,;}\]]+)"
)
_INLINE_SECRET_EQ_RE = re.compile(
    r"(\b[A-Za-z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD)[A-Za-z0-9_]*\s*=\s*)(?:'[^']*'|\"[^\"]*\"|[^\s'\"`,;}\]]+)",
    re.IGNORECASE,
)
_JSON_SECRET_KV_RE = re.compile(
    r"(['\"][A-Za-z0-9_-]*(?:TOKEN|SECRET|KEY|PASSWORD)[A-Za-z0-9_-]*['\"]\s*:\s*['\"])([^'\"]+)(['\"])",
    re.IGNORECASE,
)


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
    """Replace known secret values, proxy URL credentials, Authorization/Bearer tokens, and inline KEY=VALUE secrets."""
    if not text:
        return ""
    result = text
    if env:
        # Replace longer secret values first so substrings do not leave partial matches
        secret_vals = sorted(
            {str(v) for k, v in env.items() if v and is_secret_key(str(k))},
            key=len,
            reverse=True,
        )
        for val in secret_vals:
            result = result.replace(val, "***")
    # Redact proxy / URL credentials (e.g. http://user:pass@host or https://token@host)
    result = _URL_USERPASS_RE.sub(r"\1***:***@", result)
    result = _URL_USER_RE.sub(r"\1***@", result)
    # Redact Bearer tokens and Authorization headers
    result = _BEARER_RE.sub(r"\1***", result)
    result = _AUTH_HEADER_RE.sub(r"\1***", result)
    # Redact inline assignments like HF_TOKEN=abc123 or "api_key": "xyz"
    result = _INLINE_SECRET_EQ_RE.sub(r"\1***", result)
    result = _JSON_SECRET_KV_RE.sub(r"\1***\3", result)
    return result


def redact_and_truncate_tail(
    text: str | bytes | None,
    *,
    max_bytes: int,
    max_lines: int | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Redact secrets FIRST, then keep trailing lines and cap UTF-8 byte length to `max_bytes`."""
    if text is None:
        return ""
    raw = text.decode("utf-8", errors="replace") if isinstance(text, bytes) else str(text)
    if not raw:
        return ""
    cleaned = redact_text_secrets(raw, env)
    if max_lines is not None and max_lines > 0:
        lines = cleaned.splitlines()
        if len(lines) > max_lines:
            cleaned = "\n".join(lines[-max_lines:])
    if max_bytes <= 0:
        return ""
    encoded = cleaned.encode("utf-8")
    if len(encoded) <= max_bytes:
        return cleaned
    tail_bytes = encoded[-max_bytes:]
    idx = 0
    while idx < len(tail_bytes) and (tail_bytes[idx] & 0xC0) == 0x80:
        idx += 1
    return tail_bytes[idx:].decode("utf-8", errors="replace")


def redact_argv(
    argv: Sequence[str],
    env: Mapping[str, str] | None = None,
    *,
    exec_code_max_chars: int = 120,
) -> list[str]:
    """Redact sensitive arguments in subprocess argv before logging.

    - `--env-file <path>` -> `--env-file <env-file:redacted>`
    - `exec -c <code>` / `exec --code <code>` -> redacted & capped to <= 120 chars
    - Proxy URL credentials, Bearer/Authorization, and TOKEN/SECRET/KEY/PASSWORD values redacted
    """
    tokens = [str(a) for a in argv]
    has_exec = "exec" in tokens
    out: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--env-file":
            out.append(tok)
            if i + 1 < n:
                out.append("<env-file:redacted>")
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("--env-file="):
            out.append("--env-file=<env-file:redacted>")
            i += 1
            continue
        if has_exec and tok in ("-c", "--code"):
            out.append(tok)
            if i + 1 < n:
                code_clean = redact_text_secrets(tokens[i + 1], env).replace("\r\n", "\\n").replace("\n", "\\n")
                if len(code_clean) > exec_code_max_chars:
                    code_clean = code_clean[: max(0, exec_code_max_chars - 3)] + "..."
                out.append(code_clean)
                i += 2
                continue
            i += 1
            continue
        if has_exec and (tok.startswith("--code=") or tok.startswith("-c=")):
            prefix, raw_val = tok.split("=", 1)
            code_clean = redact_text_secrets(raw_val, env).replace("\r\n", "\\n").replace("\n", "\\n")
            if len(code_clean) > exec_code_max_chars:
                code_clean = code_clean[: max(0, exec_code_max_chars - 3)] + "..."
            out.append(f"{prefix}={code_clean}")
            i += 1
            continue
        if tok.startswith("-") and "=" not in tok and is_secret_key(tok):
            out.append(tok)
            if i + 1 < n:
                out.append("***")
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("-") and "=" in tok:
            flag, val = tok.split("=", 1)
            if is_secret_key(flag):
                out.append(f"{flag}=***")
            else:
                out.append(f"{flag}={redact_text_secrets(val, env)}")
            i += 1
            continue
        out.append(redact_text_secrets(tok, env))
        i += 1
    return out
