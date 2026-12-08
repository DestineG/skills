"""Top-level Stage 0 / Stage 1 / Stage 2 orchestrator with 5-layer GPU teardown guarantee."""

from __future__ import annotations

import atexit
import json
import os
import posixpath
import re
import shlex
import signal
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from colab_ml_runner.adapters.bridge import BridgeAdapter
from colab_ml_runner.adapters.git import GitAdapter
from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import make_run_id, make_run_key, redact_text_secrets, validate_gpu_priority
from colab_ml_runner.hardware import filter_compatible_gpus, resolve_gpu_spec
from colab_ml_runner.ledger import CULedger, settle_usage
from colab_ml_runner.plan import ExperimentPlan, GpuProfileSpec, StepSegment
from colab_ml_runner.state import TERMINAL_STATES, HeartbeatHandle, RunState, StateStore, parse_iso_utc, utc_now_iso
from colab_ml_runner.steps import (
    VM_CKPT_DIR,
    VM_CODE_DIR,
    VM_JOBS_DIR,
    VM_MLR_ROOT,
    VM_STEP_SCRIPT,
    StepExecutor,
    _retry_control,
)
from colab_ml_runner.telemetry import safe_upsert_telemetry

REMOTE_MLR_STEP_PATH = Path(__file__).resolve().parent / "remote" / "mlr_step.py"
_CKPT_STEP_RE = re.compile(
    r"(?:^|[/\\._-])(?:step|ckpt|model|optim|meta|checkpoint)[_-]?(\d+)(?:[^0-9]|$)", re.IGNORECASE
)


def _select_ckpt_entries(entries: list[dict[str, Any]], *, keep_latest: int = 2) -> tuple[list[str], int]:
    """Select latest `keep_latest` step checkpoint groups + all non-step files (e.g. tokenizer/) (P0-1).

    Supports both rclone `lsjson` PascalCase keys (`Path`, `Name`, `Size`, `IsDir`) and lowercase keys.
    Skips directory entries (`IsDir=True`) so only real files are selected and sized.
    """
    step_groups: dict[int, list[tuple[str, int]]] = {}
    non_step: list[tuple[str, int]] = []
    for item in entries:
        if item.get("IsDir") or item.get("is_dir"):
            continue
        rel = str(
            item.get("Path") or item.get("path") or item.get("Name") or item.get("name") or ""
        ).strip().lstrip("/")
        if not rel or rel.endswith(".tmp"):
            continue
        raw_size = (
            item.get("Size")
            if item.get("Size") is not None
            else (item.get("size") if item.get("size") is not None else item.get("bytes"))
        )
        try:
            size = max(0, int(raw_size or 0))
        except (TypeError, ValueError):
            size = 0
        m = _CKPT_STEP_RE.search(rel)
        if m:
            step_num = int(m.group(1))
            step_groups.setdefault(step_num, []).append((rel, size))
        else:
            non_step.append((rel, size))

    selected: list[str] = []
    total_bytes = 0
    for rel, size in non_step:
        selected.append(rel)
        total_bytes += size
    for step_num in sorted(step_groups.keys(), reverse=True)[:keep_latest]:
        for rel, size in step_groups[step_num]:
            selected.append(rel)
            total_bytes += size
    return selected, total_bytes


def default_state_root() -> Path:
    env_root = os.environ.get("MLR_STATE_DIR")
    if env_root:
        return Path(env_root)
    return Path.home() / ".colab-ml-runner"


def _assert_job_wait_ok(wait_res: dict[str, Any], label: str) -> None:
    """Require `job_wait` result to have exit_code == 0 (B4)."""
    rc = wait_res.get("exit_code")
    if rc != 0:
        raise RunnerError(
            ErrorClass.UNKNOWN,
            f"Remote job '{label}' failed (exit_code={rc}, state={wait_res.get('state')}).",
            exit_code=ExitCode.UNKNOWN,
            details={"job": label, "wait_result": wait_res},
        )


def sweep_orphans(
    *,
    operator: OperatorAdapter,
    state_root: Path | None = None,
    lock_expiry_s: float = 600.0,
    ledger: CULedger | None = None,
) -> dict[str, Any]:
    """Stop `mlr-*` and `prep-*` sessions whose run lock heartbeat has expired (> 10 min) (R11).

    Never touches sessions belonging to active runs with fresh lock heartbeats.
    Marks ledger contaminated if unnamed `[?]` orphans are reported by operator.
    """
    root = state_root or default_state_root()
    active_sessions_to_exclude: set[str] = set()

    runs_dir = root / "runs"
    if runs_dir.is_dir():
        for state_file in runs_dir.glob("*/run_state.json"):
            try:
                store = StateStore.load(state_file)
            except Exception:
                continue
            if store.state in TERMINAL_STATES:
                continue
            if not store.is_lock_expired(max_age_s=lock_expiry_s):
                cur = store.data.get("current") or {}
                if cur.get("session"):
                    active_sessions_to_exclude.add(str(cur["session"]))
                s0 = store.data.get("stage0") or {}
                if s0.get("status") == "running" and s0.get("session"):
                    active_sessions_to_exclude.add(str(s0["session"]))

    exclude_list = sorted(active_sessions_to_exclude)
    mlr_res = operator.stop_orphans(prefix="mlr-", exclude=exclude_list, verify=True)
    prep_res = operator.stop_orphans(prefix="prep-", exclude=exclude_list, verify=True)

    unstoppable = list(mlr_res.get("unstoppable_orphans") or [])
    for item in prep_res.get("unstoppable_orphans") or []:
        if item not in unstoppable:
            unstoppable.append(item)

    if unstoppable and ledger is not None:
        ledger.append(
            "preflight",
            attempt=0,
            unstoppable_orphans=unstoppable,
            note=f"unstoppable [?] orphans detected: {len(unstoppable)}",
        )

    return {
        "excluded_active_sessions": exclude_list,
        "mlr": mlr_res,
        "prep": prep_res,
        "unstoppable_orphans": unstoppable,
        "contaminated": bool(unstoppable),
    }


