"""Opt-in HOLDING & Commit-Only Hot-Patch policy, request protocol, and 6 reproducibility gates (Step B / A').

Architecture A' invariants:
- The main runner process stays alive in ``RunState.HOLDING`` as the SOLE owner of the VM (reusing all
  5 teardown layers). No detached watchdogs or breakaway processes are spawned.
- ``colab-ml-runner patch`` and ``colab-ml-runner release`` NEVER touch the Colab VM directly; they
  validate locally (and upload the new git-archived code tar to Drive for ``patch``) and atomically write
  a request file into ``runs/<run_key>/``.
- The main process claims request files serially via ``os.replace`` in the same loop iteration as its
  timeout (``max(dt_mono, dt_iso)``), budget/balance, and ``ABORT`` checks — eliminating handoff races.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.failure_policy import compute_signature
from colab_ml_runner.smoke import SMOKE_TAIL_LINES, LocalRunner, default_local_runner
from colab_ml_runner.state import RunState, StateStore, _is_pid_alive, utc_now_iso
from colab_ml_runner.wait_event import LISTENER_HEARTBEAT_MAX_AGE_S, active_listeners

HOLD_POLICIES: tuple[str, ...] = ("teardown", "hold")
DEFAULT_ON_STEP_FAIL = "teardown"
DEFAULT_HOLD_TIMEOUT_MIN = 10.0
MAX_HOLD_TIMEOUT_MIN = 15.0
DEFAULT_HOLD_MIN_PROVISION_S = 300.0
MAX_HOLDS_PER_RUN = 1
HOLD_POLL_INTERVAL_S = 5.0
HIGH_SCARCITY_GPUS: frozenset[str] = frozenset({"H100", "G4", "A100"})

PATCH_REQUEST_FILENAME = "PATCH_REQUEST.json"
RELEASE_REQUEST_FILENAME = "RELEASE_REQUEST.json"

_CUDA_HW_FAULT_RE = re.compile(
    r"(?:"
    r"CUDA error:\s*(?:unspecified launch failure|an illegal instruction|uncorrectable ECC|device-side assert)|"
    r"\bXid\b|"
    r"ECC error|"
    r"GPU has fallen off the bus|"
    r"nvidia-smi[^\n]*failed"
    r")",
    re.IGNORECASE,
)

# Gate 1: Relaxation anti-patterns scanned on ADDED diff lines only
_RELAXATION_LINE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("strict=False", re.compile(r"\bstrict\s*=\s*False\b")),
    ("allow_missing=True", re.compile(r"\ballow_missing\s*=\s*True\b")),
    ("ignore_mismatched_sizes=True", re.compile(r"\bignore_mismatched_sizes\s*=\s*True\b")),
    ("except_pass", re.compile(r"^\s*except(?:\s+[^:]+)?\s*:\s*(?:pass|\.\.\.)(?:\s*#.*)?$")),
    ("pytest_skip", re.compile(r"\b(?:pytest\.mark\.skip|unittest\.skip)\b")),
)
_EXCEPT_HEADER_RE = re.compile(r"^\s*except(?:\s+[^:]+)?\s*:\s*(?:#.*)?$")
_PASS_ONLY_RE = re.compile(r"^\s*(?:pass|\.\.\.)\s*(?:#.*)?$")

# Gate 3: Forbidden dependency / packaging files
_FORBIDDEN_DEP_BASENAMES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
        "setup.py",
        "setup.cfg",
        "poetry.lock",
        "pipfile",
        "pipfile.lock",
        "environment.yml",
        "environment.yaml",
        "conda.yml",
        "conda.yaml",
        "dockerfile",
    }
)
_FORBIDDEN_DEP_GLOBS: tuple[str, ...] = (
    "requirements*.txt",
    "requirements*.lock",
    "requirements*.in",
    "dockerfile.*",
)

# Gate 5: Config files requiring --allow-config-change
_CONFIG_EXTS: frozenset[str] = frozenset({".yaml", ".yml", ".json", ".toml", ".ini", ".cfg"})
_CONFIG_DIR_NAMES: frozenset[str] = frozenset({"config", "configs", "conf"})


def _norm_rel(path: str) -> str:
    s = str(path or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def is_cuda_hardware_fault(text: str | None) -> bool:
    return bool(text and _CUDA_HW_FAULT_RE.search(text))


# ---------------------------------------------------------------- atomic request files


def write_request_atomic(path: Path, payload: Mapping[str, Any]) -> Path:
    """Write a JSON request atomically via temp file + ``os.replace`` (Windows retry-safe)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(dict(payload), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for i in range(5):
        try:
            os.replace(tmp, path)
            break
        except PermissionError:
            if i == 4:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            time.sleep(0.05 * (i + 1))
    return path


def claim_request_file(path: Path) -> tuple[bool, dict[str, Any] | None]:
    """Atomically claim *path* via ``os.replace`` and parse its JSON body.

    Returns ``(False, None)`` if *path* does not exist, ``(True, payload)`` on success,
    or ``(True, {"_corrupt": True, "error": ...})`` if claimed but invalid JSON.
    """
    if not path.exists():
        return False, None
    claimed = path.with_name(f".{path.stem}.claimed.{os.getpid()}.{time.time_ns()}.json")
    for i in range(5):
        try:
            os.replace(path, claimed)
            break
        except FileNotFoundError:
            return False, None
        except PermissionError:
            if i == 4:
                return False, None
            time.sleep(0.05 * (i + 1))
    try:
        raw = claimed.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return True, {"_corrupt": True, "error": "request JSON root must be an object"}
        return True, data
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return True, {"_corrupt": True, "error": str(exc)}
    finally:
        try:
            claimed.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------- listener & hold eligibility


def hold_listener_alive(
    state_root: Path,
    run_key: str,
    *,
    max_age_s: float = LISTENER_HEARTBEAT_MAX_AGE_S,
    wall_fn: Callable[[], float] = time.time,
    pid_alive: Callable[[int], bool] = _is_pid_alive,
) -> bool:
    """True iff at least one live ``wait-event`` listener is watching *run_key* for ``HOLDING``."""
    listeners = active_listeners(
        state_root, run_key, max_age_s=max_age_s, wall_fn=wall_fn, pid_alive=pid_alive
    )
    for item in listeners:
        until = item.get("until")
        if isinstance(until, list) and any(str(s).upper() == "HOLDING" for s in until):
            return True
    return False


def evaluate_hold_eligibility(
    *,
    on_step_fail: str,
    hold_timeout_min: float,
    hold_min_provision_s: float,
    holds_used: int,
    gpu: str,
    provisioning_s: float,
    cu_budget: float,
    consumed_cu: float,
    own_rate_per_hr: float,
    min_account_balance: float,
    last_balance: float | None,
    account_delta_cap: float | None,
    account_delta: float | None,
    attempt_elapsed_h: float,
    max_gpu_hours: float,
    session_max_hours: float,
    cu_tripped: bool,
    abort_exists: bool,
    session_alive: bool,
    failure_exit_code: int | None,
    failure_tail: str,
    listener_ok: bool,
) -> tuple[bool, str]:
    """Return ``(eligible, reason)`` checking all opt-in, redline, warmup, and listener gates."""
    if str(on_step_fail or DEFAULT_ON_STEP_FAIL) != "hold":
        return False, "on_step_fail is 'teardown' (default)"
    if hold_timeout_min <= 0 or hold_timeout_min > MAX_HOLD_TIMEOUT_MIN:
        return False, f"hold_timeout_min={hold_timeout_min} outside (0, {MAX_HOLD_TIMEOUT_MIN}]"
    if int(holds_used) >= MAX_HOLDS_PER_RUN:
        return False, f"max holds per run ({MAX_HOLDS_PER_RUN}) already used"
    if abort_exists:
        return False, "ABORT sentinel present"
    if cu_tripped:
        return False, "CU budget already tripped"
    if not session_alive:
        return False, "session is not alive"
    if failure_exit_code in (75, 78):
        return False, f"exit code {failure_exit_code} is not hold-eligible"
    if is_cuda_hardware_fault(failure_tail):
        return False, "CUDA/GPU hardware fault detected — immediate teardown required"

    hold_h = float(hold_timeout_min) / 60.0
    wall_limit_h = min(float(max_gpu_hours), float(session_max_hours))
    if float(attempt_elapsed_h) + hold_h >= wall_limit_h:
        return (
            False,
            f"insufficient wall-clock headroom ({attempt_elapsed_h:.2f}h + {hold_h:.2f}h >= {wall_limit_h:.2f}h)",
        )

    rate = max(0.0, float(own_rate_per_hr))
    hold_cu_needed = rate * hold_h * 1.5
    remaining_cu = float(cu_budget) - float(consumed_cu)
    if remaining_cu < hold_cu_needed:
        return (
            False,
            f"remaining CU budget ({remaining_cu:.2f}) < 1.5x hold cost ({hold_cu_needed:.2f})",
        )
    if last_balance is not None and min_account_balance > 0 and (float(last_balance) - hold_cu_needed) <= float(min_account_balance):
        return (
            False,
            f"account balance ({last_balance:.2f}) too close to min_account_balance ({min_account_balance:.2f}) for hold",
        )
    if (
        account_delta_cap is not None
        and account_delta is not None
        and (float(account_delta_cap) - float(account_delta)) < hold_cu_needed
    ):
        return (
            False,
            f"account_delta_cap headroom ({account_delta_cap - account_delta:.2f}) < 1.5x hold cost ({hold_cu_needed:.2f})",
        )

    gpu_upper = str(gpu or "").strip().upper()
    if gpu_upper not in HIGH_SCARCITY_GPUS and float(provisioning_s) < float(hold_min_provision_s):
        return (
            False,
            f"low-scarcity GPU ({gpu_upper}) with short provisioning ({provisioning_s:.0f}s < {hold_min_provision_s:.0f}s)",
        )

    if not listener_ok:
        return False, "no live wait-event listener watching for HOLDING (unattended run -> teardown)"

    return True, f"eligible (gpu={gpu_upper}, provisioning_s={provisioning_s:.0f}s, timeout_min={hold_timeout_min:g})"


# ---------------------------------------------------------------- 6 reproducibility gates


def scan_diff_relaxations(diff_text: str) -> list[dict[str, str]]:
    """Gate 1: Scan ADDED lines in unified git diff for relaxation patterns (``strict=False``, ``except: pass``, etc.)."""
    findings: list[dict[str, str]] = []
    cur_file = "<unknown>"
    pending_except: tuple[str, str] | None = None

    for raw in (diff_text or "").splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target.startswith("b/"):
                target = target[2:]
            cur_file = target
            pending_except = None
            continue
        if raw.startswith("--- ") or raw.startswith("@@ "):
            pending_except = None
            continue
        if not raw.startswith("+"):
            pending_except = None
            continue

        added = raw[1:]
        stripped = added.strip()

        if pending_except is not None:
            if not stripped or stripped.startswith("#"):
                # Still inside the except header's blank/comment lines
                pass
            elif _PASS_ONLY_RE.match(added):
                findings.append(
                    {
                        "file": pending_except[0],
                        "pattern": "except_pass_multiline",
                        "snippet": f"{pending_except[1]} ; {stripped}"[:160],
                    }
                )
                pending_except = None
                continue
            else:
                pending_except = None

        matched_inline = False
        for label, rx in _RELAXATION_LINE_PATTERNS:
            if rx.search(added):
                findings.append({"file": cur_file, "pattern": label, "snippet": stripped[:160]})
                matched_inline = True
                break
        if not matched_inline and _EXCEPT_HEADER_RE.match(added):
            pending_except = (cur_file, stripped[:100])

    return findings


def find_forbidden_dependency_files(
    changed_files: Iterable[str],
    *,
    requirements_file: str | None = None,
) -> list[str]:
    """Gate 3: Return any changed dependency/packaging files forbidden in hot-patches."""
    req_norm = _norm_rel(requirements_file).lower() if requirements_file else ""
    req_base = Path(req_norm).name if req_norm else ""
    hits: list[str] = []
    for raw in changed_files:
        rel = _norm_rel(raw)
        if not rel:
            continue
        low = rel.lower()
        base = Path(low).name
        if (
            base in _FORBIDDEN_DEP_BASENAMES
            or any(fnmatch.fnmatch(base, pat) for pat in _FORBIDDEN_DEP_GLOBS)
            or (req_norm and low == req_norm)
            or (req_base and base == req_base)
        ):
            hits.append(rel)
    return sorted(set(hits))


def find_plan_files_changed(
    changed_files: Iterable[str],
    *,
    plan_rel_paths: Iterable[str] = (),
) -> list[str]:
    """Reject modifying the run's plan.toml file during a hot-patch."""
    targets = {_norm_rel(p).lower() for p in plan_rel_paths if _norm_rel(p)}
    hits: list[str] = []
    for raw in changed_files:
        rel = _norm_rel(raw)
        if not rel:
            continue
        low = rel.lower()
        if low in targets or Path(low).name == "plan.toml":
            hits.append(rel)
    return sorted(set(hits))


def find_config_files_changed(changed_files: Iterable[str]) -> list[str]:
    """Gate 5: Return any changed experiment config files (e.g. ``configs/*.yaml``)."""
    hits: list[str] = []
    for raw in changed_files:
        rel = _norm_rel(raw)
        if not rel:
            continue
        low = rel.lower()
        p = Path(low)
        parts = [part for part in p.parts[:-1]]
        ext = p.suffix
        if ext in _CONFIG_EXTS and (
            any(part in _CONFIG_DIR_NAMES for part in parts)
            or (p.name.startswith("config") and ext in (".yaml", ".yml"))
        ):
            hits.append(rel)
    return sorted(set(hits))


def _path_matches_code_paths(rel_file: str, code_paths: Sequence[str]) -> bool:
    """Return True if *rel_file* matches any entry in *code_paths* (empty *code_paths* matches everything)."""
    if not code_paths:
        return True
    rf = _norm_rel(rel_file)
    for raw_pat in code_paths:
        pat = _norm_rel(raw_pat)
        if not pat or pat in ("*", "**", "."):
            return True
        if any(ch in pat for ch in ("*", "?", "[")):
            if fnmatch.fnmatch(rf, pat):
                return True
        else:
            prefix = pat.rstrip("/")
            if rf == prefix or rf.startswith(prefix + "/"):
                return True
    return False


def find_affected_done_steps(
    *,
    steps: Sequence[Any],
    steps_state: Mapping[str, Mapping[str, Any]],
    changed_files: Sequence[str],
    restart_step_id: str | None,
) -> list[str]:
    """Gate 4: Return IDs of preserved ``done`` steps whose ``code_paths`` overlap *changed_files*."""
    if not changed_files or restart_step_id is None:
        return []
    affected: list[str] = []
    for st in steps:
        if st.id == restart_step_id:
            break
        st_entry = steps_state.get(st.id) or {}
        if st_entry.get("status") != "done":
            continue
        code_paths = getattr(st, "code_paths", ()) or ()
        if any(_path_matches_code_paths(f, code_paths) for f in changed_files):
            affected.append(st.id)
    return affected


def validate_patch_gates(
    *,
    changed_files: Sequence[str],
    diff_text: str,
    steps: Sequence[Any],
    steps_state: Mapping[str, Mapping[str, Any]],
    restart_step_id: str | None,
    requirements_file: str | None = None,
    plan_rel_paths: Iterable[str] = (),
    allow_mixed_revisions: bool = False,
    allow_config_change: bool = False,
    i_know: bool = False,
) -> dict[str, Any]:
    """Evaluate host-side reproducibility gates (Gates 1/3/4/5) and raise GUARDRAIL on any unacknowledged block."""
    norm_files = sorted({_norm_rel(f) for f in changed_files if _norm_rel(f)})
    if not norm_files:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            "Hot-patch refused: commit contains no file changes.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "empty_diff"},
        )

    # Plan file protection
    plan_hits = find_plan_files_changed(norm_files, plan_rel_paths=plan_rel_paths)
    if plan_hits:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Hot-patch refused: plan file(s) modified ({', '.join(plan_hits)}). "
            "Changing plan inputs/steps/numerics requires starting a new run.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "plan_immutable", "files": plan_hits},
        )

    # Gate 3: Dependency/packaging files
    dep_hits = find_forbidden_dependency_files(norm_files, requirements_file=requirements_file)
    if dep_hits:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Hot-patch refused (Gate 3): dependency/environment files changed ({', '.join(dep_hits)}). "
            "Start a new run instead of hot-patching.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "env_drift", "files": dep_hits},
        )

    # Gate 5: Config files
    config_hits = find_config_files_changed(norm_files)
    if config_hits and not allow_config_change:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Hot-patch blocked (Gate 5): config file(s) changed ({', '.join(config_hits)}). "
            "Pass --allow-config-change to acknowledge and record in manifest.json.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "config_change", "files": config_hits},
        )

    # Gate 4: Mixed-revision code_paths overlap with preserved done steps
    affected_done = find_affected_done_steps(
        steps=steps,
        steps_state=steps_state,
        changed_files=norm_files,
        restart_step_id=restart_step_id,
    )
    if affected_done and not allow_mixed_revisions:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Hot-patch blocked (Gate 4): diff touches code_paths of completed step(s) {affected_done}. "
            f"Re-run cleanly with --from-step {affected_done[0]} or pass --allow-mixed-revisions.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "mixed_code_revisions", "affected_done_steps": affected_done},
        )

    # Gate 1: Relaxation patterns in added diff lines
    relaxations = scan_diff_relaxations(diff_text)
    if relaxations and not i_know:
        summary = "; ".join(f"{r['file']}:{r['pattern']}" for r in relaxations[:5])
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Hot-patch blocked (Gate 1): diff introduces relaxation pattern(s) ({summary}). "
            "Avoid silently relaxing validation/loading; pass --i-know to override and record in manifest.json.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "relaxation_pattern", "relaxation_warnings": relaxations},
        )

    return {
        "changed_files": norm_files,
        "config_files_changed": config_hits,
        "affected_done_steps": affected_done,
        "relaxation_warnings": relaxations,
    }


