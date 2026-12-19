"""Subprocess wrapper for google-colab-cli with proxy isolation, UTF-8, retries, and session helpers."""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from colab_operator.config import OperatorConfig, load_config
from colab_operator.errors import (
    ErrorClass,
    ExitCode,
    OperatorError,
    classify_error,
    decode_subprocess_output,
)

DEFAULT_NO_PROXY_ENTRIES = ("localhost", "127.0.0.1", "::1")
MANAGED_SESSION_PREFIXES = ("mlr-", "prep-")
EXEC_RC_MARKER = "__COLAB_OP_RC__="

DEFAULT_LIST_SESSIONS_TIMEOUT_S = 60.0
DEFAULT_LIST_SESSIONS_RETRIES = 2

# Tightly bounded timeouts for `stop_session` so pre-stop/verify/usage probes never starve `colab stop`
# and default worst-case runtime (15 + 81 + 83 + 15 = 194s) stays well below outer 240s budgets.
PRE_STOP_LIST_TIMEOUT_S = 15.0
PRE_STOP_LIST_RETRIES = 0
STOP_COMMAND_TIMEOUT_S = 40.0
STOP_COMMAND_RETRIES = 1
VERIFY_STOP_LIST_TIMEOUT_S = 15.0
VERIFY_STOP_LIST_RETRIES = 0
POST_STOP_USAGE_TIMEOUT_S = 15.0
POST_STOP_USAGE_RETRIES = 0

# Session list output patterns (tolerates column reordering, optional/extra columns, `Key: Value` pipe records,
# and `name: endpoint` headers; fails closed on ambiguous/error lines).
_EMPTY_SESSIONS_RE = re.compile(
    r"^(?:\[colab\]\s*)?no\s+(?:active\s+)?sessions?"
    r"(?:\s+(?:found|running|active)(?:\s+on\s+(?:the\s+)?server)?)?\.?$",
    re.IGNORECASE,
)
_SESSION_BANNER_OR_WARNING_RE = re.compile(
    r"^(?:"
    r"\[colab\]\s+(?:checking|fetching|listing)\s+(?:active\s+)?sessions?\b.*|"
    r"(?:\[colab\]\s+)?active\s+sessions?(?:\s*\(\d+\))?\s*:?\s*$|"
    r"(?:\[colab\]\s+)?warning\s*:.*"
    r")$",
    re.IGNORECASE,
)
_SESSION_FETCH_ERROR_WARNING_RE = re.compile(
    r"(?:failed\s+to\s+(?:fetch|list|query|load|get)|http\s+\d{3}\b|timed\s*out|connection\s*(?:error|refused|reset|lost))",
    re.IGNORECASE,
)
_COLAB_PREFIX_RE = re.compile(r"^\[colab\]\s+", re.IGNORECASE)
_BRACKET_SESSION_HEAD_RE = re.compile(r"^\[(?P<name>[^\]]+)\]\s+(?P<endpoint>\S+)$")
_COLON_SESSION_HEAD_RE = re.compile(
    r"^(?P<name>\?|[A-Za-z0-9][A-Za-z0-9._-]*)\s*:\s+(?P<endpoint>\S+)$"
)
_META_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,39}$")
_ENDPOINT_TOKEN_RE = re.compile(r"^(?:[a-z]-[a-z]-|ep[_-]|https?://)\S+$", re.IGNORECASE)
_NON_SESSION_COLON_PREFIXES: frozenset[str] = frozenset(
    {
        "error",
        "warning",
        "info",
        "debug",
        "status",
        "note",
        "hint",
        "usage",
        "traceback",
        "detail",
        "details",
        "message",
        "total",
        "count",
        "active",
        "current",
        "http",
        "https",
        "session",
        "name",
        "session_name",
        "endpoint",
        "hardware",
        "gpu",
        "accelerator",
        "shape",
        "machine_shape",
        "variant",
        "runtime",
        "region",
    }
)
_SESSION_IDENTITY_KEYS: frozenset[str] = frozenset(
    {"session", "name", "session_name", "endpoint"}
)
_KNOWN_SESSION_META_KEYS: frozenset[str] = frozenset(
    {
        "hardware",
        "gpu",
        "accelerator",
        "shape",
        "machine_shape",
        "machine shape",
        "variant",
        "runtime",
    }
)
_KV_RECORD_HEAD_KEYS: frozenset[str] = (
    _SESSION_IDENTITY_KEYS | _KNOWN_SESSION_META_KEYS | {"status", "region", "id"}
)


