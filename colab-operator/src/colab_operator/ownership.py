"""Allocation ownership, sibling-config endpoint discovery, orphan assessment, and account locking."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from colab_operator.config import parse_duration
from colab_operator.errors import ErrorClass, ExitCode, OperatorError
from colab_operator.usage import UsageInfo

SIBLING_CONFIGS_ENV = "COLAB_OPERATOR_SIBLING_CONFIGS"
SIBLING_CONFIG_DIR_ENV = "COLAB_OPERATOR_SIBLING_CONFIG_DIR"
ACCOUNT_LOCK_ENV = "COLAB_OPERATOR_ACCOUNT_LOCK"
ACCOUNT_LOCK_TIMEOUT_ENV = "COLAB_OPERATOR_ACCOUNT_LOCK_TIMEOUT"

DEFAULT_SIBLING_RECHECK_S = 3.0
DEFAULT_ACCOUNT_LOCK_POLL_S = 0.2
# Default account lock wait timeout (660s `colab new` timeout + 30s headroom); single source of truth.
DEFAULT_ACCOUNT_LOCK_TIMEOUT_S = 690.0

_SKIP_DIR_FILENAMES: frozenset[str] = frozenset({"settings.json"})


@dataclass(frozen=True)
class SiblingEndpoint:
    """An active session endpoint discovered from a sibling `colab --config` JSON file."""

    endpoint: str
    session_name: str
    config_path: str


@dataclass(frozen=True)
class OrphanAssessment:
    """Result of evaluating backend sessions and usage after a TRANSIENT `colab new` error."""

    orphan_suspected: bool
    post_keys: frozenset[tuple[str, str]]
    new_sessions: frozenset[tuple[str, str]]
    known_new_siblings: frozenset[tuple[str, str]]
    new_unknown: frozenset[tuple[str, str]]
    active_sibling_endpoints: dict[str, SiblingEndpoint]
    baseline_assignments: int
    active_assignments: int | None
    expected_max_assignments: int
    assignments_increased: bool


def _norm_path_key(path: str | Path) -> str:
    expanded = os.path.expanduser(str(path).strip())
    try:
        resolved = os.path.realpath(expanded)
    except OSError:
        resolved = os.path.abspath(expanded)
    return os.path.normcase(resolved)


def default_colab_cli_config_path(home: Path | None = None) -> Path:
    """Return the default `google-colab-cli` session state JSON path (`~/.config/colab-cli/sessions.json`)."""
    base = home if home is not None else Path.home()
    return base / ".config" / "colab-cli" / "sessions.json"


def _default_colab_cli_config_key() -> str:
    return _norm_path_key(default_colab_cli_config_path())


def parse_sibling_configs_env(raw: str | None) -> list[Path]:
    """Parse `os.pathsep`-delimited sibling config paths from `COLAB_OPERATOR_SIBLING_CONFIGS`."""
    if not raw or not raw.strip():
        return []
    return [Path(item.strip()) for item in raw.split(os.pathsep) if item.strip()]


def resolve_account_lock_path(
    account_lock: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve optional local account lock path from CLI arg or `COLAB_OPERATOR_ACCOUNT_LOCK`."""
    if account_lock is not None and str(account_lock).strip():
        return Path(os.path.expanduser(str(account_lock).strip()))
    env_map = env if env is not None else os.environ
    raw_env = env_map.get(ACCOUNT_LOCK_ENV, "").strip()
    if raw_env:
        return Path(os.path.expanduser(raw_env))
    return None


def resolve_account_lock_timeout_s(
    account_lock_timeout: str | int | float | None = None,
    *,
    env: Mapping[str, str] | None = None,
    default: float = DEFAULT_ACCOUNT_LOCK_TIMEOUT_S,
) -> float:
    """Resolve account lock wait timeout in seconds.

    Precedence: explicit argument > `COLAB_OPERATOR_ACCOUNT_LOCK_TIMEOUT` > `default` (690s).
    Accepts numeric seconds or duration strings (e.g. '690s', '15m', '0s') and validates >= 0.
    """
    if account_lock_timeout is not None:
        return parse_duration(account_lock_timeout)
    env_map = env if env is not None else os.environ
    raw_env = env_map.get(ACCOUNT_LOCK_TIMEOUT_ENV)
    if raw_env is not None and raw_env.strip():
        try:
            return parse_duration(raw_env)
        except OperatorError as exc:
            raise OperatorError(
                ErrorClass.USAGE,
                f"Invalid {ACCOUNT_LOCK_TIMEOUT_ENV}='{raw_env.strip()}': {exc.message}",
                exit_code=ExitCode.USAGE,
            ) from exc
    return parse_duration(default)