def run_patch_evidence(
    *,
    test_cmd: str,
    smoke_cmd: str | None,
    cwd: Path,
    test_timeout_min: float = 15.0,
    smoke_timeout_min: float = 10.0,
    runner: LocalRunner | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Gate 1: Execute local test suite + local smoke command and return verified command & output hashes."""
    if not str(test_cmd or "").strip():
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            "Hot-patch refused (Gate 1): --test-cmd is required to provide verified local test evidence.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
        )
    if not str(smoke_cmd or "").strip():
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            "Hot-patch refused (Gate 1): local smoke evidence is required "
            "(configure [smoke].local_cmd in plan.toml or pass --smoke-cmd).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
        )

    run = runner or default_local_runner
    evidence: dict[str, Any] = {}

    for kind, cmd, timeout_min, extra_env in (
        ("test", str(test_cmd).strip(), float(test_timeout_min), {"PYTHONIOENCODING": "utf-8"}),
        (
            "smoke",
            str(smoke_cmd).strip(),
            float(smoke_timeout_min),
            {"MLR_SMOKE": "1", "MLR_SMOKE_MODE": "local", "PYTHONIOENCODING": "utf-8"},
        ),
    ):
        env = dict(os.environ)
        env.update(extra_env)
        t0 = clock_fn()
        rc, output, timed_out = run(cmd, cwd=cwd, env=env, timeout_s=max(1.0, timeout_min * 60.0))
        dur = round(max(0.0, clock_fn() - t0), 3)
        tail = "\n".join((output or "").splitlines()[-SMOKE_TAIL_LINES:])
        if timed_out:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Hot-patch {kind} verification timed out after {timeout_min:g} min: {cmd}",
                exit_code=ExitCode.GUARDRAIL,
                retryable=False,
                details={"gate": f"evidence_{kind}", "cmd": cmd, "timed_out": True, "tail": tail},
            )
        if rc != 0:
            sig, _strong, exc_line = compute_signature(rc, tail)
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Hot-patch {kind} verification failed (rc={rc}): {exc_line or 'see tail'}",
                exit_code=ExitCode.GUARDRAIL,
                retryable=False,
                details={
                    "gate": f"evidence_{kind}",
                    "cmd": cmd,
                    "exit_code": rc,
                    "signature": sig,
                    "exception": exc_line,
                    "tail": tail,
                },
            )
        digest = hashlib.sha256(f"{cmd}\n{output or ''}".encode("utf-8", errors="replace")).hexdigest()
        evidence[kind] = {
            "cmd": cmd,
            "exit_code": 0,
            "duration_s": dur,
            "output_sha256": digest,
            "verified_at": utc_now_iso(),
        }

    return evidence


# ---------------------------------------------------------------- VM-side probe & cleanup scripts


def build_pip_freeze_probe_script(py_bin: str) -> str:
    """Gate 3: Compute SHA256 of sorted `pip freeze` output on the VM."""
    return (
        "import hashlib, subprocess\n"
        f"p = subprocess.run([{py_bin!r}, '-m', 'pip', 'freeze'], capture_output=True, text=True, timeout=60)\n"
        "if p.returncode == 0:\n"
        "    lines = sorted(x.strip() for x in (p.stdout or '').splitlines() if x.strip())\n"
        "    digest = hashlib.sha256(('\\n'.join(lines) + '\\n').encode('utf-8')).hexdigest()\n"
        "    print('PIP_FREEZE_SHA256=' + digest)\n"
        "else:\n"
        "    print('PIP_FREEZE_ERR=' + (p.stderr or '').strip()[:200])\n"
    )


def build_editable_check_script(code_dir: str, py_bin: str) -> str:
    """Gate 3: Detect non-editable copies of repo packages installed in site-packages."""
    return (
        "import json, os, subprocess, sys\n"
        f"code_dir = os.path.realpath({code_dir!r})\n"
        f"py_bin = {py_bin!r}\n"
        "pkgs = []\n"
        "for root in (code_dir, os.path.join(code_dir, 'src')):\n"
        "    if os.path.isdir(root):\n"
        "        for name in sorted(os.listdir(root)):\n"
        "            full = os.path.join(root, name)\n"
        "            if os.path.isdir(full) and os.path.isfile(os.path.join(full, '__init__.py')):\n"
        "                if name not in pkgs and not name.startswith('.') and name != 'tests':\n"
        "                    pkgs.append(name)\n"
        "probe = (\n"
        "    'import importlib.util, json, os, sys; '\n"
        "    'code_dir = os.path.realpath(sys.argv[1]); '\n"
        "    'pkgs = json.loads(sys.argv[2]); '\n"
        "    'sys.path = [p for p in sys.path if p and os.path.realpath(p) != code_dir]; '\n"
        "    'bad = []; '\n"
        "    'for pkg in pkgs: '\n"
        "    '    spec = importlib.util.find_spec(pkg); '\n"
        "    '    orig = os.path.realpath(spec.origin) if (spec and spec.origin) else \"\"; '\n"
        "    '    if orig and (\"site-packages\" in orig or \"dist-packages\" in orig) and not orig.startswith(code_dir): '\n"
        "    '        bad.append(f\"{pkg}:{orig}\"); '\n"
        "    'print(\"EDITABLE_CHECK=\" + (\"NON_EDITABLE:\" + \",\".join(bad) if bad else \"OK\"))'\n"
        ")\n"
        "p = subprocess.run([py_bin, '-c', probe, code_dir, json.dumps(pkgs)], cwd=code_dir, capture_output=True, text=True, timeout=60)\n"
        "out = (p.stdout or '').strip()\n"
        "if 'EDITABLE_CHECK=' in out:\n"
        "    print(out)\n"
        "else:\n"
        "    print('EDITABLE_CHECK=ERROR:' + (p.stderr or out)[:200])\n"
    )


def build_gpu_clean_script(code_dir: str, gpu: str) -> str:
    """Gate 6: Kill stray processes under code_dir/mlr_step.py and verify nvidia-smi reports 0 compute apps."""
    return (
        "import os, signal, subprocess, time\n"
        f"code_dir = {code_dir!r}\n"
        f"gpu = {gpu!r}.strip().upper()\n"
        "me = {os.getpid(), os.getppid()}\n"
        "def _kill_pids(pids):\n"
        "    for pid in pids:\n"
        "        if pid in me or pid <= 1:\n"
        "            continue\n"
        "        try:\n"
        "            os.kill(pid, signal.SIGTERM)\n"
        "        except OSError:\n"
        "            pass\n"
        "    if pids:\n"
        "        time.sleep(1.0)\n"
        "    for pid in pids:\n"
        "        if pid in me or pid <= 1:\n"
        "            continue\n"
        "        try:\n"
        "            os.kill(pid, signal.SIGKILL)\n"
        "        except OSError:\n"
        "            pass\n"
        "stray = []\n"
        "if os.path.isdir('/proc'):\n"
        "    for ent in os.listdir('/proc'):\n"
        "        if not ent.isdigit():\n"
        "            continue\n"
        "        pid = int(ent)\n"
        "        if pid in me:\n"
        "            continue\n"
        "        try:\n"
        "            cmd = open(f'/proc/{pid}/cmdline', 'rb').read().decode('utf-8', 'ignore')\n"
        "            if 'mlr_step.py' in cmd or (code_dir and code_dir in cmd and 'GPU_CLEAN_CHECK' not in cmd):\n"
        "                stray.append(pid)\n"
        "        except OSError:\n"
        "            pass\n"
        "_kill_pids(stray)\n"
        "if gpu == 'CPU':\n"
        "    print('GPU_CLEAN_CHECK=OK')\n"
        "else:\n"
        "    def _query():\n"
        "        return subprocess.run(\n"
        "            ['nvidia-smi', '--query-compute-apps=pid,process_name,used_memory', '--format=csv,noheader,nounits'],\n"
        "            capture_output=True, text=True, timeout=15\n"
        "        )\n"
        "    q = _query()\n"
        "    if q.returncode != 0:\n"
        "        print('GPU_CLEAN_CHECK=ERROR:' + (q.stderr or q.stdout or 'nvidia-smi failed').strip()[:200])\n"
        "    else:\n"
        "        rows = [r.strip() for r in (q.stdout or '').splitlines() if r.strip()]\n"
        "        if rows:\n"
        "            gpids = []\n"
        "            for r in rows:\n"
        "                tok = r.split(',', 1)[0].strip()\n"
        "                if tok.isdigit():\n"
        "                    gpids.append(int(tok))\n"
        "            _kill_pids(gpids)\n"
        "            q2 = _query()\n"
        "            rows = [r.strip() for r in (q2.stdout or '').splitlines() if r.strip()] if q2.returncode == 0 else ['recheck_failed']\n"
        "        if rows:\n"
        "            print('GPU_CLEAN_CHECK=BUSY:' + '; '.join(rows)[:200])\n"
        "        else:\n"
        "            print('GPU_CLEAN_CHECK=OK')\n"
    )


def build_clean_failed_artifacts_script(
    *,
    out_dir: str,
    scratch_dir: str,
    ckpt_dir: str,
    smoke_dir: str,
    reset_step_ids: Sequence[str],
    preserved_output_rels: Sequence[str],
    wipe_all_ckpt: bool,
    reset_ckpt_globs: Sequence[str] = (),
    preserved_ckpt_globs: Sequence[str] = (),
    ckpt_max_age_s: float | None = None,
) -> str:
    """Gate 2 + O3: Clean failed/reset step outputs, markers, rev0 checkpoints (by step glob & VM-relative age,
    never touching preserved ``*_best*``), scratch, and smoke dir on the VM."""
    return (
        "import fnmatch, os, shutil, time\n"
        f"out_dir = {out_dir!r}\n"
        f"scratch_dir = {scratch_dir!r}\n"
        f"ckpt_dir = {ckpt_dir!r}\n"
        f"smoke_dir = {smoke_dir!r}\n"
        f"reset_step_ids = {list(reset_step_ids)!r}\n"
        f"preserved = set({list(preserved_output_rels)!r})\n"
        f"wipe_all_ckpt = {bool(wipe_all_ckpt)!r}\n"
        f"reset_globs = {list(reset_ckpt_globs)!r}\n"
        f"preserved_globs = {list(preserved_ckpt_globs)!r}\n"
        f"ckpt_max_age_s = {ckpt_max_age_s!r}\n"
        "def _is_best(rel):\n"
        "    name = rel.rsplit('/', 1)[-1].lower()\n"
        "    return name.endswith('_best.pt') or '_best.' in name or name == 'best.pt'\n"
        "def _matches_any(rel, globs):\n"
        "    name = rel.rsplit('/', 1)[-1]\n"
        "    return any(fnmatch.fnmatch(name, g) or fnmatch.fnmatch(rel, g) for g in globs if g)\n"
        "def _clear_dir(d):\n"
        "    if not os.path.isdir(d):\n"
        "        return\n"
        "    for name in os.listdir(d):\n"
        "        p = os.path.join(d, name)\n"
        "        if os.path.isdir(p) and not os.path.islink(p):\n"
        "            shutil.rmtree(p, ignore_errors=True)\n"
        "        else:\n"
        "            try:\n"
        "                os.remove(p)\n"
        "            except OSError:\n"
        "                pass\n"
        "_clear_dir(scratch_dir)\n"
        "if os.path.isdir(smoke_dir):\n"
        "    shutil.rmtree(smoke_dir, ignore_errors=True)\n"
        "for sid in reset_step_ids:\n"
        "    mp = os.path.join(out_dir, 'steps', f'{sid}.json')\n"
        "    if os.path.exists(mp):\n"
        "        try:\n"
        "            os.remove(mp)\n"
        "        except OSError:\n"
        "            pass\n"
        "res_dir = os.path.join(out_dir, 'results')\n"
        "if os.path.isdir(res_dir):\n"
        "    for dp, _dn, fns in os.walk(res_dir, topdown=False):\n"
        "        for fn in fns:\n"
        "            fp = os.path.join(dp, fn)\n"
        "            rel = os.path.relpath(fp, out_dir).replace('\\\\', '/')\n"
        "            if rel not in preserved:\n"
        "                try:\n"
        "                    os.remove(fp)\n"
        "                except OSError:\n"
        "                    pass\n"
        "if os.path.isdir(ckpt_dir):\n"
        "    if wipe_all_ckpt:\n"
        "        _clear_dir(ckpt_dir)\n"
        "    else:\n"
        "        vm_now = time.time()\n"
        "        for dp, _dn, fns in os.walk(ckpt_dir):\n"
        "            for fn in fns:\n"
        "                fp = os.path.join(dp, fn)\n"
        "                rel = os.path.relpath(fp, ckpt_dir).replace('\\\\', '/')\n"
        "                try:\n"
        "                    if fn.endswith('.tmp'):\n"
        "                        os.remove(fp)\n"
        "                        continue\n"
        "                    is_best = _is_best(rel)\n"
        "                    # Never touch *_best* belonging to preserved steps\n"
        "                    if is_best and preserved_globs and _matches_any(rel, preserved_globs):\n"
        "                        continue\n"
        "                    # Remove any ckpt owned by reset steps (catches earlier-attempt rev0 ckpts too)\n"
        "                    if reset_globs and _matches_any(rel, reset_globs):\n"
        "                        os.remove(fp)\n"
        "                        continue\n"
        "                    # Remove recent non-*_best* generic ckpts (e.g. last.pt) using VM-local relative age\n"
        "                    if not is_best and ckpt_max_age_s is not None:\n"
        "                        st = os.stat(fp)\n"
        "                        if (vm_now - st.st_mtime) <= float(ckpt_max_age_s):\n"
        "                            os.remove(fp)\n"
        "                except OSError:\n"
        "                    pass\n"
        "print('CLEAN_ARTIFACTS_OK')\n"
    )


def build_prune_invalidated_ckpts_script(
    *,
    ckpt_dir: str,
    invalidations: Sequence[Mapping[str, Any]],
) -> str:
    """O3(b) fallback: prune invalidated rev0 checkpoints after a whole-dir Drive ckpt restore."""
    return (
        "import fnmatch, os\n"
        f"ckpt_dir = {ckpt_dir!r}\n"
        f"invalidations = {list(invalidations)!r}\n"
        "def _is_best(rel):\n"
        "    name = rel.rsplit('/', 1)[-1].lower()\n"
        "    return name.endswith('_best.pt') or '_best.' in name or name == 'best.pt'\n"
        "def _matches_any(rel, globs):\n"
        "    name = rel.rsplit('/', 1)[-1]\n"
        "    return any(fnmatch.fnmatch(name, g) or fnmatch.fnmatch(rel, g) for g in globs if g)\n"
        "if os.path.isdir(ckpt_dir):\n"
        "    for dp, _dn, fns in os.walk(ckpt_dir):\n"
        "        for fn in fns:\n"
        "            fp = os.path.join(dp, fn)\n"
        "            rel = os.path.relpath(fp, ckpt_dir).replace('\\\\', '/')\n"
        "            is_best = _is_best(rel)\n"
        "            for inv in invalidations:\n"
        "                p_globs = inv.get('preserved_globs') or []\n"
        "                r_globs = inv.get('reset_globs') or []\n"
        "                if is_best and p_globs and _matches_any(rel, p_globs):\n"
        "                    continue\n"
        "                if inv.get('wipe_all') or (r_globs and _matches_any(rel, r_globs)):\n"
        "                    try:\n"
        "                        os.remove(fp)\n"
        "                    except OSError:\n"
        "                        pass\n"
        "                    break\n"
        "print('PRUNE_CKPTS_OK')\n"
    )


# ---------------------------------------------------------------- host-side patch & release submission


def prepare_and_submit_patch(
    *,
    run_key: str,
    state_root: Path,
    git: Any,
    bridge: Any,
    plan: Any,
    test_cmd: str,
    smoke_cmd: str | None = None,
    test_timeout_min: float = 15.0,
    smoke_timeout_min: float | None = None,
    from_step: str | None = None,
    allow_mixed_revisions: bool = False,
    allow_config_change: bool = False,
    i_know: bool = False,
    plan_source_path: Path | None = None,
    local_runner: LocalRunner | None = None,
    wait_timeout_s: float = 120.0,
    wait_poll_s: float = 1.0,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Validate all host-side Commit-Only hot-patch gates, upload new code tar to Drive, and write PATCH_REQUEST.json.

    NEVER touches the Colab VM directly; the live runner in ``RunState.HOLDING`` claims the request atomically.
    When *wait_timeout_s* > 0, waits for the runner to confirm acceptance or rejection via ``run_state.json``.
    """
    run_dir = Path(state_root) / "runs" / run_key
    state_path = run_dir / "run_state.json"
    if not state_path.is_file():
        raise RunnerError(ErrorClass.NOT_FOUND, f"Run state not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)

    state = StateStore.load(state_path)
    hold = state.data.get("hold") if isinstance(state.data.get("hold"), dict) else {}
    if state.state != RunState.HOLDING or not hold.get("active"):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Run '{run_key}' is not in active HOLDING state (current state={state.state.value}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"run_key": run_key, "state": state.state.value},
        )

    cur_commit = state.data.get("commit") or {}
    cur_sha = str(cur_commit.get("sha") or "")
    cur_branch = str(cur_commit.get("branch") or "")

    # Enforce strict clean working tree on an exp/* branch
    git_info = git.preflight_check(task=plan.task, allow_dirty=False, create_branch=False)
    if cur_branch and git_info.branch != cur_branch:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Hot-patch must be committed on the same exp/* branch '{cur_branch}' (current branch='{git_info.branch}').",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"expected_branch": cur_branch, "actual_branch": git_info.branch},
        )
    if git_info.sha == cur_sha:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"HEAD ({git_info.short}) is identical to the run's current commit; commit your fix first.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
        )
    # #461 P1 #4: Require new HEAD to be a strict fast-forward descendant of current commit (no rollback/rebase)
    if hasattr(git, "is_ancestor") and not git.is_ancestor(cur_sha, git_info.sha):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"HEAD ({git_info.short}) is not a fast-forward descendant of current commit ({cur_sha[:12]}). "
            "Rollbacks/rebases are not allowed in hot-patch; commit on top of the current commit or start a new run.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "ancestor_check", "from_sha": cur_sha, "to_sha": git_info.sha},
        )

    trigger = str(hold.get("trigger") or "step_failed")
    failed_step_id = hold.get("step_id")
    step_ids = [s.id for s in plan.steps]
    effective_from_step: str | None = None
    if trigger == "step_failed":
        effective_from_step = str(from_step).strip() if from_step else (str(failed_step_id) if failed_step_id else None)
        if effective_from_step is None or effective_from_step not in step_ids:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --from-step {effective_from_step!r}; valid steps: {', '.join(step_ids)}",
                exit_code=ExitCode.USAGE,
            )
        if failed_step_id and failed_step_id in step_ids and step_ids.index(effective_from_step) > step_ids.index(str(failed_step_id)):
            raise RunnerError(
                ErrorClass.USAGE,
                f"--from-step '{effective_from_step}' cannot be after failed step '{failed_step_id}'.",
                exit_code=ExitCode.USAGE,
            )
    elif from_step:
        if str(from_step).strip() not in step_ids:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid --from-step {from_step!r}; valid steps: {', '.join(step_ids)}",
                exit_code=ExitCode.USAGE,
            )

    changed_files = git.diff_name_only(cur_sha, git_info.sha)
    diff_text = git.diff_commits(cur_sha, git_info.sha)
    diff_sha256 = hashlib.sha256(diff_text.encode("utf-8", errors="replace")).hexdigest()

    repo_root = Path(getattr(git, "repo_dir", None) or Path.cwd()).resolve()
    plan_rel_paths: list[str] = []
    persisted_plan_rel = (state.data.get("config") or {}).get("plan_rel_path")
    if persisted_plan_rel:
        plan_rel_paths.append(str(persisted_plan_rel))
    if plan_source_path is not None:
        try:
            plan_rel_paths.append(plan_source_path.resolve().relative_to(repo_root).as_posix())
        except Exception:
            plan_rel_paths.append(plan_source_path.name)

    # Gates 1 (relaxation), 3 (dep files), 4 (code_paths), 5 (configs), plus plan immutability
    gate_res = validate_patch_gates(
        changed_files=changed_files,
        diff_text=diff_text,
        steps=plan.steps,
        steps_state=state.data.get("steps") or {},
        restart_step_id=effective_from_step,
        requirements_file=plan.requirements_file,
        plan_rel_paths=plan_rel_paths,
        allow_mixed_revisions=allow_mixed_revisions,
        allow_config_change=allow_config_change,
        i_know=i_know,
    )

    # Gate 1: Run local tests + local smoke and hash verified outputs
    eff_smoke_cmd = smoke_cmd or (plan.smoke.local_cmd if plan.smoke is not None else None)
    eff_smoke_timeout = (
        float(smoke_timeout_min)
        if smoke_timeout_min is not None
        else (float(plan.smoke.local_timeout_min) if plan.smoke is not None else 10.0)
    )
    evidence = run_patch_evidence(
        test_cmd=test_cmd,
        smoke_cmd=eff_smoke_cmd,
        cwd=repo_root,
        test_timeout_min=test_timeout_min,
        smoke_timeout_min=eff_smoke_timeout,
        runner=local_runner,
        clock_fn=clock_fn,
    )

    # #462 O7 TOCTOU guard: re-verify HEAD == verified git_info.sha & clean tree right before archiving!
    recheck_git = git.preflight_check(task=plan.task, allow_dirty=False, create_branch=False)
    if recheck_git.sha != git_info.sha or recheck_git.branch != git_info.branch:
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Git HEAD moved during verification ({git_info.short} -> {recheck_git.short}); re-run patch cleanly.",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"gate": "toctou_head_changed", "expected_sha": git_info.sha, "actual_sha": recheck_git.sha},
        )

    # Re-verify run is STILL in active HOLDING before uploading tar & writing request
    fresh_state = StateStore.load(state_path)
    fresh_hold = fresh_state.data.get("hold") if isinstance(fresh_state.data.get("hold"), dict) else {}
    if fresh_state.state != RunState.HOLDING or not fresh_hold.get("active"):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Run '{run_key}' left HOLDING while local verification ran (state={fresh_state.state.value}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"run_key": run_key, "state": fresh_state.state.value},
        )
    prev_patch_err_seq = int(fresh_hold.get("patch_error_seq") or 0)

    # Archive clean commit tar and upload to Drive (preserving previous tar)
    archive_local = run_dir / f"code-{git_info.short}.tar"
    code_tar_sha256 = git.create_archive(archive_local)
    code_drive_path = f"runs/{run_key}/code/code-{git_info.short}.tar"
    bridge.drive_upload(archive_local, code_drive_path)

    payload: dict[str, Any] = {
        "schema_version": 1,
        "requested_at": utc_now_iso(),
        "run_key": run_key,
        "from_sha": cur_sha,
        "to_sha": git_info.sha,
        "to_short": git_info.short,
        "branch": git_info.branch,
        "code_drive_path": code_drive_path,
        "code_tar_sha256": code_tar_sha256,
        "diff_content": diff_text,
        "diff_sha256": diff_sha256,
        "changed_files": gate_res["changed_files"],
        "from_step": effective_from_step,
        "allow_mixed_revisions": bool(allow_mixed_revisions),
        "affected_done_steps": gate_res["affected_done_steps"],
        "allow_config_change": bool(allow_config_change),
        "config_files_changed": gate_res["config_files_changed"],
        "relaxation_warnings": gate_res["relaxation_warnings"],
        "i_know": bool(i_know),
        "evidence": evidence,
    }
    req_path = write_request_atomic(run_dir / PATCH_REQUEST_FILENAME, payload)

    result: dict[str, Any] = {
        "run_key": run_key,
        "from_sha": cur_sha,
        "to_sha": git_info.sha,
        "branch": git_info.branch,
        "code_drive_path": code_drive_path,
        "code_tar_sha256": code_tar_sha256,
        "diff_sha256": diff_sha256,
        "from_step": effective_from_step,
        "changed_files": gate_res["changed_files"],
        "affected_done_steps": gate_res["affected_done_steps"],
        "config_files_changed": gate_res["config_files_changed"],
        "relaxation_warnings": gate_res["relaxation_warnings"],
        "evidence": evidence,
        "request_file": str(req_path),
        "submitted": True,
    }

    # #462 O6: Wait for runner acknowledgement (accepted vs rejected vs hold ended) when wait_timeout_s > 0
    if float(wait_timeout_s) > 0:
        t0 = clock_fn()
        poll = max(0.05, float(wait_poll_s))
        while True:
            try:
                cur_st = StateStore.load(state_path)
                cur_hold = cur_st.data.get("hold") if isinstance(cur_st.data.get("hold"), dict) else {}
                cur_res = cur_hold.get("resolution")
                cur_err_seq = int(cur_hold.get("patch_error_seq") or 0)
                cur_err_msg = str(cur_hold.get("patch_error") or "")
                cur_commit_sha = str((cur_st.data.get("commit") or {}).get("sha") or "")
            except (OSError, ValueError, json.JSONDecodeError):
                cur_st = None
                cur_hold = {}
                cur_res = None
                cur_err_seq = prev_patch_err_seq
                cur_err_msg = ""
                cur_commit_sha = ""

            if cur_st is not None:
                if cur_res == "patched" or (
                    cur_st.state in (RunState.RUNNING, RunState.PROVISIONING) and cur_commit_sha == git_info.sha
                ):
                    result["accepted"] = True
                    result["outcome"] = "accepted"
                    result["runner_state"] = cur_st.state.value
                    return result
                if cur_err_seq > prev_patch_err_seq and cur_err_msg:
                    raise RunnerError(
                        ErrorClass.GUARDRAIL,
                        f"Runner rejected hot-patch: {cur_err_msg}",
                        exit_code=ExitCode.GUARDRAIL,
                        retryable=False,
                        details={
                            "run_key": run_key,
                            "outcome": "rejected",
                            "runner_state": cur_st.state.value,
                            "patch_error": cur_err_msg,
                            "resolution": cur_res,
                        },
                    )
                if cur_st.state != RunState.HOLDING or (cur_res and cur_res != "patched"):
                    raise RunnerError(
                        ErrorClass.GUARDRAIL,
                        f"Hold ended before patch was accepted (state={cur_st.state.value}, resolution={cur_res}).",
                        exit_code=ExitCode.GUARDRAIL,
                        retryable=False,
                        details={
                            "run_key": run_key,
                            "outcome": "hold_ended",
                            "runner_state": cur_st.state.value,
                            "resolution": cur_res,
                            "patch_error": cur_err_msg or None,
                        },
                    )
            if (clock_fn() - t0) >= float(wait_timeout_s):
                raise RunnerError(
                    ErrorClass.WAIT_TIMEOUT,
                    f"Timed out after {wait_timeout_s:.0f}s waiting for runner to apply PATCH_REQUEST.json.",
                    exit_code=ExitCode.WAIT_TIMEOUT,
                    retryable=True,
                    details={"run_key": run_key, "request_file": str(req_path)},
                )
            sleep_fn(poll)

    return result


def submit_release(
    *,
    run_key: str,
    state_root: Path,
    reason: str = "user_release",
) -> dict[str, Any]:
    """Write RELEASE_REQUEST.json atomically so the main runner in HOLDING or HANDOFF_WAIT releases the GPU immediately."""
    run_dir = Path(state_root) / "runs" / run_key
    state_path = run_dir / "run_state.json"
    if not state_path.is_file():
        raise RunnerError(ErrorClass.NOT_FOUND, f"Run state not found for '{run_key}'", exit_code=ExitCode.NOT_FOUND)
    state = StateStore.load(state_path)
    hold = state.data.get("hold") if isinstance(state.data.get("hold"), dict) else {}
    handoff = state.data.get("handoff") if isinstance(state.data.get("handoff"), dict) else {}
    in_active_hold = state.state == RunState.HOLDING and bool(hold.get("active"))
    in_active_handoff = state.state == RunState.HANDOFF_WAIT and bool(handoff.get("active"))
    if not (in_active_hold or in_active_handoff):
        raise RunnerError(
            ErrorClass.GUARDRAIL,
            f"Run '{run_key}' is not in active HOLDING or HANDOFF_WAIT state (current state={state.state.value}).",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"run_key": run_key, "state": state.state.value},
        )
    req_path = write_request_atomic(
        run_dir / RELEASE_REQUEST_FILENAME,
        {"requested_at": utc_now_iso(), "run_key": run_key, "reason": str(reason or "user_release")},
    )
    return {
        "run_key": run_key,
        "state": state.state.value,
        "reason": str(reason or "user_release"),
        "request_file": str(req_path),
        "submitted": True,
    }