@dataclass(frozen=True)
class ColabResult:
    """Captured output from a single `colab` CLI invocation."""

    args: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_s: float
    attempts: int


def _merge_no_proxy(existing: str | None) -> str:
    entries: list[str] = []
    seen: set[str] = set()
    if existing:
        for item in existing.split(","):
            cleaned = item.strip()
            if cleaned and cleaned.lower() not in seen:
                entries.append(cleaned)
                seen.add(cleaned.lower())
    for required in DEFAULT_NO_PROXY_ENTRIES:
        if required.lower() not in seen:
            entries.append(required)
            seen.add(required.lower())
    return ",".join(entries)


def build_subprocess_env(
    config: OperatorConfig,
    *,
    env_extra: Mapping[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated subprocess environment without mutating os.environ.

    - Removes VIRTUAL_ENV to avoid nested venv conflicts.
    - Forces PYTHONIOENCODING=utf-8 and NO_COLOR=1.
    - Injects HTTP_PROXY/HTTPS_PROXY when configured.
    - Always guarantees NO_PROXY includes localhost, 127.0.0.1, ::1.
    """
    env = dict(base_env if base_env is not None else os.environ)
    env.pop("VIRTUAL_ENV", None)

    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"

    if config.proxy:
        env["HTTP_PROXY"] = config.proxy
        env["HTTPS_PROXY"] = config.proxy
        env["http_proxy"] = config.proxy
        env["https_proxy"] = config.proxy

    no_proxy_val = _merge_no_proxy(env.get("NO_PROXY") or env.get("no_proxy"))
    env["NO_PROXY"] = no_proxy_val
    env["no_proxy"] = no_proxy_val

    if env_extra:
        env.update(env_extra)

    return env


def build_colab_cmd(config: OperatorConfig, subcmd_args: Sequence[str]) -> list[str]:
    """Assemble the full `colab` CLI argv with global options placed before the subcommand."""
    cmd = [config.colab_bin]
    if config.auth:
        cmd.extend(["--auth", config.auth])
    if config.colab_config:
        cmd.extend(["--config", config.colab_config])
    cmd.extend(str(arg) for arg in subcmd_args)
    return cmd


def run_colab(
    args: Sequence[str],
    *,
    config: OperatorConfig | None = None,
    timeout_s: float = 120.0,
    input_text: str | None = None,
    env_extra: Mapping[str, str] | None = None,
    retries: int = 2,
    retry_backoff_s: float = 1.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> ColabResult:
    """Execute `colab <args>` with hard local timeout, proxy env isolation, and TRANSIENT retry.

    - Retries up to `retries` times on TRANSIENT errors (default: 2 retries -> 3 attempts).
    - Never retries AUTH errors (raises immediately with ExitCode.AUTH).
    """
    cfg = config if config is not None else load_config()
    cmd = build_colab_cmd(cfg, args)
    sub_env = build_subprocess_env(cfg, env_extra=env_extra)

    max_attempts = max(1, retries + 1)
    start_total = time.monotonic()

    for attempt in range(1, max_attempts + 1):
        try:
            proc = runner(
                cmd,
                input=input_text.encode("utf-8") if input_text is not None else None,
                capture_output=True,
                timeout=timeout_s,
                env=sub_env,
                check=False,
            )
        except FileNotFoundError as exc:
            raise OperatorError(
                ErrorClass.UNKNOWN,
                f"colab binary not found: '{cfg.colab_bin}'",
                retryable=False,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            stderr_text = decode_subprocess_output(exc.stderr) if exc.stderr else ""
            if attempt < max_attempts:
                sleep_fn(retry_backoff_s * attempt)
                continue
            raise OperatorError(
                ErrorClass.TRANSIENT,
                f"colab command timed out after {timeout_s:.1f}s: {' '.join(args)}",
                retryable=True,
                raw_output=stderr_text,
            ) from exc

        stdout_text = decode_subprocess_output(proc.stdout)
        stderr_text = decode_subprocess_output(proc.stderr)

        if proc.returncode == 0:
            return ColabResult(
                args=list(args),
                returncode=0,
                stdout=stdout_text,
                stderr=stderr_text,
                duration_s=time.monotonic() - start_total,
                attempts=attempt,
            )

        classified = classify_error(stderr_text, stdout_text, proc.returncode)
        if classified.error_class == ErrorClass.AUTH:
            raise OperatorError(
                ErrorClass.AUTH,
                classified.message,
                retryable=False,
                exit_code=ExitCode.AUTH,
                raw_output=stderr_text or stdout_text,
            )

        if classified.error_class == ErrorClass.TRANSIENT and attempt < max_attempts:
            sleep_fn(retry_backoff_s * attempt)
            continue

        raise OperatorError(
            classified.error_class,
            classified.message,
            retryable=classified.retryable,
            exit_code=classified.exit_code,
            raw_output=stderr_text or stdout_text,
        )

    raise OperatorError(ErrorClass.UNKNOWN, "Unexpected retry loop termination")


def _parse_session_line(line: str) -> dict[str, Any] | None:
    """Parse a single `colab sessions` line with flexible header and pipe-separated Key: Value columns.

    Handles:
    - `[name] <endpoint> | Key: Value | ...` (with optional leading `[colab]` prefix)
    - `Session: <name> | Endpoint: <endpoint> | Key: Value | ...` (all Key: Value pipe columns in any order)
    - `<name>: <endpoint> | Key: Value | ...` (when endpoint is a recognized endpoint token)
    """
    candidate = _COLAB_PREFIX_RE.sub("", line, count=1).strip()
    if not candidate:
        return None

    parts = [part.strip() for part in candidate.split("|")]
    head = parts[0]
    meta_parts = parts[1:]
    if not head:
        return None

    meta: dict[str, str] = {}
    for segment in meta_parts:
        if not segment or ":" not in segment:
            return None
        raw_key, raw_val = segment.split(":", 1)
        clean_key = raw_key.strip()
        if not clean_key or not _META_KEY_RE.match(clean_key):
            return None
        meta[clean_key.lower()] = raw_val.strip()

    bracket_match = _BRACKET_SESSION_HEAD_RE.match(head)
    if bracket_match:
        name = bracket_match.group("name").strip()
        endpoint = bracket_match.group("endpoint").strip()
        if not name or name.lower() == "colab" or not endpoint:
            return None
    elif ":" in head:
        raw_head_key, raw_head_val = head.split(":", 1)
        head_key_clean = raw_head_key.strip()
        head_key_lower = head_key_clean.lower()
        head_val_clean = raw_head_val.strip()

        is_kv_record = (
            head_key_lower in _KV_RECORD_HEAD_KEYS
            or any(k in meta for k in _SESSION_IDENTITY_KEYS)
        )
        if is_kv_record:
            if not meta or not head_key_clean or not _META_KEY_RE.match(head_key_clean):
                return None
            all_fields: dict[str, str] = {head_key_lower: head_val_clean, **meta}
            name = (
                all_fields.get("session")
                or all_fields.get("name")
                or all_fields.get("session_name")
                or ""
            ).strip()
            endpoint = (all_fields.get("endpoint") or "").strip()
            if (
                not name
                or name.lower() == "colab"
                or not endpoint
                or any(ch.isspace() for ch in endpoint)
            ):
                return None
            meta = {k: v for k, v in all_fields.items() if k not in _SESSION_IDENTITY_KEYS}
        else:
            colon_match = _COLON_SESSION_HEAD_RE.match(head)
            if not colon_match:
                return None
            name = colon_match.group("name").strip()
            endpoint = colon_match.group("endpoint").strip()
            if not name or name.lower() in _NON_SESSION_COLON_PREFIXES or not endpoint:
                return None
            if not _ENDPOINT_TOKEN_RE.match(endpoint):
                return None
    else:
        return None

    hw = meta.get("hardware") or meta.get("gpu") or meta.get("accelerator") or ""
    shape = meta.get("shape") or meta.get("machine_shape") or meta.get("machine shape") or ""
    variant = meta.get("variant") or meta.get("runtime") or ""

    orphan = name == "?"
    managed_prefix = (
        next((p for p in MANAGED_SESSION_PREFIXES if name.startswith(p)), None)
        if not orphan
        else None
    )
    extra_fields = {k: v for k, v in meta.items() if k not in _KNOWN_SESSION_META_KEYS}
    record: dict[str, Any] = {
        "name": name,
        "endpoint": endpoint,
        "gpu": hw,
        "shape": shape,
        "variant": variant,
        "managed_prefix": managed_prefix,
        "orphan": orphan,
    }
    if "status" in extra_fields:
        record["status"] = extra_fields["status"]
    if extra_fields:
        record["extra"] = extra_fields
    return record


def parse_sessions_output(stdout: str) -> list[dict[str, Any]]:
    """Parse `colab sessions` output into structured session records (fail-closed on format drift).

    Supports:
        [mlr-x] <endpoint> | Hardware: H100 | Shape: Standard | Variant: GPU
        [colab] [mlr-x] <endpoint> | Hardware: H100
        [?] <endpoint> | Variant: GPU | Hardware: T4 | Region: us-central1
        Session: mlr-x | Endpoint: <endpoint> | Hardware: H100
        mlr-x: <endpoint> | Hardware: H100

    - Tolerates reordered, omitted, or extra pipe-separated `Key: Value` columns.
    - Checks live session lines before benign banners so `[colab] [name] <ep>` is never skipped.
    - Strictly matches genuine empty-sessions notices and rejects error/status text such as
      `No session data available: HTTP 503`.
    - Fails closed by raising `OperatorError(ErrorClass.UNKNOWN, retryable=False)` on non-empty
      unparseable output so `stop --verify` can never falsely report a live VM as stopped.
    """
    text = (stdout or "").strip()
    if not text:
        return []

    sessions: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    unparsed_lines: list[str] = []
    saw_empty_notice = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _EMPTY_SESSIONS_RE.match(line):
            saw_empty_notice = True
            continue

        parsed = _parse_session_line(line)
        if parsed is not None:
            key = (parsed["name"], parsed["endpoint"])
            if key not in seen_keys:
                seen_keys.add(key)
                sessions.append(parsed)
            continue

        if _SESSION_BANNER_OR_WARNING_RE.match(line) and not _SESSION_FETCH_ERROR_WARNING_RE.search(
            line
        ):
            continue

        unparsed_lines.append(line)

    if unparsed_lines:
        raise OperatorError(
            ErrorClass.UNKNOWN,
            f"Failed to parse `colab sessions` output ({len(unparsed_lines)} unrecognized line(s)): "
            f"{unparsed_lines[0]!r}",
            retryable=False,
            raw_output=text,
            details={"unparsed_lines": unparsed_lines},
        )

    if not sessions and not saw_empty_notice:
        raise OperatorError(
            ErrorClass.UNKNOWN,
            "Failed to parse `colab sessions` output: non-empty output contained neither active "
            f"sessions nor an empty-sessions notice. Raw output: {text!r}",
            retryable=False,
            raw_output=text,
        )

    return sessions


def list_sessions(
    config: OperatorConfig | None = None,
    *,
    timeout_s: float = DEFAULT_LIST_SESSIONS_TIMEOUT_S,
    retries: int = DEFAULT_LIST_SESSIONS_RETRIES,
    run_fn: Callable[..., ColabResult] = run_colab,
) -> list[dict[str, Any]]:
    """Run `colab sessions` and return parsed active sessions."""
    res = run_fn(["sessions"], config=config, timeout_s=timeout_s, retries=retries)
    return parse_sessions_output(res.stdout)


def exec_code(
    session: str,
    code: str,
    *,
    config: OperatorConfig | None = None,
    timeout_s: float = 60.0,
    local_timeout_s: float | None = None,
    env_vars: Sequence[str] | None = None,
    retries: int = 1,
    run_fn: Callable[..., ColabResult] = run_colab,
) -> ColabResult:
    """Execute Python/IPython code on a Colab session with explicit `--timeout`."""
    args: list[str] = ["exec", "-s", session, "--timeout", str(timeout_s)]
    if env_vars:
        for item in env_vars:
            args.extend(["--env", item])

    hard_timeout = local_timeout_s if local_timeout_s is not None else max(timeout_s + 30.0, 90.0)
    return run_fn(
        args,
        config=config,
        timeout_s=hard_timeout,
        input_text=code,
        retries=retries,
    )


def wrap_exec_with_rc(code: str) -> str:
    """Wrap user Python code so remote exceptions / sys.exit(N) emit `__COLAB_OP_RC__=<rc>`."""
    return (
        "import sys as _co_sys, traceback as _co_tb\n"
        "_co_rc = 0\n"
        "try:\n"
        f"    exec(compile({code!r}, '<colab-operator-exec>', 'exec'), globals())\n"
        "except SystemExit as _co_e:\n"
        "    if _co_e.code is None:\n"
        "        _co_rc = 0\n"
        "    elif isinstance(_co_e.code, int):\n"
        "        _co_rc = _co_e.code\n"
        "    else:\n"
        "        print(_co_e.code, file=_co_sys.stderr, flush=True)\n"
        "        _co_rc = 1\n"
        "except BaseException:\n"
        "    _co_tb.print_exc()\n"
        "    _co_rc = 1\n"
        "finally:\n"
        f"    print(f'{EXEC_RC_MARKER}{{_co_rc}}', flush=True)\n"
    )


def exec_code_checked(
    session: str,
    code: str,
    *,
    config: OperatorConfig | None = None,
    timeout_s: float = 60.0,
    local_timeout_s: float | None = None,
    env_vars: Sequence[str] | None = None,
    retries: int = 1,
    run_fn: Callable[..., ColabResult] = run_colab,
) -> ColabResult:
    """Execute Python code on Colab and propagate remote exceptions / sys.exit(N) via RC marker.

    Fixes colab-cli 0.8.0 behavior where `colab exec` always exits 0 even on remote errors.
    """
    wrapped = wrap_exec_with_rc(code)
    res = exec_code(
        session,
        wrapped,
        config=config,
        timeout_s=timeout_s,
        local_timeout_s=local_timeout_s,
        env_vars=env_vars,
        retries=retries,
        run_fn=run_fn,
    )

    rc: int | None = None
    cleaned_lines: list[str] = []
    for line in (res.stdout or "").splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(EXEC_RC_MARKER):
            raw_rc = stripped[len(EXEC_RC_MARKER) :].strip()
            try:
                rc = int(raw_rc)
            except ValueError:
                rc = None
            continue
        cleaned_lines.append(line)

    cleaned_stdout = "".join(cleaned_lines)

    if rc is None:
        raise OperatorError(
            ErrorClass.UNKNOWN,
            "Remote exec did not emit completion marker (__COLAB_OP_RC__); execution may have crashed or been interrupted.",
            retryable=False,
            raw_output=res.stdout or res.stderr,
        )

    if rc != 0:
        raise OperatorError(
            ErrorClass.UNKNOWN,
            f"Remote code exited with non-zero code {rc}",
            retryable=False,
            raw_output=res.stderr or cleaned_stdout,
            details={"remote_returncode": rc, "stdout": cleaned_stdout, "stderr": res.stderr},
        )

    return ColabResult(
        args=res.args,
        returncode=0,
        stdout=cleaned_stdout,
        stderr=res.stderr,
        duration_s=res.duration_s,
        attempts=res.attempts,
    )


def upload_file(
    session: str,
    local_path: str,
    remote_path: str,
    *,
    config: OperatorConfig | None = None,
    timeout_s: float = 60.0,
    run_fn: Callable[..., ColabResult] = run_colab,
) -> ColabResult:
    """Upload a local file to a Colab session via `colab upload` (contents API, content not logged to history)."""
    return run_fn(
        ["upload", "-s", session, local_path, remote_path],
        config=config,
        timeout_s=timeout_s,
        retries=1,
    )


def stop_session(
    session: str,
    *,
    config: OperatorConfig | None = None,
    verify: bool = True,
    retries: int = 5,
    poll_interval_s: float = 2.0,
    expected_endpoint: str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    run_fn: Callable[..., ColabResult] = run_colab,
) -> dict[str, Any]:
    """Stop a Colab session idempotently and optionally verify removal via `sessions` + `usage`.

    When `verify=True`, records the target session's endpoint before stopping (from `expected_endpoint`,
    live `list_sessions`, or local `--colab-config`) and verifies that BOTH `session` name AND that
    endpoint have disappeared (catching VMs whose local name was removed while still billing as `[?]`).

    Raises OperatorError (non-zero exit) if `verify=True` and the session/endpoint is still active after retries.
    """
    target_endpoints: set[str] = set()
    if verify:
        if expected_endpoint and expected_endpoint.strip():
            target_endpoints.add(expected_endpoint.strip())
        else:
            from colab_operator.ownership import (
                default_colab_cli_config_path,
                read_session_endpoint_from_config,
            )

            try:
                explicit_cfg = (
                    config.colab_config.strip()
                    if config is not None and config.colab_config and config.colab_config.strip()
                    else ""
                )
                local_cfg_path: str | Path = (
                    explicit_cfg if explicit_cfg else default_colab_cli_config_path()
                )
                cfg_ep = read_session_endpoint_from_config(local_cfg_path, session)
                if cfg_ep:
                    target_endpoints.add(cfg_ep)
            except Exception:
                pass

        if not target_endpoints:
            try:
                pre_active = list_sessions(
                    config=config,
                    timeout_s=PRE_STOP_LIST_TIMEOUT_S,
                    retries=PRE_STOP_LIST_RETRIES,
                    run_fn=run_fn,
                )
                for item in pre_active:
                    if item.get("name") == session and isinstance(item.get("endpoint"), str):
                        ep = item["endpoint"].strip()
                        if ep:
                            target_endpoints.add(ep)
            except Exception as pre_exc:
                if isinstance(pre_exc, OperatorError) and pre_exc.error_class == ErrorClass.AUTH:
                    raise

    already_gone = False
    try:
        run_fn(
            ["stop", "-s", session],
            config=config,
            timeout_s=STOP_COMMAND_TIMEOUT_S,
            retries=STOP_COMMAND_RETRIES,
        )
    except OperatorError as exc:
        if exc.error_class == ErrorClass.NOT_FOUND:
            already_gone = True
        else:
            raise

    verified = not verify
    last_active: list[dict[str, Any]] = []
    if verify:
        total_attempts = max(1, retries)
        for attempt in range(total_attempts):
            try:
                active = list_sessions(
                    config=config,
                    timeout_s=VERIFY_STOP_LIST_TIMEOUT_S,
                    retries=VERIFY_STOP_LIST_RETRIES,
                    run_fn=run_fn,
                )
            except OperatorError as verify_exc:
                if (
                    verify_exc.error_class == ErrorClass.TRANSIENT
                    and attempt + 1 < total_attempts
                ):
                    sleep_fn(poll_interval_s)
                    continue
                raise
            last_active = active
            name_present = any(s.get("name") == session for s in active)
            endpoint_present = bool(
                target_endpoints
                and any(
                    isinstance(s.get("endpoint"), str)
                    and s["endpoint"].strip() in target_endpoints
                    for s in active
                )
            )
            if not name_present and not endpoint_present:
                verified = True
                break
            if attempt + 1 < total_attempts:
                sleep_fn(poll_interval_s)

    usage_after: dict[str, Any] | None = None
    try:
        from colab_operator.usage import get_usage

        usage_after = get_usage(
            config=config,
            timeout_s=POST_STOP_USAGE_TIMEOUT_S,
            retries=POST_STOP_USAGE_RETRIES,
            run_fn=run_fn,
        ).to_dict()
    except OperatorError as exc:
        if exc.error_class == ErrorClass.AUTH:
            raise
        usage_after = None

    result: dict[str, Any] = {
        "session": session,
        "stopped": True,
        "already_gone": already_gone,
        "verified": verified,
        "active_assignments": usage_after["active_assignments"] if usage_after else None,
        "usage_after": usage_after,
    }

    if verify and not verified:
        surviving = [
            s
            for s in last_active
            if s.get("name") == session
            or (
                target_endpoints
                and isinstance(s.get("endpoint"), str)
                and s["endpoint"].strip() in target_endpoints
            )
        ]
        surviving_endpoints = [
            str(s["endpoint"]).strip()
            for s in surviving
            if isinstance(s.get("endpoint"), str) and str(s["endpoint"]).strip()
        ]
        if surviving_endpoints:
            result["endpoint"] = surviving_endpoints[0]
            result["surviving_endpoints"] = surviving_endpoints
        if surviving:
            result["surviving_sessions"] = surviving
        raise OperatorError(
            ErrorClass.TRANSIENT,
            f"Session '{session}' is still listed as active after {retries} verification retries.",
            retryable=True,
            exit_code=ExitCode.TRANSIENT,
            details=result,
        )

    return result


def stop_orphans(
    prefix: str,
    *,
    exclude: Sequence[str] | None = None,
    config: OperatorConfig | None = None,
    verify: bool = True,
    retries: int = 5,
    poll_interval_s: float = 2.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    run_fn: Callable[..., ColabResult] = run_colab,
) -> dict[str, Any]:
    """Stop all active sessions matching `prefix` except those listed in `exclude`.

    - Reports unnamed `[?]` sessions under `unstoppable_orphans` (cannot be stopped via `colab stop`).
    - Raises OperatorError (non-zero exit) if any matched session fails to stop/verify.
    """
    if not prefix or not prefix.strip():
        raise OperatorError(
            ErrorClass.GUARDRAIL,
            "Refusing to stop orphans with an empty --prefix",
        )
    excluded_set = set(exclude or ())
    active = list_sessions(config=config, run_fn=run_fn)

    unstoppable_orphans = [s for s in active if s.get("orphan") or s["name"] == "?"]
    matched_records = [
        s
        for s in active
        if not s.get("orphan")
        and s["name"] != "?"
        and s["name"].startswith(prefix)
        and s["name"] not in excluded_set
    ]
    matched = [s["name"] for s in matched_records]

    stopped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for rec in matched_records:
        name = rec["name"]
        try:
            res = stop_session(
                name,
                config=config,
                verify=verify,
                retries=retries,
                poll_interval_s=poll_interval_s,
                expected_endpoint=rec.get("endpoint"),
                sleep_fn=sleep_fn,
                run_fn=run_fn,
            )
            stopped.append(res)
        except OperatorError as exc:
            failed.append(
                {
                    "session": name,
                    "error_class": exc.error_class.value,
                    "message": exc.message,
                }
            )

    result = {
        "prefix": prefix,
        "excluded": sorted(excluded_set),
        "matched": matched,
        "stopped": stopped,
        "failed": failed,
        "unstoppable_orphans": unstoppable_orphans,
    }

    if failed:
        raise OperatorError(
            ErrorClass.TRANSIENT,
            f"Failed to stop {len(failed)} orphan session(s): {[f['session'] for f in failed]}",
            retryable=True,
            exit_code=ExitCode.TRANSIENT,
            details=result,
        )

    return result