class RunOrchestrator:
    """Orchestrates PREFLIGHT -> STAGE0 -> ACQUIRING -> PROVISIONING -> RUNNING -> COLLECTING -> TEARDOWN."""

    def __init__(
        self,
        *,
        operator: OperatorAdapter,
        bridge: BridgeAdapter,
        git: GitAdapter,
        state_root: Path | None = None,
        poll_interval_s: float = 30.0,
        settle_poll_s: float = 60.0,
        settle_min_stable_s: float = 60.0,
        settle_max_wait_s: float = 600.0,
        heartbeat_interval_s: float = 60.0,
        max_transient_s: float = 900.0,
        grace_s: int = 600,
        max_provisioning_retries: int = 2,
        max_preemptions: int = 5,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        fault_hook: Callable[[str], None] | None = None,
        status_callback: Callable[[str], None] | None = None,
        hf_resolver: Callable[[str, str, str], str] | None = None,
    ) -> None:
        self.operator = operator
        self.bridge = bridge
        self.git = git
        self.state_root = state_root or default_state_root()
        self.poll_interval_s = poll_interval_s
        self.settle_poll_s = settle_poll_s
        self.settle_min_stable_s = settle_min_stable_s
        self.settle_max_wait_s = settle_max_wait_s
        self.heartbeat_interval_s = heartbeat_interval_s
        self.max_transient_s = max_transient_s
        self.grace_s = grace_s
        self.max_provisioning_retries = max_provisioning_retries
        self.max_preemptions = max_preemptions
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.fault_hook = fault_hook
        self.status_callback = status_callback
        self.hf_resolver = hf_resolver

    def _run_dir(self, run_key: str) -> Path:
        return self.state_root / "runs" / run_key

    def _mirror_state(self, state: StateStore, ledger: CULedger) -> None:
        try:
            self.bridge.drive_upload(state.state_path, f"runs/{state.run_key}/run_state.json")
        except RunnerError:
            pass
        if ledger.ledger_path.is_file():
            try:
                self.bridge.drive_upload(ledger.ledger_path, f"runs/{state.run_key}/cu_ledger.jsonl")
            except RunnerError:
                pass

    def _maybe_fault(self, stage_name: str) -> None:
        if self.fault_hook is not None:
            self.fault_hook(stage_name)

    def _resolve_hf_revision_local(self, repo_id: str, kind: str, revision: str) -> str:
        """Resolve a branch/tag revision (e.g. 'main') to a pinned 40-char commit SHA locally using HF_TOKEN (P1-5).

        Never silently falls back to 'main'; raises RunnerError if unresolvable unless already a 40-char hex SHA.
        """
        rev = revision.strip()
        if re.fullmatch(r"[0-9a-fA-F]{40}", rev):
            return rev.lower()
        if self.hf_resolver is not None:
            sha = str(self.hf_resolver(repo_id, kind, rev) or "").strip()
            if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
                raise RunnerError(
                    ErrorClass.UNKNOWN,
                    f"HF resolver returned invalid commit SHA {sha!r} for {kind} '{repo_id}' revision '{rev}'.",
                    exit_code=ExitCode.UNKNOWN,
                )
            return sha.lower()

        endpoint = (os.environ.get("HF_ENDPOINT") or "https://huggingface.co").rstrip("/")
        api_kind = "datasets" if kind == "dataset" else "models"
        quoted_repo = urllib.parse.quote(repo_id, safe="/")
        quoted_rev = urllib.parse.quote(rev, safe="")
        url = f"{endpoint}/api/{api_kind}/{quoted_repo}/revision/{quoted_rev}"
        headers = {"Accept": "application/json", "User-Agent": "colab-ml-runner/0.1"}
        hf_token = os.environ.get("HF_TOKEN")
        if hf_token:
            headers["Authorization"] = f"Bearer {hf_token}"

        req = urllib.request.Request(url, headers=headers, method="GET")
        proxy = os.environ.get("COLAB_OP_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            if proxy
            else urllib.request.build_opener()
        )
        try:
            with opener.open(req, timeout=30.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise RunnerError(
                    ErrorClass.AUTH,
                    f"Failed to resolve HF {kind} '{repo_id}@{rev}' (HTTP {exc.code}); set HF_TOKEN for private/gated repos.",
                    exit_code=ExitCode.AUTH,
                    retryable=False,
                ) from exc
            if exc.code == 404:
                raise RunnerError(
                    ErrorClass.NOT_FOUND,
                    f"HF {kind} '{repo_id}' revision '{rev}' not found (HTTP 404).",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                ) from exc
            raise RunnerError(
                ErrorClass.TRANSIENT,
                f"Failed to resolve HF {kind} '{repo_id}@{rev}' (HTTP {exc.code}).",
                exit_code=ExitCode.TRANSIENT,
                retryable=True,
            ) from exc
        except Exception as exc:
            raise RunnerError(
                ErrorClass.TRANSIENT,
                f"Failed to resolve HF {kind} '{repo_id}@{rev}' locally: {exc}",
                exit_code=ExitCode.TRANSIENT,
                retryable=True,
            ) from exc

        sha = str(payload.get("sha") or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            raise RunnerError(
                ErrorClass.UNKNOWN,
                f"HF API did not return a valid 40-char commit SHA for {kind} '{repo_id}@{rev}': got {sha!r}.",
                exit_code=ExitCode.UNKNOWN,
            )
        return sha.lower()

    def _measure_vm_dir_bytes(self, session: str, remote_dir: str) -> int:
        """Compute total byte size of a directory on the VM (P1-5)."""
        code = (
            "import os\n"
            f"root = {remote_dir!r}\n"
            "total = 0\n"
            "for dp, _dn, fns in os.walk(root):\n"
            "    for fn in fns:\n"
            "        p = os.path.join(dp, fn)\n"
            "        try:\n"
            "            if not os.path.islink(p):\n"
            "                total += os.path.getsize(p)\n"
            "        except OSError:\n"
            "            pass\n"
            "print('DIR_BYTES=' + str(total))\n"
        )
        try:
            res = self.operator.exec_code(session, code, timeout=60.0)
            for line in str(res.get("stdout") or "").splitlines():
                if line.startswith("DIR_BYTES="):
                    return int(line.split("=", 1)[1].strip())
        except (RunnerError, ValueError):
            pass
        return 0

    def _build_hf_download_cmd(self, repo_id: str, kind: str, revision_sha: str, local_dir: str) -> str:
        """Download HF model/dataset with fallback: hf -> huggingface-cli -> snapshot_download (S1)."""
        repo_type = "dataset" if kind == "dataset" else "model"
        py_fallback = (
            f"from huggingface_hub import snapshot_download; "
            f"snapshot_download(repo_id={repo_id!r}, repo_type={repo_type!r}, "
            f"revision={revision_sha!r}, local_dir={local_dir!r})"
        )
        return (
            f"if command -v hf >/dev/null 2>&1; then "
            f"hf download {shlex.quote(repo_id)} --repo-type {repo_type} --revision {shlex.quote(revision_sha)} --local-dir {shlex.quote(local_dir)}; "
            f"elif command -v huggingface-cli >/dev/null 2>&1; then "
            f"huggingface-cli download {shlex.quote(repo_id)} --repo-type {repo_type} --revision {shlex.quote(revision_sha)} --local-dir {shlex.quote(local_dir)}; "
            f"else python3 -c {shlex.quote(py_fallback)}; fi"
        )

    def _run_stage0(self, plan: ExperimentPlan, state: StateStore, ledger: CULedger) -> None:
        """Stage 0: archive code locally, acquire CPU VM prep-<task> to cache HF inputs to Drive, stop CPU VM."""
        if state.state != RunState.STAGE0:
            state.transition(RunState.STAGE0, note="starting stage0")
        run_dir = self._run_dir(state.run_key)

        commit_short = state.data["commit"]["short"]
        archive_local = run_dir / f"code-{commit_short}.tar"
        code_sha = self.git.create_archive(archive_local)
        code_drive_rel = f"runs/{state.run_key}/code/code-{commit_short}.tar"
        self.bridge.drive_upload(archive_local, code_drive_rel)
        state.data["stage0"]["code_snapshot"] = {"drive_path": code_drive_rel, "sha256": code_sha}

        plan_local = run_dir / "plan.toml"
        plan_local.write_text(plan.raw_toml or "", encoding="utf-8")
        self.bridge.drive_upload(plan_local, f"runs/{state.run_key}/plan.toml")

        if not plan.inputs:
            state.data["stage0"]["status"] = "done"
            state.save()
            return

        prep_session = f"prep-{plan.task}"
        state.data["stage0"]["session"] = prep_session
        state.data["stage0"]["status"] = "running"
        state.save()

        usage0 = self.operator.usage()
        ledger.append(
            "stage0_start",
            attempt=0,
            session=prep_session,
            gpu="CPU",
            balance=usage0.get("balance"),
            rate_per_hr=usage0.get("rate_per_hr"),
            active_assignments=usage0.get("active_assignments"),
            own_sessions=1,
        )

        cpu_acquired = False
        stage0_ok = False
        try:
            missing_inputs: list[tuple[Any, str, str]] = []
            for inp in plan.inputs:
                # P1-5: Resolve HF revision locally BEFORE cache pre-check (never silently fall back to 'main')
                resolved_sha = (
                    self._resolve_hf_revision_local(inp.id, inp.kind, inp.revision)
                    if inp.kind in ("model", "dataset")
                    else inp.revision
                )
                safe_id = inp.id.replace("/", "__")
                rev_short = resolved_sha[:12]
                drive_rel = inp.drive_path or (
                    f"cache/hf/{safe_id}@{rev_short}"
                    if inp.kind == "model"
                    else f"cache/datasets/{safe_id}@{rev_short}"
                )
                ex = self.bridge.drive_exists(drive_rel)
                if ex.get("exists"):
                    state.data["stage0"]["inputs"][inp.alias] = {
                        "id": inp.id,
                        "revision_sha": resolved_sha,
                        "drive_path": drive_rel,
                        "bytes": int(ex.get("size") or 0),
                    }
                else:
                    missing_inputs.append((inp, resolved_sha, drive_rel))

            if missing_inputs:
                # Decision D1: Stage 0 CPU via `colab-operator acquire --priority CPU`
                self.operator.acquire(session=prep_session, priority=["CPU"], max_wait="30m", poll="30s")
                cpu_acquired = True
                self.bridge.bootstrap(prep_session)

                # S1 & P1-4: Forward local HF_TOKEN via operator's --env-file (chmod 600 on VM) if present
                hf_env: dict[str, str] = {}
                if os.environ.get("HF_TOKEN"):
                    hf_env["HF_TOKEN"] = os.environ["HF_TOKEN"]

                for inp, resolved_sha, drive_rel in missing_inputs:
                    local_dir = f"/content/prep_inputs/{inp.alias}"
                    dl_cmd = self._build_hf_download_cmd(inp.id, inp.kind, resolved_sha, local_dir)
                    job_name = f"prep-{inp.alias}"
                    self.operator.job_launch(
                        session=prep_session,
                        job=job_name,
                        cmd=dl_cmd,
                        cwd="/content",
                        env=hf_env or None,
                    )
                    wait_res = self.operator.job_wait(session=prep_session, job=job_name, poll="30s")
                    # B4: Check exit_code == 0 before pushing or marking cached!
                    _assert_job_wait_ok(wait_res, job_name)

                    # P1-5: Measure actual downloaded bytes (never hardcode 0)
                    input_bytes = self._measure_vm_dir_bytes(prep_session, local_dir)
                    self.bridge.push(prep_session, src_vm=local_dir, dest_drive_rel=drive_rel)
                    if input_bytes <= 0:
                        try:
                            ex_after = self.bridge.drive_exists(drive_rel)
                            input_bytes = int(ex_after.get("size") or 0)
                        except RunnerError:
                            pass
                    state.data["stage0"]["inputs"][inp.alias] = {
                        "id": inp.id,
                        "revision_sha": resolved_sha,
                        "drive_path": drive_rel,
                        "bytes": input_bytes,
                    }

            state.data["stage0"]["status"] = "done"
            state.save()
            stage0_ok = True
        finally:
            # P2: Protect Stage 0 finally stop/usage calls from masking the original exception
            stop_err: Exception | None = None
            if cpu_acquired:
                try:
                    self.operator.stop(prep_session, verify=True)
                except Exception as exc:
                    stop_err = exc
            try:
                usage_end = self.operator.usage()
                ledger.append(
                    "stage0_end",
                    attempt=0,
                    session=prep_session,
                    gpu="CPU",
                    balance=usage_end.get("balance"),
                    rate_per_hr=usage_end.get("rate_per_hr"),
                    active_assignments=usage_end.get("active_assignments"),
                    own_sessions=0,
                    note=f"stop_error={stop_err}" if stop_err else "",
                )
            except Exception as usage_exc:
                try:
                    ledger.append(
                        "stage0_end",
                        attempt=0,
                        session=prep_session,
                        gpu="CPU",
                        own_sessions=0,
                        note=f"usage_error={usage_exc}" + (f"; stop_error={stop_err}" if stop_err else ""),
                    )
                except Exception:
                    pass
            if stage0_ok and stop_err is not None:
                raise stop_err

    def _probe_venv(self, session: str, candidate_venv: str | None) -> str | None:
        """Probe whether `<candidate_venv>/bin/python` exists on the VM (B2)."""
        if not candidate_venv:
            return None
        py_path = f"{candidate_venv.rstrip('/')}/bin/python"
        code = f"import os; print('VENV_EXISTS=' + ('1' if os.path.isfile({py_path!r}) else '0'))\n"
        try:
            res = self.operator.exec_code(session, code, timeout=30.0)
            for line in str(res.get("stdout") or "").splitlines():
                if line.strip() == "VENV_EXISTS=1":
                    return candidate_venv
        except RunnerError:
            pass
        return None

    def _extract_and_verify_code_snapshot(
        self,
        *,
        session: str,
        tar_filename: str,
        expected_sha256: str,
        run_id: str,
    ) -> None:
        """Verify pulled code tar SHA256 (exit 7 on mismatch), extract to /content/mlr/code, and copy to scripts/code/ (B1)."""
        remote_tar = f"{VM_MLR_ROOT}/code_snapshot/{tar_filename}"
        scripts_code_dir = f"{VM_MLR_ROOT}/out/{run_id}/scripts/code"
        code = (
            "import hashlib, os, shutil, tarfile\n"
            f"tar_path = {remote_tar!r}\n"
            f"expected = {expected_sha256!r}\n"
            f"code_dir = {VM_CODE_DIR!r}\n"
            f"scripts_code_dir = {scripts_code_dir!r}\n"
            "h = hashlib.sha256()\n"
            "with open(tar_path, 'rb') as f:\n"
            "    for chunk in iter(lambda: f.read(1024*1024), b''):\n"
            "        h.update(chunk)\n"
            "actual = h.hexdigest()\n"
            "if actual != expected:\n"
            "    print(f'CODE_SHA_MISMATCH expected={expected} actual={actual}')\n"
            "else:\n"
            "    os.makedirs(code_dir, exist_ok=True)\n"
            "    with tarfile.open(tar_path, 'r:*') as tf:\n"
            "        tf.extractall(code_dir)\n"
            "    if os.path.exists(scripts_code_dir):\n"
            "        shutil.rmtree(scripts_code_dir)\n"
            "    shutil.copytree(code_dir, scripts_code_dir)\n"
            "    print('CODE_EXTRACT_OK')\n"
        )
        res = self.operator.exec_code(session, code, timeout=120.0)
        stdout = str(res.get("stdout") or "")
        if "CODE_SHA_MISMATCH" in stdout:
            raise RunnerError(
                ErrorClass.INTEGRITY,
                f"Code snapshot SHA256 mismatch on VM: {stdout.strip()}",
                exit_code=ExitCode.INTEGRITY,
                retryable=False,
            )
        # P2: Require explicit CODE_EXTRACT_OK marker to confirm extraction completed
        if "CODE_EXTRACT_OK" not in stdout:
            raise RunnerError(
                ErrorClass.UNKNOWN,
                f"Code snapshot extraction failed (missing CODE_EXTRACT_OK): {stdout.strip()}",
                exit_code=ExitCode.UNKNOWN,
                retryable=True,
            )

    def _plan_ckpt_restore(self, state: StateStore) -> tuple[bool, list[str], int]:
        """Inspect Drive `ckpt/{run_key}` and plan selective restore (latest 1-2 ckpts + non-step files, P0-1)."""
        ckpt_root = f"ckpt/{state.run_key}"
        try:
            ex = self.bridge.drive_exists(ckpt_root)
        except RunnerError:
            return False, [], 0
        if not ex.get("exists"):
            return False, [], 0

        entries: list[dict[str, Any]] = []
        if hasattr(self.bridge, "drive_ls"):
            try:
                try:
                    ls_res = self.bridge.drive_ls(ckpt_root, recursive=True)
                except TypeError:
                    ls_res = self.bridge.drive_ls(ckpt_root)
                raw_entries = ls_res.get("entries") or ls_res.get("files") or ls_res.get("items") or []
                if isinstance(raw_entries, list):
                    entries = [e for e in raw_entries if isinstance(e, dict)]
            except RunnerError:
                entries = []

        if entries:
            selected, ckpt_bytes = _select_ckpt_entries(entries, keep_latest=2)
            if selected:
                return True, selected, ckpt_bytes
        # Fallback when drive_ls returns no structured file listing: pull entire ckpt/{run_key} directory
        return True, [ckpt_root], int(ex.get("size") or 0)

    def _provision_vm(
        self,
        plan: ExperimentPlan,
        state: StateStore,
        session: str,
        gpu: str,
        run_id: str,
        *,
        active_attempt: int = 1,
        is_resume: bool = False,
    ) -> tuple[dict[str, Any], str | None, bool]:
        """Stage 1 PROVISIONING: bootstrap, check disk (incl. ckpt), unpack env, pull code, install reqs, restore ckpt, pull inputs, upload mlr_step.py."""
        self._maybe_fault("PROVISIONING")
        ctrl_delay = 5.0 if self.poll_interval_s > 0 else 0.0
        _retry_control(
            lambda: self.bridge.bootstrap(session),
            label="provision.bootstrap",
            max_attempts=3,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )

        # P0-1: Check Drive ckpt/{run_key} when attempt > 1 or resume, and include ckpt bytes in disk check
        ckpt_should_restore = False
        ckpt_selected: list[str] = []
        ckpt_bytes = 0
        if active_attempt > 1 or is_resume:
            ckpt_should_restore, ckpt_selected, ckpt_bytes = self._plan_ckpt_restore(state)

        vm_info = _retry_control(
            lambda: self.bridge.vm_info(session),
            label="provision.vm_info",
            max_attempts=3,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        disk_free = int(vm_info.get("disk_free") or 0)
        total_input_bytes = sum(
            int(v.get("bytes") or 0) for v in (state.data.get("stage0", {}).get("inputs") or {}).values()
        )
        total_needed_bytes = total_input_bytes + ckpt_bytes
        if total_needed_bytes > 0 and disk_free < int(total_needed_bytes * 1.15):
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Insufficient VM disk space: free={disk_free} < required={int(total_needed_bytes * 1.15)} "
                f"(inputs={total_input_bytes}, ckpt={ckpt_bytes})",
                exit_code=ExitCode.GUARDRAIL,
                retryable=False,
            )

        python_mismatch = False
        effective_venv: str | None = None
        if plan.env_snapshot:
            unpack_res = _retry_control(
                lambda: self.bridge.unpack(session, name=plan.env_snapshot, verify=True, force=True),
                label=f"provision.unpack({plan.env_snapshot})",
                max_attempts=3,
                base_delay_s=ctrl_delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )
            python_mismatch = bool(unpack_res.get("python_mismatch"))
            effective_venv = plan.venv_path or "/content/.venv"
        elif plan.venv_path:
            # B2: Only use venv_path if it actually exists on the VM
            effective_venv = self._probe_venv(session, plan.venv_path)

        # B1: Pull code snapshot, verify SHA256, extract to /content/mlr/code & copy to out/<run_id>/scripts/code/
        code_snap = state.data.get("stage0", {}).get("code_snapshot") or {}
        if code_snap.get("drive_path"):
            _retry_control(
                lambda: self.bridge.pull(
                    session,
                    src_drive_rel=code_snap["drive_path"],
                    dest_vm=f"{VM_MLR_ROOT}/code_snapshot",
                ),
                label="provision.pull_code",
                max_attempts=3,
                base_delay_s=ctrl_delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )
            tar_name = Path(code_snap["drive_path"]).name
            self._extract_and_verify_code_snapshot(
                session=session,
                tar_filename=tar_name,
                expected_sha256=str(code_snap.get("sha256") or ""),
                run_id=run_id,
            )

        # S2 & P1: Install requirements_file on python_mismatch OR when no env_snapshot is configured
        if plan.requirements_file and (python_mismatch or not plan.env_snapshot):
            pip_bin = f"{effective_venv.rstrip('/')}/bin/pip" if effective_venv else "pip3"
            req_path = f"{VM_CODE_DIR}/{plan.requirements_file}"
            install_cmd = f"{shlex.quote(pip_bin)} install -r {shlex.quote(req_path)}"
            self.operator.job_launch(
                session=session,
                job="install-requirements",
                cmd=install_cmd,
                cwd=VM_CODE_DIR,
                base_dir=VM_JOBS_DIR,
            )
            wait_res = self.operator.job_wait(
                session=session,
                job="install-requirements",
                poll="30s",
                max_wait="30m",
                base_dir=VM_JOBS_DIR,
            )
            _assert_job_wait_ok(wait_res, "install-requirements")

        # P0-1: Restore checkpoints + non-step files (e.g. tokenizer/) from Drive ckpt/{run_key}
        ckpt_restored = False
        if ckpt_should_restore and ckpt_selected:
            ckpt_root = f"ckpt/{state.run_key}"
            if ckpt_selected == [ckpt_root]:
                _retry_control(
                    lambda: self.bridge.pull(
                        session,
                        src_drive_rel=ckpt_root,
                        dest_vm=VM_CKPT_DIR,
                    ),
                    label="provision.pull_ckpt_dir",
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
            else:
                for rel in ckpt_selected:
                    src_rel = rel if rel.startswith("ckpt/") else f"{ckpt_root}/{rel}"
                    sub_rel = src_rel[len(ckpt_root) :].lstrip("/")
                    # CRITICAL-1: bridge.pull always mkdir -p's dest_vm, so for single files pass parent dir!
                    dest_target = f"{VM_CKPT_DIR}/{sub_rel}" if sub_rel else VM_CKPT_DIR
                    dest_parent = posixpath.dirname(dest_target) if sub_rel else VM_CKPT_DIR
                    _retry_control(
                        lambda s=src_rel, d=dest_parent: self.bridge.pull(
                            session,
                            src_drive_rel=s,
                            dest_vm=d,
                        ),
                        label=f"provision.pull_ckpt({sub_rel})",
                        max_attempts=3,
                        base_delay_s=ctrl_delay,
                        sleep_fn=self.sleep_fn,
                        status_callback=self.status_callback,
                    )
            ckpt_restored = True

        # Pull non-prefetched inputs
        prefetched_aliases = {a for s in plan.steps for a in s.prefetch}
        for alias, meta in (state.data.get("stage0", {}).get("inputs") or {}).items():
            if alias not in prefetched_aliases and meta.get("drive_path"):
                _retry_control(
                    lambda m=meta, a=alias: self.bridge.pull(
                        session,
                        src_drive_rel=m["drive_path"],
                        dest_vm=f"{VM_MLR_ROOT}/inputs/{a}",
                    ),
                    label=f"provision.pull_input({alias})",
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )

        # Upload mlr_step.py via exec -f (S9)
        step_script_src = REMOTE_MLR_STEP_PATH.read_text(encoding="utf-8")
        _retry_control(
            lambda: self.operator.upload_text_file(session, VM_STEP_SCRIPT, step_script_src, mode=0o755),
            label="provision.upload_mlr_step",
            max_attempts=3,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )

        # Write scripts/plan.toml and scripts/commands.sh into out/<run_id>/scripts/
        commands_lines = ["#!/usr/bin/env bash", "set -euo pipefail"]
        for st in plan.steps:
            commands_lines.append(f"# step: {st.id} (kind={st.kind}, io={st.io})")
            commands_lines.append(redact_text_secrets(st.cmd, st.env))
        commands_sh = "\n".join(commands_lines) + "\n"

        _retry_control(
            lambda: self.operator.upload_text_file(
                session,
                f"{VM_MLR_ROOT}/out/{run_id}/scripts/plan.toml",
                plan.raw_toml or "",
                mode=0o644,
            ),
            label="provision.upload_plan_toml",
            max_attempts=3,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        _retry_control(
            lambda: self.operator.upload_text_file(
                session,
                f"{VM_MLR_ROOT}/out/{run_id}/scripts/commands.sh",
                commands_sh,
                mode=0o755,
            ),
            label="provision.upload_commands_sh",
            max_attempts=3,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        return vm_info, effective_venv, ckpt_restored

    def _collect_outputs(
        self,
        *,
        plan: ExperimentPlan,
        state: StateStore,
        ledger: CULedger,
        executor: StepExecutor,
        session: str,
        gpu: str,
        run_id: str,
        vm_info: dict[str, Any],
        effective_venv: str | None,
        target_status: str,
    ) -> bool:
        """COLLECTING stage: stop watchers, build manifest on VM, push out/ & ckpt/, verify manifest on Drive."""
        self._maybe_fault("COLLECTING")
        executor.stop_all_watchers_and_jobs(session)

        manifest_meta = {
            "schema_version": 1,
            "run_id": run_id,
            "run_key": state.run_key,
            "task": plan.task,
            "status": target_status,
            "created_at": state.data["state_history"][0]["ts"],
            "finished_at": utc_now_iso(),
            "commit": {
                "sha": state.data["commit"]["sha"],
                "branch": state.data["commit"]["branch"],
                "dirty": state.data["commit"]["dirty"],
                "patch_sha256": state.data["commit"]["patch_sha256"],
                "code_snapshot_sha256": (state.data.get("stage0", {}).get("code_snapshot") or {}).get("sha256"),
            },
            "gpu": {
                "requested_priority": list(plan.gpu_priority),
                "acquired": gpu,
                "nvidia_smi_name": vm_info.get("gpu"),
                "driver": vm_info.get("driver"),
                "cuda": vm_info.get("cuda"),
                "gpu_history": list(state.data.get("gpu_history") or [gpu]),
            },
            "env": {
                "python": vm_info.get("python"),
                "torch": None,
                "transformers": None,
                "pip_freeze_sha256": None,
                "snapshot": plan.env_snapshot,
                "offline": {
                    "HF_HUB_OFFLINE": "1",
                    "HF_DATASETS_OFFLINE": "1",
                    "TRANSFORMERS_OFFLINE": "1",
                },
            },
            "inputs": [
                {
                    "alias": alias,
                    "id": meta["id"],
                    "revision_sha": meta["revision_sha"],
                    "drive_path": meta["drive_path"],
                    "tree_sha256": None,
                }
                for alias, meta in (state.data.get("stage0", {}).get("inputs") or {}).items()
            ],
            # S4: Read io_quiet_verified from persisted step marker metadata, never inferred
            "steps": [
                {
                    "id": st.id,
                    "status": state.data["steps"][st.id]["status"],
                    "attempts": state.data["steps"][st.id]["attempts"],
                    "io_policy": st.io,
                    "io_quiet_verified": bool(state.data["steps"][st.id].get("io_quiet_verified", False)),
                }
                for st in plan.steps
            ],
            "cu": ledger.summarize_total(),
            "files": [],
            "reproduce": {
                "plan": "scripts/plan.toml",
                "commands": "scripts/commands.sh",
            },
            "numerics_lock": state.data.get("numerics_lock"),
            "gpu_decision": plan.gpu_decision,
            "attempts": list(state.data.get("attempts") or []),
        }

        ctrl_delay = 5.0 if self.poll_interval_s > 0 else 0.0
        meta_vm_path = f"{VM_MLR_ROOT}/manifest_meta.json"
        _retry_control(
            lambda: self.operator.upload_text_file(
                session,
                meta_vm_path,
                json.dumps(manifest_meta, indent=2, ensure_ascii=False),
                mode=0o644,
            ),
            label="collect.upload_manifest_meta",
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        py_bin = f"{effective_venv.rstrip('/')}/bin/python" if effective_venv else "python3"
        build_cmd = (
            f"{shlex.quote(py_bin)} {shlex.quote(VM_STEP_SCRIPT)} "
            f"--build-manifest --out-dir {shlex.quote(f'{VM_MLR_ROOT}/out/{run_id}')} "
            f"--meta-json {shlex.quote(meta_vm_path)}"
        )
        _retry_control(
            lambda: self.operator.job_launch(
                session=session,
                job="build-manifest",
                cmd=build_cmd,
                cwd=VM_CODE_DIR,
                base_dir=VM_JOBS_DIR,
            ),
            label="collect.job_launch(build-manifest)",
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        wait_res = _retry_control(
            lambda: self.operator.job_wait(
                session=session,
                job="build-manifest",
                poll="5s",
                max_wait="10m",
                base_dir=VM_JOBS_DIR,
            ),
            label="collect.job_wait(build-manifest)",
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        # B4: Verify build-manifest succeeded!
        _assert_job_wait_ok(wait_res, "build-manifest")

        _retry_control(
            lambda: self.bridge.push(session, src_vm=f"{VM_MLR_ROOT}/out/{run_id}", dest_drive_rel=f"outputs/{run_id}"),
            label="collect.push_outputs",
            max_attempts=4,
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )

        try:
            _retry_control(
                lambda: self.bridge.push(session, src_vm=VM_CKPT_DIR, dest_drive_rel=f"ckpt/{state.run_key}"),
                label="collect.push_ckpt",
                max_attempts=3,
                base_delay_s=ctrl_delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )
        except RunnerError:
            pass

        ex = _retry_control(
            lambda: self.bridge.drive_exists(f"outputs/{run_id}/manifest.json"),
            label="collect.verify_manifest",
            base_delay_s=ctrl_delay,
            sleep_fn=self.sleep_fn,
            status_callback=self.status_callback,
        )
        return bool(ex.get("exists"))

    def _teardown(
        self,
        *,
        state: StateStore,
        ledger: CULedger,
        session: str | None,
        attempt_num: int,
        gpu: str | None,
        final_state: RunState,
        note: str = "",
    ) -> None:
        """Stage 2 TEARDOWN: guaranteed `operator.stop --verify`, usage settle, terminal transition."""
        if state.state != RunState.TEARDOWN and state.state not in TERMINAL_STATES:
            state.transition(RunState.TEARDOWN, note=note or "entering teardown")

        ledger.append("teardown_start", attempt=attempt_num, session=session, gpu=gpu, note=note)

        if session:
            stop_res = self.operator.stop(session, verify=True)
            if not stop_res.get("verified", True):
                state.data["teardown"]["done"] = False
                state.save()
                raise RunnerError(
                    ErrorClass.TRANSIENT,
                    f"TEARDOWN FAILED: session '{session}' could not be verified stopped!",
                    exit_code=ExitCode.TRANSIENT,
                    retryable=True,
                )
            usage_after = stop_res.get("usage_after") or {}
            ledger.append(
                "stopped",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                balance=usage_after.get("balance"),
                rate_per_hr=usage_after.get("rate_per_hr"),
                active_assignments=usage_after.get("active_assignments"),
                own_sessions=0,
            )

            settled = settle_usage(
                self.operator.usage,
                poll_interval_s=self.settle_poll_s,
                min_stable_s=self.settle_min_stable_s,
                max_wait_s=self.settle_max_wait_s,
                sleep_fn=self.sleep_fn,
                clock_fn=self.clock_fn,
            )
            ledger.append(
                "settled",
                attempt=attempt_num,
                session=session,
                gpu=gpu,
                balance=settled.get("balance"),
                rate_per_hr=settled.get("rate_per_hr"),
                active_assignments=settled.get("active_assignments"),
                own_sessions=0,
                note=f"settled={settled.get('settled')} waited_s={settled.get('waited_s')}",
            )
            att_record: dict[str, Any] | None = None
            for att in state.data.get("attempts", []):
                if att["attempt"] == attempt_num:
                    att["released_at"] = utc_now_iso()
                    att["cu_after"] = settled.get("balance")
                    att["end_reason"] = final_state.value.lower()
                    att_record = att
            # B5: Solidify prior_attempts upon attempt completion
            state.data["cu"]["consumed_prior_attempts"] = float(state.data["cu"].get("consumed_total") or 0.0)

            # Telemetry Hook 4: best-effort settled billing record (never interrupts teardown)
            if gpu:
                lg_att = next((a for a in ledger.summarize_attempts() if int(a["attempt"]) == int(attempt_num)), {})
                gpu_hours = lg_att.get("wall_hours")
                if gpu_hours is None and att_record and att_record.get("acquired_at") and att_record.get("released_at"):
                    try:
                        gpu_hours = round(
                            max(
                                0.0,
                                (parse_iso_utc(att_record["released_at"]) - parse_iso_utc(att_record["acquired_at"])).total_seconds(),
                            )
                            / 3600.0,
                            6,
                        )
                    except ValueError:
                        gpu_hours = None
                cu_burned = lg_att.get("consumed")
                if cu_burned is None and att_record and att_record.get("cu_before") is not None and settled.get("balance") is not None:
                    cu_burned = round(max(0.0, float(att_record["cu_before"]) - float(settled["balance"])), 4)
                cu_per_hr = lg_att.get("actual_cu_per_hr")
                if cu_per_hr is None and cu_burned is not None and gpu_hours and float(gpu_hours) > 0:
                    cu_per_hr = round(float(cu_burned) / float(gpu_hours), 4)
                official_rate = lg_att.get("official_rate_per_hr") or (att_record.get("official_rate_per_hr") if att_record else None)
                safe_upsert_telemetry(
                    self.state_root,
                    {
                        "ts": (att_record.get("acquired_at") if att_record else None) or utc_now_iso(),
                        "run_key": state.run_key,
                        "attempt": attempt_num,
                        "gpu": gpu,
                        "nvidia_smi": att_record.get("nvidia_smi_name") if att_record else None,
                        "gpu_hours": gpu_hours,
                        "cu_burned": cu_burned,
                        "cu_per_hr": cu_per_hr,
                        "official_rate_per_hr": official_rate,
                        "settled": bool(settled.get("settled", False)),
                        "contaminated": bool(ledger.contaminated or state.data["cu"].get("contaminated")),
                        "outcome": final_state.value.lower(),
                    },
                )

        state.data["teardown"]["done"] = True
        state.data["teardown"]["verified_at"] = utc_now_iso()
        # P2: Transition to terminal state BEFORE releasing lock (transition() refreshes heartbeat)
        state.transition(final_state, note=note or f"completed ({final_state.value})")
        state.release_lock()
        self._mirror_state(state, ledger)

    def _reconcile_steps_from_drive(self, plan: ExperimentPlan, state: StateStore) -> None:
        """Drive `steps/<id>.json` is the single source of truth for completed steps (R3)."""
        cur = state.data.get("current") or {}
        run_id = cur.get("run_id")
        for st in plan.steps:
            st_entry = state.data["steps"][st.id]
            check_run_id = st_entry.get("run_id") or run_id
            if not check_run_id:
                if st_entry["status"] == "running":
                    st_entry["status"] = "pending"
                continue
            rel = f"outputs/{check_run_id}/steps/{st.id}.json"
            try:
                ex = self.bridge.drive_exists(rel)
                if ex.get("exists"):
                    cat = self.bridge.drive_cat(rel)
                    marker = json.loads(cat.get("content") or "{}")
                    if marker.get("status") == "done":
                        st_entry["status"] = "done"
                        st_entry["marker"] = rel
                        st_entry["gpu"] = marker.get("gpu") or st_entry.get("gpu")
                        st_entry["io_quiet_verified"] = bool(marker.get("io_quiet_verified", False))
                        continue
            except (RunnerError, json.JSONDecodeError):
                pass
            if st_entry["status"] == "running":
                st_entry["status"] = "pending"
        state.save()

    def _next_pending_segment(self, plan: ExperimentPlan, state: StateStore) -> StepSegment | None:
        for seg in plan.build_segments():
            if any(state.data["steps"][st.id]["status"] != "done" for st in seg.steps):
                return seg
        return None

    def _effective_numerics_for_segment(
        self, plan: ExperimentPlan, state: StateStore, segment: StepSegment | None
    ) -> tuple[dict[str, Any] | None, str]:
        allow_change = plan.numerics.allow_change if plan.numerics else "never"
        lock = state.data.get("numerics_lock")
        if not isinstance(lock, dict) or not lock:
            lock = plan.numerics.initial_lock() if plan.numerics else None
        if (
            allow_change == "eval_only"
            and segment is not None
            and all(st.kind in ("eval", "bench_latency", "bench_throughput") for st in segment.steps)
        ):
            return None, allow_change
        return lock, allow_change

    def _resolve_acquire_candidates(
        self,
        plan: ExperimentPlan,
        state: StateStore,
        segment: StepSegment | None,
        gpu_override: list[str] | None,
    ) -> tuple[GpuProfileSpec, list[str], dict[str, float]]:
        profile = plan.profile_for_name(segment.profile_name if segment else None)
        raw_candidates = list(gpu_override) if gpu_override else profile.all_gpus()
        num_lock, allow_change = self._effective_numerics_for_segment(plan, state, segment)
        excluded = set(state.data.get("excluded_gpus") or [])
        filtered = filter_compatible_gpus(
            raw_candidates,
            requires=plan.requires,
            numerics_lock=num_lock,
            excluded_gpus=excluded,
            allow_numerics_change=allow_change,
        )
        if not filtered:
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"No compatible GPUs available for profile '{profile.name}' after applying "
                f"[requires], numerics_lock={num_lock}, and excluded_gpus={sorted(excluded)}.",
                exit_code=ExitCode.GUARDRAIL,
                details={
                    "profile": profile.name,
                    "candidates": raw_candidates,
                    "numerics_lock": num_lock,
                    "excluded_gpus": sorted(excluded),
                },
            )
        unlock_map = {} if gpu_override else profile.unlock_map(filtered)
        return profile, filtered, unlock_map

    def _should_handover_segment(
        self,
        *,
        current_gpu: str,
        next_segment: StepSegment,
        plan: ExperimentPlan,
        state: StateStore,
    ) -> bool:
        """Decide at a segment boundary whether to reuse current GPU or perform a planned handover (Stage 3)."""
        next_profile = plan.profile_for_name(next_segment.profile_name)
        num_lock, allow_change = self._effective_numerics_for_segment(plan, state, next_segment)
        excluded = set(state.data.get("excluded_gpus") or [])
        next_pool = filter_compatible_gpus(
            next_profile.all_gpus(),
            requires=plan.requires,
            numerics_lock=num_lock,
            excluded_gpus=excluded,
            allow_numerics_change=allow_change,
        )
        cur_upper = current_gpu.strip().upper()
        if cur_upper not in next_pool:
            return True
        if next_segment.switch_policy != "cheapest-est":
            return False

        # cheapest-est heuristic: compare stay cost vs target cost + 10-min cold start overhead
        est_hours = sum(max(0.25, float(st.timeout_min) / 60.0 * 0.5) for st in next_segment.steps)
        if est_hours < 1.0:
            return False
        cur_spec = resolve_gpu_spec(cur_upper)
        stay_cost = est_hours * cur_spec.rate_cu_per_hr
        best_gpu = min(
            next_pool,
            key=lambda g: resolve_gpu_spec(g).rate_cu_per_hr / max(0.05, resolve_gpu_spec(g).rel_throughput),
        )
        if best_gpu == cur_upper:
            return False
        best_spec = resolve_gpu_spec(best_gpu)
        est_target_h = est_hours * (cur_spec.rel_throughput / max(0.05, best_spec.rel_throughput))
        cold_start_cost = (10.0 / 60.0) * best_spec.rate_cu_per_hr
        switch_cost = est_target_h * best_spec.rate_cu_per_hr + cold_start_cost
        return switch_cost < stay_cost * 0.90

    def _release_session_for_reacquire(
        self,
        *,
        state: StateStore,
        executor: StepExecutor,
        session: str | None,
        attempt_num: int,
        end_reason: str,
        sync_run_id: str | None = None,
    ) -> None:
        """Stop watchers, sync optional outputs/ckpt, stop VM with control retry, solidify CU, and reset executor."""
        ctrl_delay = 5.0 if self.poll_interval_s > 0 else 0.0
        if session and sync_run_id:
            # CRITICAL-2: Stop background watchers/jobs BEFORE final push to avoid racing with rclone sync
            executor.stop_all_watchers_and_jobs(session)
            try:
                _retry_control(
                    lambda: self.bridge.push(
                        session,
                        src_vm=f"{VM_MLR_ROOT}/out/{sync_run_id}",
                        dest_drive_rel=f"outputs/{sync_run_id}",
                    ),
                    label=f"{end_reason}.push_outputs",
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
            except RunnerError:
                pass
            try:
                _retry_control(
                    lambda: self.bridge.push(session, src_vm=VM_CKPT_DIR, dest_drive_rel=f"ckpt/{state.run_key}"),
                    label=f"{end_reason}.push_ckpt",
                    max_attempts=3,
                    base_delay_s=ctrl_delay,
                    sleep_fn=self.sleep_fn,
                    status_callback=self.status_callback,
                )
            except RunnerError:
                pass
        if session:
            stop_res = _retry_control(
                lambda: self.operator.stop(session, verify=True),
                label=f"{end_reason}.stop({session})",
                max_attempts=3,
                base_delay_s=ctrl_delay,
                sleep_fn=self.sleep_fn,
                status_callback=self.status_callback,
            )
            executor.reset_session_state()
            att_record: dict[str, Any] | None = None
            for att in state.data["attempts"]:
                if att["attempt"] == attempt_num:
                    att["released_at"] = utc_now_iso()
                    att["end_reason"] = end_reason
                    att_record = att
            state.data["cu"]["consumed_prior_attempts"] = float(state.data["cu"].get("consumed_total") or 0.0)
            state.save()

            # Telemetry Hook 3: best-effort update on preempted / session_rotate / planned_handover / incompatible_gpu
            if att_record and att_record.get("gpu"):
                gpu_hours: float | None = None
                if att_record.get("acquired_at") and att_record.get("released_at"):
                    try:
                        gpu_hours = round(
                            max(
                                0.0,
                                (parse_iso_utc(att_record["released_at"]) - parse_iso_utc(att_record["acquired_at"])).total_seconds(),
                            )
                            / 3600.0,
                            6,
                        )
                    except ValueError:
                        gpu_hours = None
                usage_after = (stop_res or {}).get("usage_after") or {}
                cu_after = usage_after.get("balance")
                cu_burned: float | None = None
                cu_per_hr: float | None = None
                settled_flag = False
                if (
                    cu_after is not None
                    and float(usage_after.get("rate_per_hr") or 0.0) == 0.0
                    and att_record.get("cu_before") is not None
                ):
                    cu_burned = round(max(0.0, float(att_record["cu_before"]) - float(cu_after)), 4)
                    if gpu_hours and gpu_hours > 0:
                        cu_per_hr = round(cu_burned / gpu_hours, 4)
                    settled_flag = True
                safe_upsert_telemetry(
                    self.state_root,
                    {
                        "ts": att_record.get("acquired_at") or utc_now_iso(),
                        "run_key": state.run_key,
                        "attempt": attempt_num,
                        "gpu": att_record["gpu"],
                        "nvidia_smi": att_record.get("nvidia_smi_name"),
                        "gpu_hours": gpu_hours,
                        "cu_burned": cu_burned,
                        "cu_per_hr": cu_per_hr,
                        "official_rate_per_hr": att_record.get("official_rate_per_hr"),
                        "settled": settled_flag,
                        "contaminated": bool(state.data["cu"].get("contaminated")),
                        "outcome": end_reason,
                    },
                )

    def run(
        self,
        plan: ExperimentPlan,
        *,
        allow_dirty: bool = False,
        create_branch: bool = False,
        push_branch: bool = False,
        dry_run: bool = False,
        resume_state: StateStore | None = None,
        force_resume: bool = False,
        gpu_override: list[str] | None = None,
    ) -> dict[str, Any]:
        """Execute a full (or resumed) experiment run with 5-layer GPU teardown guarantee."""
        is_resume = resume_state is not None
        hb_handle: HeartbeatHandle | None = None
        pending_gpu_override: list[str] | None = (
            validate_gpu_priority(list(gpu_override)) if gpu_override else None
        )

        if is_resume:
            state = resume_state
            # B10: Refuse resume if another live PID holds a fresh lock (unless --force)
            state.check_active_lock_conflict(force=force_resume)
            state.touch_heartbeat()
            hb_handle = state.start_heartbeat_thread(interval_s=self.heartbeat_interval_s)
            run_key = state.run_key
            run_dir = self._run_dir(run_key)
            ledger = CULedger(run_dir / "cu_ledger.jsonl", run_key)
            self._reconcile_steps_from_drive(plan, state)
            if pending_gpu_override:
                state.record_gpu_override(pending_gpu_override)
                state.save()
        else:
            git_info = self.git.preflight_check(
                task=plan.task,
                allow_dirty=allow_dirty,
                create_branch=create_branch,
                patch_dir=self.state_root / "tmp_patches",
            )
            run_key = make_run_key(plan.task, git_info.short)
            run_dir = self._run_dir(run_key)
            existing_state_path = run_dir / "run_state.json"
            if existing_state_path.is_file():
                existing = StateStore.load(existing_state_path)
                if existing.state not in TERMINAL_STATES:
                    # P1-2: Refuse new `run` if an existing run with this run_key is non-terminal
                    raise RunnerError(
                        ErrorClass.GUARDRAIL,
                        f"Run '{run_key}' already exists in non-terminal state '{existing.state.value}'. "
                        f"Use `colab-ml-runner resume {run_key}` instead.",
                        exit_code=ExitCode.GUARDRAIL,
                        details={"run_key": run_key, "existing_state": existing.state.value},
                    )
                # P1-2: Archive terminal run directory so cu_ledger.jsonl and session names never collide
                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                archive_dir = run_dir.parent / f"{run_key}.archived-{ts}"
                suffix = 1
                while archive_dir.exists():
                    archive_dir = run_dir.parent / f"{run_key}.archived-{ts}-{suffix}"
                    suffix += 1
                run_dir.rename(archive_dir)
            run_dir.mkdir(parents=True, exist_ok=True)
            state = StateStore.create_initial(
                state_path=run_dir / "run_state.json",
                run_key=run_key,
                task=plan.task,
                commit_sha=git_info.sha,
                commit_short=git_info.short,
                branch=git_info.branch,
                dirty=git_info.dirty,
                patch_sha256=git_info.patch_sha256,
                plan_sha256=plan.plan_sha256,
                gpu_priority=list(plan.gpu_priority),
                cu_budget=plan.cu_budget,
                max_gpu_hours=plan.max_gpu_hours,
                step_ids=[s.id for s in plan.steps],
            )
            if plan.numerics and plan.numerics.initial_lock():
                state.data["numerics_lock"] = plan.numerics.initial_lock()
                state.save()
            hb_handle = state.start_heartbeat_thread(interval_s=self.heartbeat_interval_s)
            ledger = CULedger(run_dir / "cu_ledger.jsonl", run_key)

            # PREFLIGHT
            state.transition(RunState.PREFLIGHT, note="preflight checks")
            try:
                doc = self.operator.doctor()
                if not doc.get("healthy", True):
                    raise RunnerError(
                        ErrorClass.AUTH,
                        "operator doctor reported unhealthy environment",
                        exit_code=ExitCode.AUTH,
                        details=doc,
                    )
                usage0 = self.operator.usage()
                sweep_res = sweep_orphans(operator=self.operator, state_root=self.state_root, ledger=ledger)
                if sweep_res.get("contaminated"):
                    state.data["cu"]["contaminated"] = True

                ledger.append(
                    "preflight",
                    attempt=0,
                    balance=usage0.get("balance"),
                    rate_per_hr=usage0.get("rate_per_hr"),
                    active_assignments=usage0.get("active_assignments"),
                    own_sessions=0,
                    unstoppable_orphans=sweep_res.get("unstoppable_orphans"),
                )
                if ledger.contaminated:
                    state.data["cu"]["contaminated"] = True

                if push_branch:
                    self.git.push_exp_branch(git_info.branch)

                if dry_run:
                    hb_handle.stop()
                    state.release_lock()
                    return {
                        "run_key": run_key,
                        "dry_run": True,
                        "commit": state.data["commit"],
                        "plan": plan.to_dict(),
                        "state": state.state.value,
                    }
            except Exception:
                hb_handle.stop()
                state.transition(RunState.FAILED, note="preflight failed")
                state.release_lock()
                raise

            # STAGE 0
            try:
                self._run_stage0(plan, state, ledger)
            except Exception:
                hb_handle.stop()
                state.transition(RunState.FAILED, note="stage0 failed")
                state.release_lock()
                raise

        # B8: On resume, handle early/terminal-adjacent states properly before entering Stage 1 loop
        if is_resume:
            if state.state in TERMINAL_STATES:
                hb_handle.stop()
                state.release_lock()
                return {
                    "run_key": state.run_key,
                    "run_id": (state.data.get("current") or {}).get("run_id"),
                    "state": state.state.value,
                    "gpu_history": state.data.get("gpu_history", []),
                    "teardown": state.data["teardown"],
                    "cu": ledger.summarize_total(),
                }
            if state.state == RunState.TEARDOWN:
                cur = state.data.get("current") or {}
                # P2: Preserve DONE if outputs were already collected before interruption
                teardown_collected = bool((state.data.get("teardown") or {}).get("collected", False))
                final_td_state = RunState.DONE if teardown_collected else RunState.FAILED
                try:
                    self._teardown(
                        state=state,
                        ledger=ledger,
                        session=cur.get("session"),
                        attempt_num=int(cur.get("attempt") or 0),
                        gpu=cur.get("gpu"),
                        final_state=final_td_state,
                        note="completed pending teardown on resume",
                    )
                finally:
                    hb_handle.stop()
                return {
                    "run_key": state.run_key,
                    "run_id": cur.get("run_id"),
                    "state": state.state.value,
                    "gpu_history": state.data.get("gpu_history", []),
                    "teardown": state.data["teardown"],
                    "cu": ledger.summarize_total(),
                }
            if state.state == RunState.AWAITING_DECISION:
                state.data["awaiting_decision"] = None
                state.transition(RunState.ACQUIRING, note="resumed from AWAITING_DECISION")
            if state.state == RunState.INIT:
                state.transition(RunState.PREFLIGHT, note="resume from INIT")
            if state.state in (RunState.PREFLIGHT, RunState.STAGE0):
                if (state.data.get("stage0") or {}).get("status") != "done":
                    try:
                        self._run_stage0(plan, state, ledger)
                    except Exception:
                        hb_handle.stop()
                        state.transition(RunState.FAILED, note="stage0 failed on resume")
                        state.release_lock()
                        raise

        # Stage 1 + Stage 2 (5-layer GPU teardown guarantee)
        active_session: str | None = None
        active_attempt: int = 0
        active_gpu: str | None = None
        effective_venv: str | None = None
        teardown_completed = False
        final_target_state = RunState.FAILED
        final_note = ""

        def _emergency_stop() -> None:
            if active_session and not teardown_completed:
                try:
                    self.operator.stop(active_session, verify=True)
                except Exception:
                    pass

        atexit.register(_emergency_stop)
        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigbreak = signal.getsignal(signal.SIGBREAK) if hasattr(signal, "SIGBREAK") else None

        def _sig_handler(signum: int, _frame: Any) -> None:
            _emergency_stop()
            raise KeyboardInterrupt(f"Signal {signum} received")

        try:
            signal.signal(signal.SIGINT, _sig_handler)
            if hasattr(signal, "SIGBREAK"):
                signal.signal(signal.SIGBREAK, _sig_handler)
        except ValueError:
            pass

        executor = StepExecutor(
            plan=plan,
            state=state,
            ledger=ledger,
            operator=self.operator,
            bridge=self.bridge,
            effective_venv=effective_venv,
            poll_interval_s=self.poll_interval_s,
            grace_s=self.grace_s,
            max_transient_s=self.max_transient_s,
            sleep_fn=self.sleep_fn,
            clock_fn=self.clock_fn,
            status_callback=self.status_callback,
        )

        try:
            reattach_mode = False
            reattach_job: str | None = None
            reattach_step: str | None = None
            vm_info: dict[str, Any] = {}
            attempt_start_mono = self.clock_fn()
            ckpt_restored_on_vm = False
            vm_is_fresh = False

            # B8 & R3: Reconcile live/dead session for resume from PROVISIONING/RUNNING/PREEMPTED/COLLECTING
            if is_resume and state.state in (
                RunState.PROVISIONING,
                RunState.RUNNING,
                RunState.PREEMPTED,
                RunState.COLLECTING,
            ):
                cur = state.data.get("current") or {}
                sess_name = str(cur.get("session") or "")
                live_sessions = {s["name"] for s in (self.operator.sessions().get("sessions") or [])}
                session_alive = bool(sess_name and sess_name in live_sessions)

                if state.state == RunState.COLLECTING:
                    if not session_alive:
                        # Session already gone during COLLECTING -> go directly to TEARDOWN -> FAILED
                        state.data["teardown"]["collected"] = False
                        final_target_state = RunState.FAILED
                        final_note = "session lost during COLLECTING before resume"
                        state.transition(RunState.TEARDOWN, note=final_note)
                    else:
                        active_session = sess_name
                        active_attempt = int(cur.get("attempt") or 1)
                        active_gpu = str(cur.get("gpu") or "")
                        run_id = str(cur.get("run_id") or "")
                        vm_info = self.bridge.vm_info(active_session)
                        collected = self._collect_outputs(
                            plan=plan,
                            state=state,
                            ledger=ledger,
                            executor=executor,
                            session=active_session,
                            gpu=active_gpu,
                            run_id=run_id,
                            vm_info=vm_info,
                            effective_venv=self._probe_venv(active_session, plan.venv_path),
                            target_status="done",
                        )
                        state.data["teardown"]["collected"] = collected
                        final_target_state = RunState.DONE if collected else RunState.FAILED
                        final_note = "collected on resume" if collected else "manifest missing after collect"
                        state.transition(RunState.TEARDOWN, note=final_note)
                elif session_alive:
                    reattach_mode = True
                    active_session = sess_name
                    active_attempt = int(cur.get("attempt") or 1)
                    active_gpu = str(cur.get("gpu") or "")
                    run_id = str(cur.get("run_id") or "")
                    reattach_job = cur.get("active_job")
                    reattach_step = cur.get("active_step")
                    ckpt_restored_on_vm = True  # Same live VM still has local ckpt
                    if state.state == RunState.PROVISIONING:
                        # P1-1: Re-run idempotent _provision_vm so code extract & mlr_step upload are never skipped
                        vm_info, effective_venv, ckpt_restored_on_vm = self._provision_vm(
                            plan,
                            state,
                            active_session,
                            active_gpu,
                            run_id,
                            active_attempt=active_attempt,
                            is_resume=is_resume,
                        )
                        executor.effective_venv = effective_venv
                        state.transition(RunState.RUNNING, note="provisioned on resume")
                    else:
                        vm_info = self.bridge.vm_info(active_session)
                        effective_venv = self._probe_venv(
                            active_session, plan.venv_path or ("/content/.venv" if plan.env_snapshot else None)
                        )
                        executor.effective_venv = effective_venv
                        if state.state == RunState.PREEMPTED:
                            state.transition(RunState.ACQUIRING, note="reattach")
                            state.transition(RunState.PROVISIONING, note="reattach")
                            state.transition(RunState.RUNNING, note="reattach")
                else:
                    # Session dead -> legally transition back to ACQUIRING! (B8)
                    if state.state == RunState.RUNNING:
                        state.transition(RunState.PREEMPTED, note="session dead on resume")
                        state.transition(RunState.ACQUIRING, note="re-acquiring on resume")
                    elif state.state == RunState.PROVISIONING:
                        state.transition(RunState.ACQUIRING, note="re-acquiring on resume")
                    elif state.state == RunState.PREEMPTED:
                        state.transition(RunState.ACQUIRING, note="re-acquiring on resume")

            preemptions = 0
            while state.state not in (RunState.TEARDOWN, RunState.AWAITING_DECISION, *TERMINAL_STATES):
                if not reattach_mode:
                    if state.state != RunState.ACQUIRING:
                        state.transition(RunState.ACQUIRING, note="acquiring GPU")

                    next_seg = self._next_pending_segment(plan, state)
                    profile, candidate_gpus, unlock_map = self._resolve_acquire_candidates(
                        plan, state, next_seg, pending_gpu_override
                    )
                    # Consume one-shot gpu_override after resolving for this acquire
                    pending_gpu_override = None

                    active_attempt = len(state.data["attempts"]) + 1
                    candidate_session = f"mlr-{plan.task}-a{active_attempt}"
                    usage_before = self.operator.usage()
                    ledger.append(
                        "acquire_start",
                        attempt=active_attempt,
                        session=candidate_session,
                        balance=usage_before.get("balance"),
                        rate_per_hr=usage_before.get("rate_per_hr"),
                        active_assignments=usage_before.get("active_assignments"),
                        own_sessions=0,
                        note=f"profile={profile.name} candidates={','.join(candidate_gpus)}",
                    )

                    max_wait_str = (
                        f"{max(1, int(round(profile.max_wait_min * 60.0)))}s"
                        if profile.max_wait_min < 1.0
                        else f"{int(round(profile.max_wait_min))}m"
                    )
                    acq_kwargs: dict[str, Any] = {
                        "session": candidate_session,
                        "priority": candidate_gpus,
                        "high_mem": plan.high_mem,
                        "max_rate": plan.max_rate,
                        "max_wait": max_wait_str,
                        "status_file": self._run_dir(state.run_key) / "acquire_status.json",
                    }
                    if unlock_map:
                        acq_kwargs["unlock"] = unlock_map

                    acquire_start_mono = self.clock_fn()
                    try:
                        acq = self.operator.acquire(**acq_kwargs)
                    except RunnerError as exc:
                        if exc.exit_code == ExitCode.WAIT_TIMEOUT or exc.error_class == ErrorClass.WAIT_TIMEOUT:
                            # Telemetry Hook 2: censored timeout records for each unlocked candidate waited >=60s
                            elapsed_s = (
                                float(exc.details["waited_s"])
                                if isinstance(exc.details, dict) and exc.details.get("waited_s") is not None
                                else max(0.0, self.clock_fn() - acquire_start_mono)
                            )
                            now_to = utc_now_iso()
                            for cand_gpu in candidate_gpus:
                                u_s = float(unlock_map.get(cand_gpu, 0.0)) * 60.0
                                unlocked_wait_s = max(0.0, elapsed_s - u_s)
                                if unlocked_wait_s >= 60.0:
                                    safe_upsert_telemetry(
                                        self.state_root,
                                        {
                                            "ts": now_to,
                                            "run_key": state.run_key,
                                            "attempt": active_attempt,
                                            "gpu": cand_gpu,
                                            "requested_gpus": list(candidate_gpus),
                                            "unlock_s": u_s,
                                            "queue_wait_s": round(unlocked_wait_s, 1),
                                            "censored": True,
                                            "settled": False,
                                            "contaminated": False,
                                            "outcome": "timeout",
                                        },
                                    )
                            if profile.on_exhausted == "ask":
                                decision_info = {
                                    "profile": profile.name,
                                    "tried_gpus": candidate_gpus,
                                    "max_wait_min": profile.max_wait_min,
                                    "ts": utc_now_iso(),
                                }
                                state.data["awaiting_decision"] = decision_info
                                state.transition(
                                    RunState.AWAITING_DECISION,
                                    note=f"patience ({profile.max_wait_min}m) exhausted for profile '{profile.name}'",
                                )
                                state.release_lock()
                                self._mirror_state(state, ledger)
                                teardown_completed = True
                                raise RunnerError(
                                    ErrorClass.WAIT_TIMEOUT,
                                    f"GPU wait patience ({profile.max_wait_min}m) exhausted for profile '{profile.name}'. "
                                    f"No GPU held (0 CU). Run `colab-ml-runner resume {state.run_key} --gpu-override <GPU>` to continue.",
                                    exit_code=ExitCode.WAIT_TIMEOUT,
                                    retryable=True,
                                    details=decision_info,
                                ) from exc
                            if profile.on_exhausted == "wait":
                                if self.status_callback:
                                    self.status_callback(
                                        f"[mlr] wait patience exhausted for profile '{profile.name}' (on_exhausted=wait); continuing to wait"
                                    )
                                continue
                        if exc.exit_code == ExitCode.BUDGET:
                            final_target_state = RunState.ABORTED
                        else:
                            final_target_state = RunState.FAILED
                        final_note = f"acquire failed: {exc.message}"
                        raise

                    active_session = str(acq["session"])
                    active_gpu = str(acq["gpu"])
                    # Stage 2: run_id no longer includes GPU name so cross-GPU runs share one outputs/ dir
                    run_id = make_run_id(plan.task, state.data["commit"]["short"])
                    attempt_start_mono = self.clock_fn()

                    # R5: Output isolation — refuse overwrite unless resuming
                    if not is_resume and active_attempt == 1:
                        ex_out = self.bridge.drive_exists(f"outputs/{run_id}/manifest.json")
                        if ex_out.get("exists"):
                            final_target_state = RunState.FAILED
                            final_note = f"output directory outputs/{run_id} already exists"
                            raise RunnerError(
                                ErrorClass.GUARDRAIL,
                                f"Output directory 'outputs/{run_id}' already exists on Drive. Use `resume` instead.",
                                exit_code=ExitCode.GUARDRAIL,
                            )

                    acq_ts = utc_now_iso()
                    usage_after_acq = acq.get("usage_after") or {}
                    cu_before_val = (acq.get("usage_before") or {}).get("balance") or usage_before.get("balance")
                    rate_after_acq = usage_after_acq.get("rate_per_hr")

                    state.data["attempts"].append(
                        {
                            "attempt": active_attempt,
                            "session": active_session,
                            "gpu": active_gpu,
                            "profile": profile.name,
                            "nvidia_smi_name": acq.get("nvidia_smi_name"),
                            "acquired_at": acq_ts,
                            "released_at": None,
                            "end_reason": None,
                            "cu_before": cu_before_val,
                            "cu_after": None,
                            "official_rate_per_hr": rate_after_acq if (rate_after_acq and rate_after_acq > 0) else None,
                        }
                    )
                    state.data["current"] = {
                        "attempt": active_attempt,
                        "session": active_session,
                        "gpu": active_gpu,
                        "run_id": run_id,
                        "active_job": None,
                        "active_step": None,
                    }
                    state.record_gpu(active_gpu)
                    state.save()

                    ledger.append(
                        "acquired",
                        attempt=active_attempt,
                        session=active_session,
                        gpu=active_gpu,
                        balance=usage_after_acq.get("balance") or cu_before_val,
                        rate_per_hr=rate_after_acq,
                        active_assignments=usage_after_acq.get("active_assignments"),
                        own_sessions=1,
                    )

                    # Telemetry Hook 1: best-effort queue wait & official rate record (deducting unlock_s)
                    total_wait_s = (
                        float(acq["waited_s"])
                        if acq.get("waited_s") is not None
                        else max(0.0, attempt_start_mono - acquire_start_mono)
                    )
                    gpu_unlock_s = float(unlock_map.get(active_gpu, 0.0)) * 60.0
                    eff_queue_wait_s = max(0.0, total_wait_s - gpu_unlock_s)
                    active_assign = usage_after_acq.get("active_assignments")
                    acq_contaminated = bool(
                        ledger.contaminated or (active_assign is not None and int(active_assign) > 1)
                    )
                    safe_upsert_telemetry(
                        self.state_root,
                        {
                            "ts": acq_ts,
                            "run_key": state.run_key,
                            "attempt": active_attempt,
                            "gpu": active_gpu,
                            "nvidia_smi": acq.get("nvidia_smi_name"),
                            "requested_gpus": list(candidate_gpus),
                            "unlock_s": gpu_unlock_s,
                            "queue_wait_s": round(eff_queue_wait_s, 1),
                            "censored": False,
                            "official_rate_per_hr": rate_after_acq if (rate_after_acq and float(rate_after_acq) > 0) else None,
                            "settled": False,
                            "contaminated": acq_contaminated,
                            "outcome": "acquired",
                        },
                    )

                    # PROVISIONING
                    state.transition(RunState.PROVISIONING, note=f"provisioning {active_session} ({active_gpu})")
                    try:
                        vm_info, effective_venv, ckpt_restored_on_vm = self._provision_vm(
                            plan,
                            state,
                            active_session,
                            active_gpu,
                            run_id,
                            active_attempt=active_attempt,
                            is_resume=is_resume,
                        )
                        executor.effective_venv = effective_venv
                    except RunnerError as exc:
                        if exc.retryable and active_attempt <= self.max_provisioning_retries:
                            self.operator.stop(active_session, verify=True)
                            executor.reset_session_state()
                            active_session = None
                            state.transition(RunState.ACQUIRING, note=f"retryable provisioning error: {exc.message}")
                            continue
                        raise

                    vm_is_fresh = True
                    state.transition(RunState.RUNNING, note=f"running steps on {active_gpu}")
                else:
                    run_id = str(state.data["current"]["run_id"])
                    reattach_mode = False
                    vm_is_fresh = False

                # RUNNING
                self._maybe_fault("RUNNING")
                cur_att_meta = next(
                    (a for a in state.data["attempts"] if a["attempt"] == active_attempt),
                    {"acquired_at": utc_now_iso(), "cu_before": None},
                )

                preempted = False
                rotated = False
                incompatible_gpu = False
                planned_handover = False
                budget_tripped = False
                user_aborted = False
                step_failed = False
                abort_sentinel = self._run_dir(state.run_key) / "ABORT"
                segments = plan.build_segments()
                ran_any_segment_on_vm = False

                for seg in segments:
                    # Check if this segment has any steps that still need to run on this VM
                    seg_needs_work = False
                    for st in seg.steps:
                        st_entry = state.data["steps"][st.id]
                        if st_entry["status"] != "done":
                            seg_needs_work = True
                            break
                        if st.rerun_on_new_vm and vm_is_fresh and st_entry.get("session") != active_session:
                            seg_needs_work = True
                            break
                        if st.is_benchmark and st_entry.get("gpu") and st_entry["gpu"] != active_gpu:
                            seg_needs_work = True
                            break
                    if not seg_needs_work:
                        continue

                    # Stage 3: At segment boundary, evaluate reuse-if-compatible vs cheapest-est handover
                    if ran_any_segment_on_vm and active_gpu and self._should_handover_segment(
                        current_gpu=active_gpu,
                        next_segment=seg,
                        plan=plan,
                        state=state,
                    ):
                        planned_handover = True
                        break

                    for step in seg.steps:
                        if abort_sentinel.exists():
                            user_aborted = True
                            break
                        st_entry = state.data["steps"][step.id]
                        if st_entry["status"] == "done":
                            # P0-1: Seed-like steps with rerun_on_new_vm re-execute on a fresh VM
                            if step.rerun_on_new_vm and vm_is_fresh and st_entry.get("session") != active_session:
                                st_entry["status"] = "pending"
                            elif step.is_benchmark and st_entry.get("gpu") and st_entry["gpu"] != active_gpu:
                                st_entry["status"] = "pending"
                            else:
                                continue

                        # P0-1: Fail-fast if resumable step is re-entering on attempt > 1 with NO ckpt restored
                        if (
                            step.resumable
                            and active_attempt > 1
                            and int(st_entry.get("attempts") or 0) > 0
                            and not ckpt_restored_on_vm
                        ):
                            final_target_state = RunState.FAILED
                            final_note = (
                                f"fail-fast: resumable step '{step.id}' on attempt {active_attempt} "
                                f"has no restored checkpoint from Drive ckpt/{state.run_key}"
                            )
                            raise RunnerError(
                                ErrorClass.INTEGRITY,
                                final_note,
                                exit_code=ExitCode.INTEGRITY,
                                retryable=False,
                                details={"step": step.id, "attempt": active_attempt, "run_key": state.run_key},
                            )

                        use_reattach = reattach_job if (reattach_step == step.id) else None
                        reattach_job = None
                        reattach_step = None

                        while True:
                            outcome = executor.run_step(
                                step=step,
                                session=active_session,  # type: ignore[arg-type]
                                gpu=active_gpu,  # type: ignore[arg-type]
                                run_id=run_id,
                                attempt_num=active_attempt,
                                attempt_started_iso=cur_att_meta["acquired_at"],
                                attempt_start_mono=attempt_start_mono,
                                cu_before=cur_att_meta.get("cu_before"),
                                reattach_job=use_reattach,
                            )
                            use_reattach = None

                            if outcome.status == "done":
                                st_entry["session"] = active_session
                                state.save()
                                break
                            if outcome.status == "preempted":
                                preempted = True
                                break
                            if outcome.status == "rotate":
                                rotated = True
                                break
                            if outcome.status == "incompatible_gpu":
                                incompatible_gpu = True
                                break
                            if outcome.status == "budget_tripped":
                                budget_tripped = True
                                break
                            if outcome.status == "aborted":
                                user_aborted = True
                                break
                            if st_entry["attempts"] <= step.max_retries:
                                continue
                            step_failed = True
                            break

                        if preempted or rotated or incompatible_gpu or budget_tripped or user_aborted or step_failed:
                            break

                    ran_any_segment_on_vm = True
                    if preempted or rotated or incompatible_gpu or planned_handover or budget_tripped or user_aborted or step_failed:
                        break

                if preempted:
                    preemptions += 1
                    state.transition(RunState.PREEMPTED, note=f"session {active_session} preempted")
                    self._maybe_fault("PREEMPTED")
                    self._release_session_for_reacquire(
                        state=state,
                        executor=executor,
                        session=active_session,
                        attempt_num=active_attempt,
                        end_reason="preempted",
                    )
                    active_session = None
                    if preemptions > self.max_preemptions:
                        final_target_state = RunState.FAILED
                        final_note = f"exceeded max preemptions ({self.max_preemptions})"
                        break
                    state.transition(RunState.ACQUIRING, note="re-acquiring after preemption")
                    continue

                if rotated:
                    self._release_session_for_reacquire(
                        state=state,
                        executor=executor,
                        session=active_session,
                        attempt_num=active_attempt,
                        end_reason="session_rotate",
                        sync_run_id=run_id,
                    )
                    active_session = None
                    state.transition(RunState.ACQUIRING, note="proactive 24h session rotation")
                    continue

                if incompatible_gpu:
                    self._release_session_for_reacquire(
                        state=state,
                        executor=executor,
                        session=active_session,
                        attempt_num=active_attempt,
                        end_reason="incompatible_gpu",
                    )
                    active_session = None
                    state.transition(RunState.ACQUIRING, note=f"re-acquiring after excluding GPU {active_gpu} (exit 78)")
                    continue

                if planned_handover:
                    self._release_session_for_reacquire(
                        state=state,
                        executor=executor,
                        session=active_session,
                        attempt_num=active_attempt,
                        end_reason="planned_handover",
                        sync_run_id=run_id,
                    )
                    active_session = None
                    state.transition(RunState.ACQUIRING, note="planned segment GPU handover")
                    continue

                if user_aborted:
                    final_target_state = RunState.ABORTED
                    final_note = "aborted via cooperative ABORT sentinel"
                elif budget_tripped:
                    final_target_state = RunState.ABORTED
                    final_note = "CU budget circuit-breaker tripped"
                elif step_failed:
                    final_target_state = RunState.FAILED
                    final_note = "step failed after exhausting retries"
                else:
                    final_target_state = RunState.DONE
                    final_note = "all steps completed"

                # COLLECTING
                state.transition(RunState.COLLECTING, note="collecting outputs and building manifest")
                try:
                    collected = self._collect_outputs(
                        plan=plan,
                        state=state,
                        ledger=ledger,
                        executor=executor,
                        session=active_session,  # type: ignore[arg-type]
                        gpu=active_gpu,  # type: ignore[arg-type]
                        run_id=run_id,
                        vm_info=vm_info,
                        effective_venv=effective_venv,
                        target_status=final_target_state.value.lower(),
                    )
                    state.data["teardown"]["collected"] = collected
                    state.save()
                    # S6: Missing manifest on Drive must NOT be marked DONE!
                    if not collected and final_target_state == RunState.DONE:
                        final_target_state = RunState.FAILED
                        final_note = "manifest.json missing on Drive after COLLECTING"
                except Exception as exc:
                    state.data["teardown"]["collected"] = False
                    state.save()
                    if final_target_state == RunState.DONE:
                        final_target_state = RunState.FAILED
                        final_note = f"collecting failed: {exc}"
                break

        except Exception as exc:
            if final_target_state == RunState.DONE:
                final_target_state = RunState.FAILED
            if not final_note:
                final_note = f"error: {exc}"
            raise
        finally:
            try:
                if state.state not in TERMINAL_STATES and state.state != RunState.AWAITING_DECISION:
                    if active_session is not None or state.data["teardown"]["required"]:
                        self._teardown(
                            state=state,
                            ledger=ledger,
                            session=active_session,
                            attempt_num=active_attempt,
                            gpu=active_gpu,
                            final_state=final_target_state,
                            note=final_note,
                        )
                        teardown_completed = True
                    else:
                        state.transition(final_target_state, note=final_note)
                        state.release_lock()
                        teardown_completed = True
            finally:
                if hb_handle is not None:
                    hb_handle.stop()
                # P2: Only unregister atexit emergency stop handler if teardown succeeded
                if teardown_completed:
                    atexit.unregister(_emergency_stop)
                try:
                    signal.signal(signal.SIGINT, prev_sigint)
                    if prev_sigbreak is not None and hasattr(signal, "SIGBREAK"):
                        signal.signal(signal.SIGBREAK, prev_sigbreak)
                except ValueError:
                    pass

        return {
            "run_key": state.run_key,
            "run_id": (state.data.get("current") or {}).get("run_id"),
            "state": state.state.value,
            "gpu_history": state.data.get("gpu_history", []),
            "teardown": state.data["teardown"],
            "cu": ledger.summarize_total(),
        }