def _resolve_sibling_dir(
    sibling_config_dir: str | Path | None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    if sibling_config_dir is not None and str(sibling_config_dir).strip():
        return Path(os.path.expanduser(str(sibling_config_dir).strip()))
    env_map = env if env is not None else os.environ
    raw_dir = env_map.get(SIBLING_CONFIG_DIR_ENV, "").strip()
    if raw_dir:
        return Path(os.path.expanduser(raw_dir))
    return None


def _build_exclude_key(exclude_config: str | Path | None) -> str:
    if exclude_config is not None and str(exclude_config).strip():
        return _norm_path_key(exclude_config)
    return _default_colab_cli_config_key()


def has_sibling_config_sources(
    sibling_configs: Sequence[str | Path] | None = None,
    sibling_config_dir: str | Path | None = None,
    *,
    exclude_config: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if any sibling config file or directory source is configured (even if not yet created)."""
    if _resolve_sibling_dir(sibling_config_dir, env=env) is not None:
        return True
    exclude_key = _build_exclude_key(exclude_config)
    env_map = env if env is not None else os.environ
    candidates: list[str | Path] = []
    if sibling_configs:
        candidates.extend(sibling_configs)
    candidates.extend(parse_sibling_configs_env(env_map.get(SIBLING_CONFIGS_ENV)))
    for raw_path in candidates:
        text = str(raw_path).strip()
        if not text:
            continue
        if _norm_path_key(text) != exclude_key:
            return True
    return False


def resolve_sibling_config_paths(
    sibling_configs: Sequence[str | Path] | None = None,
    sibling_config_dir: str | Path | None = None,
    *,
    exclude_config: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Collect deduplicated sibling `colab --config` paths, excluding this process's own config.

    Combines explicit `sibling_configs`, `COLAB_OPERATOR_SIBLING_CONFIGS` (`os.pathsep`-delimited),
    and `*.json` files inside `sibling_config_dir` / `COLAB_OPERATOR_SIBLING_CONFIG_DIR`
    (skipping `settings.json`). Safe to call dynamically on every check.
    """
    env_map = env if env is not None else os.environ
    exclude_key = _build_exclude_key(exclude_config)

    resolved: list[Path] = []
    seen_keys: set[str] = {exclude_key}

    def _add(path_obj: Path) -> None:
        key = _norm_path_key(path_obj)
        if key in seen_keys:
            return
        seen_keys.add(key)
        resolved.append(path_obj)

    explicit_items: list[str | Path] = []
    if sibling_configs:
        explicit_items.extend(sibling_configs)
    explicit_items.extend(parse_sibling_configs_env(env_map.get(SIBLING_CONFIGS_ENV)))

    for item in explicit_items:
        text = str(item).strip()
        if not text:
            continue
        _add(Path(os.path.expanduser(text)))

    dir_path = _resolve_sibling_dir(sibling_config_dir, env=env_map)
    if dir_path is not None:
        try:
            entries = sorted(dir_path.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            entries = []
        for entry in entries:
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue
            if entry.suffix.lower() != ".json":
                continue
            if entry.name.lower() in _SKIP_DIR_FILENAMES:
                continue
            _add(entry)

    return resolved


def _is_marked_orphan(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return False


def _is_valid_sibling_claim(info: SiblingEndpoint | None) -> bool:
    if info is None:
        return False
    sess = (info.session_name or "").strip()
    return bool(sess and sess != "?")


def _extract_endpoints_from_payload(
    data: Any,
    config_path: str,
    out: dict[str, SiblingEndpoint],
) -> None:
    def _record(
        item: Any,
        *,
        fallback_name: str = "",
        require_explicit_name: bool = True,
    ) -> None:
        if not isinstance(item, Mapping):
            return
        if _is_marked_orphan(item.get("orphan")):
            return
        raw_ep = item.get("endpoint")
        if not isinstance(raw_ep, str):
            return
        ep = raw_ep.strip()
        if not ep:
            return
        if "name" in item:
            raw_name = item.get("name")
            if not isinstance(raw_name, str):
                return
            sess_name = raw_name.strip()
        elif not require_explicit_name:
            sess_name = fallback_name.strip()
        else:
            return
        if not sess_name or sess_name == "?":
            return
        out.setdefault(
            ep,
            SiblingEndpoint(endpoint=ep, session_name=sess_name, config_path=config_path),
        )

    if isinstance(data, Mapping):
        sessions_node = data.get("sessions")
        is_sessions_wrapper = (
            isinstance(sessions_node, list)
            or (
                isinstance(sessions_node, Mapping)
                and not isinstance(sessions_node.get("endpoint"), str)
            )
        )
        if is_sessions_wrapper:
            if isinstance(sessions_node, Mapping):
                for key, val in sessions_node.items():
                    key_str = str(key).strip()
                    if not key_str or key_str == "?":
                        continue
                    _record(val, fallback_name=key_str, require_explicit_name=False)
            elif isinstance(sessions_node, list):
                for val in sessions_node:
                    _record(val, require_explicit_name=True)
            # Never inspect arbitrary non-session sibling keys (e.g. "metadata") in a wrapper document.
            return

        # Top-level google-colab-cli StateStore map: {session_name: SessionState(name=..., endpoint=...)}
        for key, val in data.items():
            key_str = str(key).strip()
            if not key_str or key_str == "?":
                continue
            _record(val, require_explicit_name=True)
    elif isinstance(data, list):
        for val in data:
            _record(val, require_explicit_name=True)


def read_sibling_endpoints(
    config_paths: Sequence[str | Path],
    *,
    exclude_config: str | Path | None = None,
) -> dict[str, SiblingEndpoint]:
    """Read known active endpoints from sibling `colab --config` JSON files.

    Gracefully ignores missing, unreadable, temporarily locked, empty, or malformed JSON files.
    Never reads or exposes runtime auth tokens.
    """
    exclude_key = _build_exclude_key(exclude_config)
    endpoints: dict[str, SiblingEndpoint] = {}

    for raw_path in config_paths:
        text = str(raw_path).strip()
        if not text:
            continue
        path = Path(os.path.expanduser(text))
        if _norm_path_key(path) == exclude_key:
            continue
        try:
            raw_content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not raw_content or raw_content.isspace():
            continue
        try:
            parsed = json.loads(raw_content)
        except (ValueError, TypeError):
            continue
        _extract_endpoints_from_payload(parsed, str(path), endpoints)

    return endpoints


def read_session_endpoint_from_config(
    config_path: str | Path | None,
    session_name: str,
) -> str | None:
    """Best-effort lookup of a specific named session's endpoint from a local `colab --config` JSON."""
    if config_path is None or not str(config_path).strip() or not session_name.strip():
        return None
    path = Path(os.path.expanduser(str(config_path).strip()))
    try:
        raw_content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if not raw_content or raw_content.isspace():
        return None
    try:
        parsed = json.loads(raw_content)
    except (ValueError, TypeError):
        return None
    extracted: dict[str, SiblingEndpoint] = {}
    _extract_endpoints_from_payload(parsed, str(path), extracted)
    target = session_name.strip()
    for ep, info in extracted.items():
        if info.session_name == target:
            return ep
    return None


def assess_transient_orphan(
    post_sessions: Sequence[Mapping[str, Any]],
    post_usage: UsageInfo | None,
    *,
    baseline_session_keys: set[tuple[str, str]] | frozenset[tuple[str, str]],
    baseline_assignments: int,
    sibling_endpoints: Mapping[str, SiblingEndpoint],
) -> OrphanAssessment:
    """Assess whether backend state after a TRANSIENT `colab new` error indicates an unknown orphan.

    - Known named sibling endpoints appearing as `[?] <endpoint>` are excluded from `new_unknown`.
    - Only valid named sibling endpoints actually observed as active on the backend count toward
      `accounted_post_sessions` (stale entries and unnamed/orphan entries never mask real orphans).
    - `expected_max_assignments = max(baseline_assignments, len(survived_baseline | known_new_siblings))`
      prevents both double-counting (when a sibling starts between `sessions` and `usage` sampling)
      and under-counting (when a sibling starts between `usage` and `sessions` sampling).
    - True unknown `[?] <endpoint>` sessions and unexplained assignment increases always trigger
      `orphan_suspected=True`.
    """
    baseline_set = set(baseline_session_keys)
    post_keys: set[tuple[str, str]] = {
        (str(s.get("name", "")), str(s.get("endpoint", "")))
        for s in post_sessions
    }
    survived_baseline = post_keys & baseline_set
    new_sessions = post_keys - baseline_set

    known_new_siblings: set[tuple[str, str]] = {
        (name, ep)
        for name, ep in new_sessions
        if name == "?" and ep and _is_valid_sibling_claim(sibling_endpoints.get(ep))
    }
    new_unknown = new_sessions - known_new_siblings

    accounted_post_sessions = survived_baseline | known_new_siblings
    expected_max_assignments = max(baseline_assignments, len(accounted_post_sessions))
    active_assignments = post_usage.active_assignments if post_usage is not None else None
    assignments_increased = (
        active_assignments is not None
        and active_assignments > expected_max_assignments
    )
    orphan_suspected = bool(new_unknown or assignments_increased)

    active_siblings: dict[str, SiblingEndpoint] = {
        ep: sibling_endpoints[ep]
        for name, ep in sorted(post_keys)
        if name == "?" and ep and _is_valid_sibling_claim(sibling_endpoints.get(ep))
    }

    return OrphanAssessment(
        orphan_suspected=orphan_suspected,
        post_keys=frozenset(post_keys),
        new_sessions=frozenset(new_sessions),
        known_new_siblings=frozenset(known_new_siblings),
        new_unknown=frozenset(new_unknown),
        active_sibling_endpoints=active_siblings,
        baseline_assignments=baseline_assignments,
        active_assignments=active_assignments,
        expected_max_assignments=expected_max_assignments,
        assignments_increased=assignments_increased,
    )


def evaluate_recheck_orphan(
    initial: OrphanAssessment,
    recheck_sessions: Sequence[Mapping[str, Any]],
    recheck_usage: UsageInfo,
    *,
    baseline_session_keys: set[tuple[str, str]] | frozenset[tuple[str, str]],
    baseline_assignments: int,
    sibling_endpoints: Mapping[str, SiblingEndpoint],
) -> tuple[OrphanAssessment, frozenset[tuple[str, str]]]:
    """Re-evaluate orphan state on recheck while refusing to clear unclaimed initial unknown endpoints.

    An initially observed unknown endpoint `X` may only be cleared if `X` is now claimed by a valid
    named sibling config. If `recheck_sessions` transiently returns empty while `X` remains unclaimed,
    fail closed and preserve `orphan_suspected=True` with `X` in `new_unknown`.
    """
    recheck = assess_transient_orphan(
        recheck_sessions,
        recheck_usage,
        baseline_session_keys=baseline_session_keys,
        baseline_assignments=baseline_assignments,
        sibling_endpoints=sibling_endpoints,
    )
    unclaimed_initial_unknown: frozenset[tuple[str, str]] = frozenset(
        (name, ep)
        for name, ep in initial.new_unknown
        if not (name == "?" and ep and _is_valid_sibling_claim(sibling_endpoints.get(ep)))
    )
    if not unclaimed_initial_unknown:
        return recheck, frozenset()

    combined_unknown = frozenset(recheck.new_unknown | unclaimed_initial_unknown)
    preserved = OrphanAssessment(
        orphan_suspected=True,
        post_keys=recheck.post_keys,
        new_sessions=frozenset(recheck.new_sessions | unclaimed_initial_unknown),
        known_new_siblings=recheck.known_new_siblings,
        new_unknown=combined_unknown,
        active_sibling_endpoints=recheck.active_sibling_endpoints,
        baseline_assignments=recheck.baseline_assignments,
        active_assignments=recheck.active_assignments,
        expected_max_assignments=recheck.expected_max_assignments,
        assignments_increased=recheck.assignments_increased,
    )
    return preserved, unclaimed_initial_unknown


def _try_lock_nonblocking(fh: Any) -> bool:
    if sys.platform == "win32":
        import msvcrt

        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    else:
        import fcntl

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


def _unlock_file(fh: Any) -> None:
    if sys.platform == "win32":
        import msvcrt

        with contextlib.suppress(OSError):
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def account_file_lock(
    lock_path: str | Path | None,
    *,
    timeout_s: float = DEFAULT_ACCOUNT_LOCK_TIMEOUT_S,
    poll_s: float = DEFAULT_ACCOUNT_LOCK_POLL_S,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Iterator[None]:
    """Acquire an OS-level advisory file lock around a short critical section (e.g. `colab new`).

    Automatically released by the OS if the owning process crashes. No-op when `lock_path` is None.
    """
    if lock_path is None or not str(lock_path).strip():
        yield
        return

    path = Path(os.path.expanduser(str(lock_path).strip()))
    path.parent.mkdir(parents=True, exist_ok=True)

    fh = path.open("a+b")
    locked = False
    try:
        with contextlib.suppress(OSError):
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\x00")
                fh.flush()

        start_ts = clock_fn()
        step_s = max(0.01, float(poll_s))
        limit_s = max(0.0, float(timeout_s))

        while True:
            if _try_lock_nonblocking(fh):
                locked = True
                break
            elapsed = max(0.0, clock_fn() - start_ts)
            if elapsed >= limit_s:
                raise OperatorError(
                    ErrorClass.TRANSIENT,
                    f"Timed out after {elapsed:.1f}s waiting for account lock '{path}'.",
                    retryable=True,
                    exit_code=ExitCode.TRANSIENT,
                    details={
                        "account_lock_timeout": True,
                        "lock_path": str(path),
                        "waited_s": round(elapsed, 3),
                    },
                )
            sleep_fn(min(step_s, limit_s - elapsed))

        yield
    finally:
        if locked:
            _unlock_file(fh)
        with contextlib.suppress(OSError):
            fh.close()
