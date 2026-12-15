"""Route A MVP (Controlled Live-VM Session Handoff / Run Chaining) comprehensive unit & integration tests."""

from __future__ import annotations

import io
import json
import os
import socket
import threading
import time
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from colab_ml_runner.adapters.git import GitSnapshotInfo
from colab_ml_runner.cli import app
from colab_ml_runner.errors import ErrorClass, ExitCode, InvalidTransitionError, RunnerError
from colab_ml_runner.handoff import (
    HANDOFF_ACK_FILENAME,
    HANDOFF_ARMED_FILENAME,
    HANDOFF_CLAIM_FILENAME,
    HANDOFF_REJECTED_FILENAME,
    build_handoff_clean_script,
    build_verify_reused_inputs_script,
    build_write_input_meta_script,
    create_claim_exclusive,
    evaluate_handoff_eligibility,
    handoff_listener_alive,
    is_session_owned_by_other_live_run,
    parse_handoff_window_min,
    release_claim_if_owned,
    validate_claim_from_donor,
    validate_source_for_claimant,
    write_handoff_json,
)
from colab_ml_runner.hot_patch import RELEASE_REQUEST_FILENAME, submit_release
from colab_ml_runner.ledger import CULedger
from colab_ml_runner.manifest import build_manifest
from colab_ml_runner.plan import parse_plan_dict, validate_against_schema
from colab_ml_runner.stages import RunOrchestrator, sweep_orphans
from colab_ml_runner.state import RunState, StateStore, _is_pid_alive, utc_now_iso
from colab_ml_runner.steps import StepExecutor
from colab_ml_runner.telemetry import backfill_telemetry, read_telemetry_records, summarize_telemetry
from colab_ml_runner.wait_event import DEFAULT_UNTIL, wait_for_state, write_listener_heartbeat

from test_orchestrator_flows import RichFakeBridge, RichFakeOperator, _make_clock

SHA1 = "1111111111112222222222223333333333334444"
SHA2 = "2222222222223333333333334444444444445555"
SHA3 = "3333333333334444444444445555555555556666"


class FakeGitForHandoff:
    def __init__(self, *, sha: str, branch: str = "exp/handoff-test", repo_dir: Path | None = None) -> None:
        self.sha = sha
        self.branch = branch
        self.repo_dir = repo_dir or Path.cwd()

    def preflight_check(self, **kwargs: Any) -> GitSnapshotInfo:
        return GitSnapshotInfo(
            sha=self.sha,
            short=self.sha[:12],
            branch=self.branch,
            dirty=False,
            patch_path=None,
            patch_sha256=None,
        )

    def create_archive(self, dest_tar: Path) -> str:
        dest_tar.parent.mkdir(parents=True, exist_ok=True)
        dest_tar.write_bytes(f"tar-{self.sha}".encode("utf-8"))
        return self.sha[:64].ljust(64, "a")


class HandoffFakeBridge(RichFakeBridge):
    """Fake bridge tracking unpack/pull calls and simulating Drive sizes per path."""

    def __init__(
        self,
        *,
        existing_files: dict[str, int] | None = None,
        disk_free: int = 10**11,
        colab_config: str | None = None,
    ) -> None:
        super().__init__(existing_files={k: "x" for k in (existing_files or {})})
        self.file_sizes: dict[str, int] = dict(existing_files or {})
        self.disk_free = disk_free
        self.colab_config = colab_config
        self.backend = "drive-api"
        self.unpack_calls: list[dict[str, Any]] = []
        self.pull_calls: list[dict[str, Any]] = []

    def vm_info(self, session: str) -> dict[str, Any]:
        return {"python": "3.12.3", "gpu": "NVIDIA L40S / G4", "driver": "550", "cuda": "12.4", "disk_free": self.disk_free}

    def unpack(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.unpack_calls.append({"session": session, **kwargs})
        self.calls.append(("unpack", kwargs))
        return {"ok": True, "python_mismatch": False}

    def pull(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.pull_calls.append({"session": session, **kwargs})
        return super().pull(session, **kwargs)

    def drive_exists(self, remote_drive_rel: str) -> dict[str, Any]:
        exists = remote_drive_rel in self.drive_files
        return {"exists": exists, "size": int(self.file_sizes.get(remote_drive_rel, 100))}


class HandoffFakeOperator(RichFakeOperator):
    """Thread-safe fake operator simulating shared live VM filesystem metadata & GPU clean checks."""

    def __init__(
        self,
        *,
        gpu_sequence: list[str] | None = None,
        colab_config: str | None = None,
        gpu_clean_stdout: str = "GPU_CLEAN_CHECK=OK\n",
        handoff_clean_stdout: str = "HANDOFF_CLEAN_OK\n",
        venv_exists: bool = True,
        usage_balance: float = 1000.0,
        usage_rate: float = 10.0,
        step_gate: threading.Event | None = None,
        step_started: threading.Event | None = None,
    ) -> None:
        super().__init__(gpu_sequence=gpu_sequence or ["G4"])
        self.colab_config = colab_config
        self.gpu_clean_stdout = gpu_clean_stdout
        self.handoff_clean_stdout = handoff_clean_stdout
        self.venv_exists = venv_exists
        self.usage_balance = usage_balance
        self.usage_rate = usage_rate
        self.step_gate = step_gate
        self.step_started = step_started
        self._lock = threading.RLock()
        self.vm_input_meta: dict[str, dict[str, Any]] = {}
        self.vm_cleaned_count = 0
        self.code_extract_calls: list[str] = []
        self.exec_log: list[str] = []

    def acquire(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            res = super().acquire(**kwargs)
            sess = res["session"]
            if not any(s["name"] == sess for s in self.live_sessions):
                self.live_sessions.append({"name": sess, "gpu": res["gpu"]})
            return res

    def stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            self.live_sessions = [s for s in self.live_sessions if s.get("name") != session]
            return super().stop(session, **kwargs)

    def sessions(self) -> dict[str, Any]:
        with self._lock:
            return {"sessions": list(self.live_sessions), "count": len(self.live_sessions)}

    def usage(self) -> dict[str, Any]:
        with self._lock:
            if self.usage_script:
                return self.usage_script.pop(0)
            active = len(self.live_sessions)
            return {
                "balance": self.usage_balance,
                "rate_per_hr": self.usage_rate if active > 0 else 0.0,
                "active_assignments": active,
            }

    def job_launch(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            self.launched_jobs.append(kwargs)
            return {"job": kwargs["job"], "pgid": 999}

    def job_progress(self, **kwargs: Any) -> dict[str, Any]:
        if self.step_started is not None:
            self.step_started.set()
        if self.step_gate is not None:
            self.step_gate.wait(timeout=10.0)
        return {"state": "exited", "exit_code": 0}

    def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            self.exec_log.append(code[:80])
            if "CODE_EXTRACT_OK" in code:
                self.code_extract_calls.append(code)
                return {"stdout": "CODE_EXTRACT_OK\n", "stderr": "", "returncode": 0}
            if "VENV_EXISTS=" in code:
                return {"stdout": f"VENV_EXISTS={'1' if self.venv_exists else '0'}\n", "stderr": "", "returncode": 0}
            if "GPU_CLEAN_CHECK=" in code:
                return {"stdout": self.gpu_clean_stdout, "stderr": "", "returncode": 0}
            if "HANDOFF_CLEAN_OK" in code:
                self.vm_cleaned_count += 1
                return {"stdout": self.handoff_clean_stdout, "stderr": "", "returncode": 0}
            if "MLR_INPUT_META_WRITTEN=" in code:
                # Extract JSON dict embedded in updates = '...'
                for line in code.splitlines():
                    if line.startswith("updates = "):
                        raw_str = eval(line.split("=", 1)[1].strip(), {"__builtins__": {}})
                        self.vm_input_meta.update(json.loads(raw_str))
                        break
                return {"stdout": f"MLR_INPUT_META_WRITTEN={len(self.vm_input_meta)}\n", "stderr": "", "returncode": 0}
            if "MLR_INPUT_META_RESULT=" in code:
                expected: dict[str, Any] = {}
                for line in code.splitlines():
                    if line.startswith("expected = json.loads("):
                        inner = line[len("expected = json.loads(") : -1]
                        expected = json.loads(eval(inner, {"__builtins__": {}}))
                        break
                hits: list[str] = []
                misses: dict[str, str] = {}
                for alias, exp in expected.items():
                    rec = self.vm_input_meta.get(alias)
                    if not rec:
                        misses[alias] = "meta_missing"
                    elif rec.get("drive_path") != exp.get("drive_path"):
                        misses[alias] = "drive_path_changed"
                    elif rec.get("revision_sha") != exp.get("revision_sha"):
                        misses[alias] = "revision_changed"
                    elif int(rec.get("bytes", -1)) != int(exp.get("bytes", -2)):
                        misses[alias] = "bytes_changed"
                    else:
                        hits.append(alias)
                payload = json.dumps({"hits": sorted(hits), "misses": misses, "pruned": []})
                return {"stdout": f"MLR_INPUT_META_RESULT={payload}\n", "stderr": "", "returncode": 0}
            if "PIP_FREEZE_SHA256=" in code:
                return {"stdout": f"PIP_FREEZE_SHA256={'b' * 64}\n", "stderr": "", "returncode": 0}
            if "MLR_PULL_BYTES=" in code:
                return {"stdout": "MLR_PULL_BYTES=1000000000\n", "stderr": "", "returncode": 0}
            return {"stdout": "RCLONE_PIDS=\n", "stderr": "", "returncode": 0}


def _make_plan(
    task: str,
    *,
    gpus: list[str] | None = None,
    inputs: list[dict[str, Any]] | None = None,
    on_done: str = "teardown",
    handoff_timeout_min: float = 10.0,
    env_snapshot: str | None = "py312-torch",
    requirements_file: str | None = None,
    venv_path: str | None = None,
    high_mem: bool = False,
    max_gpu_hours: float = 6.0,
    session_max_hours: float = 23.3,
    requires: dict[str, Any] | None = None,
    numerics: dict[str, Any] | None = None,
    smoke: dict[str, Any] | None = None,
) -> Any:
    d: dict[str, Any] = {
        "task": task,
        "gpu_priority": gpus or ["G4"],
        "cu_budget": 60.0,
        "max_gpu_hours": max_gpu_hours,
        "session_max_hours": session_max_hours,
        "high_mem": high_mem,
        "on_done": on_done,
        "handoff_timeout_min": handoff_timeout_min,
        "inputs": inputs or [],
        "steps": [
            {"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "max_retries": 0},
        ],
    }
    if env_snapshot is not None:
        d["env_snapshot"] = env_snapshot
    if requirements_file is not None:
        d["requirements_file"] = requirements_file
    if venv_path is not None:
        d["venv_path"] = venv_path
    if requires is not None:
        d["requires"] = requires
    if numerics is not None:
        d["numerics"] = numerics
    if smoke is not None:
        d["smoke"] = smoke
    return parse_plan_dict(d)


# ================================================================ 1. FSM, Schema, Plan & Helpers


def test_fsm_handoff_wait_strict_transitions(tmp_path: Path) -> None:
    st = StateStore.create_initial(
        state_path=tmp_path / "run_state.json",
        run_key="demo-111111111111",
        task="demo",
        commit_sha=SHA1,
        commit_short=SHA1[:12],
        branch="exp/demo",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["G4"],
        cu_budget=50.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    st.transition(RunState.PREFLIGHT)
    st.transition(RunState.ACQUIRING)
    st.transition(RunState.PROVISIONING)
    st.transition(RunState.RUNNING)
    # Cannot jump directly from RUNNING -> HANDOFF_WAIT
    with pytest.raises(InvalidTransitionError):
        st.transition(RunState.HANDOFF_WAIT)

    st.transition(RunState.COLLECTING)
    st.transition(RunState.HANDOFF_WAIT, note="waiting for run2")
    validate_against_schema(st.data, "run_state.schema.json")

    # HANDOFF_WAIT can NEVER revert to RUNNING / PROVISIONING / ACQUIRING / HOLDING
    for forbidden in (RunState.RUNNING, RunState.PROVISIONING, RunState.ACQUIRING, RunState.HOLDING):
        with pytest.raises(InvalidTransitionError):
            st.transition(forbidden)

    # Allowed: HANDOFF_WAIT -> DONE
    st.transition(RunState.DONE, note="handed off")
    assert st.state == RunState.DONE

    # Also allowed: HANDOFF_WAIT -> TEARDOWN -> DONE
    st2 = StateStore.create_initial(
        state_path=tmp_path / "run_state2.json",
        run_key="demo2-111111111111",
        task="demo2",
        commit_sha=SHA1,
        commit_short=SHA1[:12],
        branch="exp/demo2",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["G4"],
        cu_budget=50.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    for target in (
        RunState.PREFLIGHT,
        RunState.ACQUIRING,
        RunState.PROVISIONING,
        RunState.RUNNING,
        RunState.COLLECTING,
        RunState.HANDOFF_WAIT,
        RunState.TEARDOWN,
        RunState.DONE,
    ):
        st2.transition(target)
    assert st2.state == RunState.DONE


def test_plan_handoff_fields_and_window_parser() -> None:
    p = _make_plan("t1", on_done="handoff", handoff_timeout_min=12.5)
    assert p.on_done == "handoff"
    assert p.handoff_timeout_min == 12.5
    assert p.to_dict()["on_done"] == "handoff"
    assert p.to_dict()["handoff_timeout_min"] == 12.5

    p_def = _make_plan("t2")
    assert p_def.on_done == "teardown"
    assert "on_done" not in p_def.to_dict()

    with pytest.raises(RunnerError) as ei:
        _make_plan("t3", on_done="invalid_mode")
    assert ei.value.exit_code == ExitCode.USAGE

    with pytest.raises(RunnerError) as ei2:
        _make_plan("t4", on_done="handoff", handoff_timeout_min=16.0)
    assert ei2.value.exit_code == ExitCode.USAGE

    assert parse_handoff_window_min("10m") == 10.0
    assert parse_handoff_window_min("300s") == 5.0
    assert parse_handoff_window_min("7.5") == 7.5
    assert parse_handoff_window_min("0.2h") == 12.0
    for bad in ("0m", "20m", "-5m", "bogus"):
        with pytest.raises(RunnerError):
            parse_handoff_window_min(bad)


def test_windows_pid_alive_and_atomic_write(tmp_path: Path) -> None:
    assert _is_pid_alive(os.getpid()) is True
    assert _is_pid_alive(0) is False
    assert _is_pid_alive(-1) is False
    assert _is_pid_alive(99999999) is False

    target = tmp_path / "HANDOFF_ACK.json"
    write_handoff_json(target, {"claim_id": "abc", "v": 1})
    write_handoff_json(target, {"claim_id": "abc", "v": 2})
    assert json.loads(target.read_text(encoding="utf-8"))["v"] == 2


# ================================================================ 2. O_EXCL Concurrency & Stale Claim


def test_o_excl_concurrent_claim_only_one_winner(tmp_path: Path) -> None:
    claim_path = tmp_path / "runs" / "donor-111" / HANDOFF_CLAIM_FILENAME
    barrier = threading.Barrier(6)
    winners: list[int] = []
    losers: list[int] = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        barrier.wait()
        try:
            create_claim_exclusive(
                claim_path,
                {
                    "claim_id": f"c-{idx}",
                    "run2_key": f"r2-{idx}",
                    "run2_pid": os.getpid(),
                    "run2_host": socket.gethostname(),
                },
                state_root=tmp_path,
            )
            with lock:
                winners.append(idx)
        except RunnerError as exc:
            assert exc.error_class == ErrorClass.GUARDRAIL
            with lock:
                losers.append(idx)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(winners) == 1
    assert len(losers) == 5
    stored = json.loads(claim_path.read_text(encoding="utf-8"))
    assert stored["claim_id"] == f"c-{winners[0]}"
    # Loser release_claim_if_owned must NOT delete winner's claim!
    assert release_claim_if_owned(claim_path, "wrong-claim-id") is False
    assert claim_path.is_file()
    assert release_claim_if_owned(claim_path, stored["claim_id"]) is True
    assert not claim_path.exists()


def test_o_excl_reaps_dead_pid_stale_claim(tmp_path: Path) -> None:
    claim_path = tmp_path / "runs" / "donor-111" / HANDOFF_CLAIM_FILENAME
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    claim_path.write_text(
        json.dumps(
            {
                "claim_id": "dead-claim",
                "run2_key": "dead-run2",
                "run2_pid": 99999999,
                "run2_host": socket.gethostname(),
            }
        ),
        encoding="utf-8",
    )
    create_claim_exclusive(
        claim_path,
        {
            "claim_id": "live-claim",
            "run2_key": "live-run2",
            "run2_pid": os.getpid(),
            "run2_host": socket.gethostname(),
        },
        state_root=tmp_path,
        pid_alive=lambda pid: pid == os.getpid(),
    )
    assert json.loads(claim_path.read_text(encoding="utf-8"))["claim_id"] == "live-claim"


# ================================================================ 3. Real Execution of VM Hygiene & Input-Meta Scripts


def _exec_script_stdout(script: str) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        exec(compile(script, "<vm-script>", "exec"), {})
    return buf.getvalue()


def test_vm_handoff_clean_script_wipes_ckpt_jobs_out_and_preserves_inputs_scratch(tmp_path: Path) -> None:
    mlr_root = tmp_path / "mlr"
    ckpt_dir = mlr_root / "ckpt"
    jobs_dir = mlr_root / "jobs"
    out_dir = mlr_root / "out" / "run1-id"
    smoke_dir = mlr_root / "smoke" / "run1-id"
    code_snap = mlr_root / "code_snapshot"
    inputs_dir = mlr_root / "inputs"
    scratch_dir = mlr_root / "scratch"

    for d in (ckpt_dir / "sub", jobs_dir / "train-a1", out_dir / "results", smoke_dir, code_snap, inputs_dir / "data", scratch_dir):
        d.mkdir(parents=True, exist_ok=True)
    (ckpt_dir / "last.pt").write_bytes(b"ckpt1")
    (ckpt_dir / "sub" / "best.pt").write_bytes(b"best1")
    (jobs_dir / "train-a1" / "progress.json").write_text("{}", encoding="utf-8")
    (out_dir / "results" / "eval.json").write_text("{}", encoding="utf-8")
    (smoke_dir / "s.log").write_text("ok", encoding="utf-8")
    (code_snap / "code-111.tar").write_bytes(b"tar")
    (mlr_root / "manifest_meta.json").write_text("{}", encoding="utf-8")
    (inputs_dir / "data" / "train.h5").write_bytes(b"0123456789")
    (inputs_dir / ".mlr_input_meta.json").write_text("{}", encoding="utf-8")
    (scratch_dir / "memmap.bin").write_bytes(b"warm-cache")

    script = build_handoff_clean_script(
        ckpt_dir=str(ckpt_dir),
        jobs_dir=str(jobs_dir),
        out_dir=str(out_dir),
        smoke_dir=str(smoke_dir),
        mlr_root=str(mlr_root),
    )
    out = _exec_script_stdout(script)
    assert "HANDOFF_CLEAN_OK" in out
    assert list(ckpt_dir.iterdir()) == []
    assert list(jobs_dir.iterdir()) == []
    assert not out_dir.exists()
    assert not smoke_dir.exists()
    assert list(code_snap.iterdir()) == []
    assert not (mlr_root / "manifest_meta.json").exists()
    # Preserved warm data & scratch caches!
    assert (inputs_dir / "data" / "train.h5").read_bytes() == b"0123456789"
    assert (inputs_dir / ".mlr_input_meta.json").is_file()
    assert (scratch_dir / "memmap.bin").read_bytes() == b"warm-cache"


def test_vm_input_meta_script_hit_drift_truncation_and_prune(tmp_path: Path) -> None:
    inputs_dir = tmp_path / "inputs"
    meta_path = inputs_dir / ".mlr_input_meta.json"
    for alias, content in (
        ("same", b"A" * 20),
        ("rev_drift", b"B" * 20),
        ("path_drift", b"C" * 20),
        ("trunc", b"D" * 5),  # truncated on disk (< 20 expected)
        ("unused", b"E" * 20),
    ):
        d = inputs_dir / alias
        d.mkdir(parents=True, exist_ok=True)
        (d / "file.bin").write_bytes(content)

    write_script = build_write_input_meta_script(
        {
            "same": {"id": "d1", "drive_path": "ds/same", "revision_sha": "r1", "bytes": 20},
            "rev_drift": {"id": "d2", "drive_path": "ds/rev", "revision_sha": "r1", "bytes": 20},
            "path_drift": {"id": "d3", "drive_path": "ds/old", "revision_sha": "r1", "bytes": 20},
            "trunc": {"id": "d4", "drive_path": "ds/trunc", "revision_sha": "r1", "bytes": 20},
            "unused": {"id": "d5", "drive_path": "ds/unused", "revision_sha": "r1", "bytes": 20},
        },
        inputs_dir=str(inputs_dir),
        meta_path=str(meta_path),
    )
    assert "MLR_INPUT_META_WRITTEN=5" in _exec_script_stdout(write_script)

    verify_script = build_verify_reused_inputs_script(
        {
            "same": {"drive_path": "ds/same", "revision_sha": "r1", "bytes": 20},
            "rev_drift": {"drive_path": "ds/rev", "revision_sha": "r2", "bytes": 20},
            "path_drift": {"drive_path": "ds/new", "revision_sha": "r1", "bytes": 20},
            "trunc": {"drive_path": "ds/trunc", "revision_sha": "r1", "bytes": 20},
            "brand_new": {"drive_path": "ds/new2", "revision_sha": "r1", "bytes": 10},
        },
        inputs_dir=str(inputs_dir),
        meta_path=str(meta_path),
        prune_unused=True,
    )
    out = _exec_script_stdout(verify_script)
    res_line = [ln for ln in out.splitlines() if ln.startswith("MLR_INPUT_META_RESULT=")][0]
    res = json.loads(res_line.split("=", 1)[1])

    assert res["hits"] == ["same"]
    assert res["misses"]["rev_drift"] == "revision_changed"
    assert res["misses"]["path_drift"] == "drive_path_changed"
    assert res["misses"]["trunc"].startswith("target_truncated")
    assert res["misses"]["brand_new"] == "meta_missing"
    assert res["pruned"] == ["unused"]

    # Stale dirs & pruned dirs were cleanly wiped; only 'same' remains
    assert (inputs_dir / "same" / "file.bin").is_file()
    for removed in ("rev_drift", "path_drift", "trunc", "unused"):
        assert not (inputs_dir / removed).exists()


# ================================================================ 4. Compatibility Fail-Fast Gates (0 CU)


def _seed_donor_state(
    state_root: Path,
    *,
    run_key: str = "donor-111111111111",
    state_val: RunState = RunState.HANDOFF_WAIT,
    session: str = "mlr-donor-a1",
    gpu: str = "G4",
    vm_born_at: str | None = None,
    colab_config: str | None = None,
    env_snapshot: str | None = "py312-torch",
    requirements_file: str | None = None,
    requirements_sha256: str | None = None,
    venv_path: str | None = None,
    high_mem: bool = False,
    pid: int | None = None,
) -> StateStore:
    born = vm_born_at or utc_now_iso()
    st = StateStore.create_initial(
        state_path=state_root / "runs" / run_key / "run_state.json",
        run_key=run_key,
        task="donor",
        commit_sha=SHA1,
        commit_short=SHA1[:12],
        branch="exp/donor",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=[gpu],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
        colab_config=colab_config,
    )
    st.data["config"]["env_snapshot"] = env_snapshot
    st.data["config"]["requirements_file"] = requirements_file
    st.data["config"]["requirements_sha256"] = requirements_sha256
    st.data["config"]["venv_path"] = venv_path
    st.data["config"]["high_mem"] = high_mem
    st.data["config"]["session_max_hours"] = 23.3
    st.data["state"] = state_val.value
    st.data["attempts"] = [
        {
            "attempt": 1,
            "session": session,
            "gpu": gpu,
            "acquired_at": born,
            "vm_born_at": born,
            "released_at": None,
            "end_reason": None,
            "cu_before": 1000.0,
            "cu_after": None,
            "official_rate_per_hr": 10.0,
        }
    ]
    st.data["current"] = {
        "attempt": 1,
        "session": session,
        "gpu": gpu,
        "run_id": f"{run_key}-20261214",
        "vm_born_at": born,
        "active_job": None,
        "active_step": None,
    }
    st.data["lock"]["pid"] = os.getpid() if pid is None else pid
    st.data["lock"]["host"] = socket.gethostname()
    st.data["lock"]["heartbeat_at"] = utc_now_iso()
    st.save()
    return st


def test_compatibility_gates_reject_mismatches_at_zero_cu(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    req_file = repo / "requirements.lock"
    req_file.write_text("torch==2.5.0\n", encoding="utf-8")

    _seed_donor_state(
        tmp_path,
        colab_config=str(tmp_path / "track_a.json"),
        env_snapshot="py312-torch",
        requirements_file="requirements.lock",
        requirements_sha256="deadbeef" * 8,
        venv_path="/content/.venv",
        high_mem=False,
        gpu="L4",
    )

    # 1. colab_config mismatch
    with pytest.raises(RunnerError) as e1:
        validate_source_for_claimant(
            source_run_key="donor-111111111111",
            state_root=tmp_path,
            plan=_make_plan("t2", gpus=["L4"], env_snapshot="py312-torch", requirements_file="requirements.lock", venv_path="/content/.venv"),
            claimant_colab_config=str(tmp_path / "track_b.json"),
            claimant_repo_dir=repo,
        )
    assert e1.value.details["gate"] == "colab_config_mismatch"

    # 2. Hardware [requires] mismatch (L4 has 24 GB < 40 GB min_vram_gb)
    with pytest.raises(RunnerError) as e2:
        validate_source_for_claimant(
            source_run_key="donor-111111111111",
            state_root=tmp_path,
            plan=_make_plan("t2", gpus=["L4", "G4"], requires={"min_vram_gb": 40}, env_snapshot="py312-torch", requirements_file="requirements.lock", venv_path="/content/.venv"),
            claimant_colab_config=str(tmp_path / "track_a.json"),
            claimant_repo_dir=repo,
        )
    assert e2.value.details["gate"] == "hardware_incompatible"

    # 3. high_mem=True requested on high_mem=False donor
    with pytest.raises(RunnerError) as e3:
        validate_source_for_claimant(
            source_run_key="donor-111111111111",
            state_root=tmp_path,
            plan=_make_plan("t2", gpus=["L4"], high_mem=True, env_snapshot="py312-torch", requirements_file="requirements.lock", venv_path="/content/.venv"),
            claimant_colab_config=str(tmp_path / "track_a.json"),
            claimant_repo_dir=repo,
        )
    assert e3.value.details["gate"] == "high_mem_incompatible"

    # 4. env_snapshot mismatch
    with pytest.raises(RunnerError) as e4:
        validate_source_for_claimant(
            source_run_key="donor-111111111111",
            state_root=tmp_path,
            plan=_make_plan("t2", gpus=["L4"], env_snapshot="py312-other", requirements_file="requirements.lock", venv_path="/content/.venv"),
            claimant_colab_config=str(tmp_path / "track_a.json"),
            claimant_repo_dir=repo,
        )
    assert e4.value.details["gate"] == "env_incompatible"
    assert e4.value.details["field"] == "env_snapshot"

    # 5. requirements_file content SHA256 drift
    with pytest.raises(RunnerError) as e5:
        validate_source_for_claimant(
            source_run_key="donor-111111111111",
            state_root=tmp_path,
            plan=_make_plan("t2", gpus=["L4"], env_snapshot="py312-torch", requirements_file="requirements.lock", venv_path="/content/.venv"),
            claimant_colab_config=str(tmp_path / "track_a.json"),
            claimant_repo_dir=repo,
        )
    assert e5.value.details["gate"] == "env_incompatible"
    assert e5.value.details["field"] == "requirements_sha256"

    # 5b. P2-1 fail-closed: target requirements_file missing on disk must also fail fast
    req_file.unlink()
    with pytest.raises(RunnerError) as e5b:
        validate_source_for_claimant(
            source_run_key="donor-111111111111",
            state_root=tmp_path,
            plan=_make_plan("t2", gpus=["L4"], env_snapshot="py312-torch", requirements_file="requirements.lock", venv_path="/content/.venv"),
            claimant_colab_config=str(tmp_path / "track_a.json"),
            claimant_repo_dir=repo,
        )
    assert e5b.value.details["gate"] == "env_incompatible"
    assert e5b.value.details["field"] == "requirements_sha256"
    assert "missing" in e5b.value.message

    # 6. Remaining 24h rotation headroom < 2.0h
    old_born = (datetime.now(timezone.utc) - timedelta(hours=21.8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _seed_donor_state(
        tmp_path,
        run_key="oldvm-111111111111",
        vm_born_at=old_born,
        env_snapshot="py312-torch",
        gpu="G4",
    )
    with pytest.raises(RunnerError) as e6:
        validate_source_for_claimant(
            source_run_key="oldvm-111111111111",
            state_root=tmp_path,
            plan=_make_plan("t2", gpus=["G4"], env_snapshot="py312-torch"),
            claimant_colab_config=None,
            claimant_repo_dir=repo,
        )
    assert e6.value.details["gate"] == "session_headroom"


# ================================================================ 5. End-to-End 2-Run & 3-Run Chaining


def test_e2e_interactive_handoff_zero_reacquire_and_input_cache_hit(tmp_path: Path) -> None:
    """Full 2-thread 3-phase CLAIM -> ACK -> ARMED handoff in interactive HANDOFF_WAIT mode."""
    cfg_path = tmp_path / "track_a_mlr.json"
    cfg_path.write_text("{}", encoding="utf-8")

    op = HandoffFakeOperator(gpu_sequence=["G4"], colab_config=str(cfg_path))
    bridge = HandoffFakeBridge(
        existing_files={
            "cache/datasets/big_shared": 40_000_000,
            "cache/datasets/v1_only": 1_000_000,
            "cache/datasets/v2_new": 2_000_000,
        },
        colab_config=str(cfg_path),
    )

    plan1 = _make_plan(
        "batch1",
        gpus=["G4"],
        on_done="handoff",
        handoff_timeout_min=10.0,
        env_snapshot="py312-torch",
        inputs=[
            {"alias": "big", "kind": "dataset", "id": "big", "revision": "v1", "drive_path": "cache/datasets/big_shared"},
            {"alias": "extra", "kind": "dataset", "id": "ex", "revision": "v1", "drive_path": "cache/datasets/v1_only"},
        ],
    )
    plan2 = _make_plan(
        "batch2",
        gpus=["G4"],
        on_done="teardown",
        env_snapshot="py312-torch",
        inputs=[
            {"alias": "big", "kind": "dataset", "id": "big", "revision": "v1", "drive_path": "cache/datasets/big_shared"},
            {"alias": "extra", "kind": "dataset", "id": "ex", "revision": "v2", "drive_path": "cache/datasets/v2_new"},
        ],
    )

    run1_key = f"batch1-{SHA1[:12]}"
    # Register a live wait-event listener watching HANDOFF_WAIT for run1
    write_listener_heartbeat(
        tmp_path,
        run1_key,
        pid=os.getpid(),
        until=DEFAULT_UNTIL,
        started_at=utc_now_iso(),
    )
    assert handoff_listener_alive(tmp_path, run1_key) is True

    in_handoff_wait = threading.Event()
    res1_box: dict[str, Any] = {}
    err1_box: list[BaseException] = []

    def _r1_fault(stage: str) -> None:
        if stage == "HANDOFF_WAIT":
            in_handoff_wait.set()

    orch1 = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.05,
        handoff_armed_timeout_s=5.0,
        fault_hook=_r1_fault,
    )

    def _run1() -> None:
        try:
            res1_box["res"] = orch1.run(plan1)
        except BaseException as exc:
            err1_box.append(exc)

    t1 = threading.Thread(target=_run1)
    t1.start()
    assert in_handoff_wait.wait(timeout=5.0), f"Run 1 never entered HANDOFF_WAIT (err={err1_box})"

    pulls_before_r2 = len(bridge.pull_calls)
    unpacks_before_r2 = len(bridge.unpack_calls)
    assert len(op.acquire_calls) == 1
    assert len(op.stopped_sessions) == 0

    orch2 = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA2, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.05,
        handoff_wait_timeout_s=10.0,
    )
    res2 = orch2.run(plan2, reuse_vm_from=run1_key)
    t1.join(timeout=5.0)
    assert not err1_box, f"Run 1 raised: {err1_box}"
    res1 = res1_box["res"]

    # Assertions: Run 1 & Run 2 both DONE, shared exact same VM session, only 1 acquire & 1 stop total!
    assert res1["state"] == "DONE"
    assert res1["handed_off_to"] == res2["run_key"]
    assert res2["state"] == "DONE"
    assert res2["reused_vm_from"] == run1_key
    assert len(op.acquire_calls) == 1
    assert op.stopped_sessions == ["mlr-batch1-a1"]  # Stopped ONCE by Run 2 at the end!
    assert op.vm_cleaned_count == 1  # Zero-contamination VM wipe ran before ACK!

    # Run 2 skipped bridge.unpack (reused warm venv) & skipped pulling 'big' (0s cache hit!)
    assert len(bridge.unpack_calls) == unpacks_before_r2
    r2_pulls = bridge.pull_calls[pulls_before_r2:]
    r2_pulled_srcs = [c["src_drive_rel"] for c in r2_pulls]
    assert "cache/datasets/big_shared" not in r2_pulled_srcs  # 0s cache hit!
    assert "cache/datasets/v2_new" in r2_pulled_srcs  # Changed input pulled incrementally!
    assert any("code-" in s for s in r2_pulled_srcs)  # Run 2 code.tar pulled & atomically rebuilt!

    # Validate Run 1 & Run 2 persisted states against run_state.schema.json
    st1 = StateStore.load(tmp_path / "runs" / run1_key / "run_state.json")
    st2 = StateStore.load(tmp_path / "runs" / res2["run_key"] / "run_state.json")
    validate_against_schema(st1.data, "run_state.schema.json")
    validate_against_schema(st2.data, "run_state.schema.json")

    assert st1.data["current"]["session"] is None  # Ownership relinquished
    assert st1.data["teardown"]["handed_off_to"] == res2["run_key"]
    assert st1.data["teardown"]["settlement_mode"] == "handoff_estimated"
    assert st1.data["attempts"][0]["end_reason"] == "handed_off"
    assert st1.data["attempts"][0]["settlement_mode"] == "handoff_estimated"

    # vm_born_at strictly inherited from Run 1!
    assert st2.data["attempts"][0]["vm_born_at"] == st1.data["attempts"][0]["vm_born_at"]
    assert st2.data["reused_vm_from"] == run1_key
    assert st2.data["handoff"]["reused_input_hits"] == ["big"]

    # Validate CU ledger events against cu_ledger.schema.json
    lg1 = CULedger(tmp_path / "runs" / run1_key / "cu_ledger.jsonl", run1_key)
    lg2 = CULedger(tmp_path / "runs" / res2["run_key"] / "cu_ledger.jsonl", res2["run_key"])
    for ev in lg1.read_events() + lg2.read_events():
        validate_against_schema(ev, "cu_ledger.schema.json")
    assert any(ev["event"] == "handoff_out" for ev in lg1.read_events())
    assert any(ev["event"] == "handoff_in" for ev in lg2.read_events())

    # Telemetry isolation: neither Run 1 handoff_out nor Run 2 reused_vm polluted telemetry.jsonl billing rates!
    recs = read_telemetry_records(tmp_path / "telemetry.jsonl")
    assert all(not r["settled"] for r in recs)
    assert all(r["run_key"] != res2["run_key"] for r in recs)
    # Backfill also preserves telemetry purity (never marks handoff_estimated or reused_vm as settled!)
    backfill_telemetry(tmp_path)
    recs_after_bf = read_telemetry_records(tmp_path / "telemetry.jsonl")
    assert all(not r["settled"] for r in recs_after_bf)
    r2_bf = [r for r in recs_after_bf if r["run_key"] == res2["run_key"]]
    assert all(r["queue_wait_s"] is None and r["cu_per_hr"] is None for r in r2_bf)


def test_e2e_prequeued_zero_idle_handoff_while_donor_running(tmp_path: Path) -> None:
    """Run 2 pre-queues while Run 1 is still RUNNING (even with default on_done='teardown') -> seamless handoff!"""
    step_started = threading.Event()
    step_gate = threading.Event()
    op = HandoffFakeOperator(gpu_sequence=["G4"], step_started=step_started, step_gate=step_gate)
    bridge = HandoffFakeBridge(existing_files={"cache/datasets/shared": 1000})

    # Note: plan1 uses DEFAULT on_done="teardown" (no wait-event listener!)
    plan1 = _make_plan(
        "preq1",
        gpus=["G4"],
        on_done="teardown",
        env_snapshot=None,
        inputs=[{"alias": "ds", "kind": "dataset", "id": "ds", "revision": "v1", "drive_path": "cache/datasets/shared"}],
    )
    plan2 = _make_plan(
        "preq2",
        gpus=["G4"],
        on_done="teardown",
        env_snapshot=None,
        inputs=[{"alias": "ds", "kind": "dataset", "id": "ds", "revision": "v1", "drive_path": "cache/datasets/shared"}],
    )
    run1_key = f"preq1-{SHA1[:12]}"
    res1_box: dict[str, Any] = {}
    res2_box: dict[str, Any] = {}
    errs: list[BaseException] = []

    orch1 = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.05,
        handoff_armed_timeout_s=5.0,
    )
    claimed_ev = threading.Event()
    orch2 = RunOrchestrator(
        operator=HandoffFakeOperator(gpu_sequence=["G4"]),  # replaced below with shared op
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA2, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.05,
        handoff_wait_timeout_s=10.0,
        fault_hook=lambda st: claimed_ev.set() if st == "HANDOFF_CLAIMED" else None,
    )
    orch2.operator = op

    t1 = threading.Thread(target=lambda: res1_box.__setitem__("res", orch1.run(plan1)))
    t1.start()
    assert step_started.wait(timeout=5.0), "Run 1 never started RUNNING step"

    def _run2() -> None:
        try:
            res2_box["res"] = orch2.run(plan2, reuse_vm_from=run1_key)
        except BaseException as exc:
            errs.append(exc)

    t2 = threading.Thread(target=_run2)
    t2.start()
    assert claimed_ev.wait(timeout=5.0), f"Run 2 never wrote pre-queued claim (errs={errs})"
    assert (tmp_path / "runs" / run1_key / HANDOFF_CLAIM_FILENAME).is_file()

    # Release Run 1's step -> finishes RUNNING -> COLLECTING -> sees pre-queued claim -> hands off!
    step_gate.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not errs, f"Run 2 raised: {errs}"
    assert res1_box["res"]["state"] == "DONE"
    assert res1_box["res"]["handed_off_to"] == res2_box["res"]["run_key"]
    assert res2_box["res"]["state"] == "DONE"
    assert res2_box["res"]["reused_vm_from"] == run1_key
    assert len(op.acquire_calls) == 1
    assert op.stopped_sessions == ["mlr-preq1-a1"]


# ================================================================ 6. Crash / Timeout / Safety Stress Tests


def test_armed_timeout_keeps_donor_hooks_and_runs_full_teardown(tmp_path: Path) -> None:
    """If Run 2 never writes HANDOFF_ARMED.json within timeout, Run 1 retracts ACK and stops VM."""
    op = HandoffFakeOperator(gpu_sequence=["G4"])
    bridge = HandoffFakeBridge()
    plan1 = _make_plan("armto", gpus=["G4"], on_done="handoff", env_snapshot=None)
    run1_key = f"armto-{SHA1[:12]}"
    run2_key = f"stalled-{SHA2[:12]}"

    # Seed a stalled Run 2 in ACQUIRING that owns a valid claim but never replies ARMED
    r2_dir = tmp_path / "runs" / run2_key
    r2_st = StateStore.create_initial(
        state_path=r2_dir / "run_state.json",
        run_key=run2_key,
        task="stalled",
        commit_sha=SHA2,
        commit_short=SHA2[:12],
        branch="exp/s",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["G4"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    r2_st.data["state"] = RunState.ACQUIRING.value
    r2_st.data["current"] = {"attempt": 1, "session": "mlr-armto-a1", "gpu": "G4", "run_id": f"{run2_key}-x"}
    r2_st.touch_heartbeat(save=True)

    # Plant pre-queued claim once Run 1 reaches COLLECTING
    def _plant_claim(stage: str) -> None:
        if stage == "COLLECTING":
            create_claim_exclusive(
                tmp_path / "runs" / run1_key / HANDOFF_CLAIM_FILENAME,
                {
                    "claim_id": "cid-stall",
                    "donor_run_key": run1_key,
                    "run2_key": run2_key,
                    "run2_pid": os.getpid(),
                    "run2_host": socket.gethostname(),
                    "session": "mlr-armto-a1",
                    "gpu": "G4",
                    "colab_config": None,
                },
                state_root=tmp_path,
            )

    clock, sleep = _make_clock()
    orch1 = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.5,
        handoff_armed_timeout_s=2.0,
        clock_fn=clock,
        sleep_fn=sleep,
        handoff_listener_check=lambda *_: True,
        fault_hook=_plant_claim,
    )
    res1 = orch1.run(plan1)
    assert res1["state"] == "DONE"
    # Donor MUST have stopped the VM cleanly!
    assert op.stopped_sessions == ["mlr-armto-a1"]
    assert not (r2_dir / HANDOFF_ACK_FILENAME).exists()  # Retracted!
    assert (r2_dir / HANDOFF_REJECTED_FILENAME).is_file()  # Rejection written!
    st1 = StateStore.load(tmp_path / "runs" / run1_key / "run_state.json")
    assert st1.data["handoff"]["resolution"] == "armed_timeout"


def test_claimant_abort_before_ack_never_stops_donor_vm(tmp_path: Path) -> None:
    """Run 2 aborting/crashing BEFORE receiving HANDOFF_ACK must NEVER call operator.stop on Run 1's VM!"""
    _seed_donor_state(tmp_path, run_key="donor-111111111111", state_val=RunState.RUNNING, session="mlr-donor-a1", gpu="G4", env_snapshot=None)
    op = HandoffFakeOperator(gpu_sequence=["G4"])
    op.live_sessions = [{"name": "mlr-donor-a1", "gpu": "G4"}]
    bridge = HandoffFakeBridge()
    plan2 = _make_plan("abort2", gpus=["G4"], env_snapshot=None)
    run2_key = f"abort2-{SHA2[:12]}"

    def _inject_abort(stage: str) -> None:
        if stage == "HANDOFF_CLAIMED":
            (tmp_path / "runs" / run2_key / "ABORT").write_text("{}", encoding="utf-8")

    orch2 = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA2, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        handoff_poll_interval_s=0.01,
        fault_hook=_inject_abort,
    )
    with pytest.raises(RunnerError):
        orch2.run(plan2, reuse_vm_from="donor-111111111111")

    # CRITICAL: Run 2 was NOT armed -> ZERO stop calls on donor's live VM!
    assert op.stopped_sessions == []
    assert not (tmp_path / "runs" / "donor-111111111111" / HANDOFF_CLAIM_FILENAME).exists()
    st2 = StateStore.load(tmp_path / "runs" / run2_key / "run_state.json")
    assert st2.state == RunState.ABORTED
    assert st2.data["current"] is None


def test_claimant_crash_after_arming_stops_vm_zero_orphan(tmp_path: Path) -> None:
    """If Run 2 crashes AFTER arming Layer 1/2 hooks (even right before writing ARMED), Run 2 stops VM."""
    donor_key = "donor-111111111111"
    run2_key = f"crash2-{SHA2[:12]}"
    _seed_donor_state(tmp_path, run_key=donor_key, state_val=RunState.HANDOFF_WAIT, session="mlr-donor-a1", gpu="G4", env_snapshot=None)
    op = HandoffFakeOperator(gpu_sequence=["G4"])
    op.live_sessions = [{"name": "mlr-donor-a1", "gpu": "G4"}]
    bridge = HandoffFakeBridge()
    plan2 = _make_plan("crash2", gpus=["G4"], env_snapshot=None)

    def _inject_ack_and_crash(stage: str) -> None:
        if stage == "HANDOFF_CLAIMED":
            claim = json.loads((tmp_path / "runs" / donor_key / HANDOFF_CLAIM_FILENAME).read_text(encoding="utf-8"))
            st_d = StateStore.load(tmp_path / "runs" / donor_key / "run_state.json")
            st_d.data["handoff"] = {"active": True, "claim_id": claim["claim_id"]}
            st_d.save()
            write_handoff_json(
                tmp_path / "runs" / run2_key / HANDOFF_ACK_FILENAME,
                {
                    "claim_id": claim["claim_id"],
                    "donor_run_key": donor_key,
                    "run2_key": run2_key,
                    "session": "mlr-donor-a1",
                    "gpu": "G4",
                    "vm_born_at": utc_now_iso(),
                    "usage_at_handoff": {"balance": 990.0, "rate_per_hr": 10.0, "active_assignments": 1},
                },
            )
        elif stage == "HANDOFF_ARMED_BEFORE_WRITE":
            raise RuntimeError("simulated crash right after Run 2 armed Layer 1/2 hooks")

    orch2 = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA2, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.01,
        fault_hook=_inject_ack_and_crash,
    )
    with pytest.raises(RuntimeError, match="simulated crash"):
        orch2.run(plan2, reuse_vm_from=donor_key)

    # Layer 1 finally WAS armed -> Run 2 tore down the VM cleanly (zero orphan!)
    assert op.stopped_sessions == ["mlr-donor-a1"]
    st2 = StateStore.load(tmp_path / "runs" / run2_key / "run_state.json")
    assert st2.state == RunState.FAILED


def test_gate6_dirty_gpu_refuses_handoff_and_tears_down(tmp_path: Path) -> None:
    op = HandoffFakeOperator(gpu_sequence=["G4"], gpu_clean_stdout="GPU_CLEAN_CHECK=BUSY:1234,python,8000\n")
    bridge = HandoffFakeBridge()
    plan1 = _make_plan("dirtygpu", gpus=["G4"], on_done="handoff", env_snapshot=None)
    run1_key = f"dirtygpu-{SHA1[:12]}"
    run2_key = f"next-{SHA2[:12]}"
    r2_dir = tmp_path / "runs" / run2_key
    r2_st = StateStore.create_initial(
        state_path=r2_dir / "run_state.json",
        run_key=run2_key,
        task="next",
        commit_sha=SHA2,
        commit_short=SHA2[:12],
        branch="exp/n",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["G4"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    r2_st.data["state"] = RunState.ACQUIRING.value
    r2_st.data["current"] = {"attempt": 1, "session": "mlr-dirtygpu-a1", "gpu": "G4", "run_id": f"{run2_key}-x"}
    r2_st.touch_heartbeat(save=True)

    def _plant(stage: str) -> None:
        if stage == "COLLECTING":
            create_claim_exclusive(
                tmp_path / "runs" / run1_key / HANDOFF_CLAIM_FILENAME,
                {
                    "claim_id": "cid-dirty",
                    "donor_run_key": run1_key,
                    "run2_key": run2_key,
                    "run2_pid": os.getpid(),
                    "run2_host": socket.gethostname(),
                    "session": "mlr-dirtygpu-a1",
                    "gpu": "G4",
                    "colab_config": None,
                },
                state_root=tmp_path,
            )

    orch1 = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.05,
        handoff_listener_check=lambda *_: True,
        fault_hook=_plant,
    )
    res1 = orch1.run(plan1)
    assert res1["state"] == "DONE"
    assert op.stopped_sessions == ["mlr-dirtygpu-a1"]
    assert (r2_dir / HANDOFF_REJECTED_FILENAME).is_file()
    st1 = StateStore.load(tmp_path / "runs" / run1_key / "run_state.json")
    assert st1.data["handoff"]["resolution"] == "clean_failed"


# ================================================================ 7. vm_born_at 23.3h Rotation Clock


def test_inherited_vm_born_at_triggers_23_3h_rotation_while_budget_is_independent(tmp_path: Path) -> None:
    """Run 2 inherits a VM born 20.5h ago; after 3.0h (< max_gpu_hours=6h), vm_age=23.5h triggers session_rotate!"""
    plan = _make_plan("rot2", gpus=["G4"], max_gpu_hours=6.0, session_max_hours=23.3, env_snapshot=None)
    st = StateStore.create_initial(
        state_path=tmp_path / "runs" / "rot2-111" / "run_state.json",
        run_key="rot2-111",
        task="rot2",
        commit_sha=SHA2,
        commit_short=SHA2[:12],
        branch="exp/r2",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["G4"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    lg = CULedger(tmp_path / "runs" / "rot2-111" / "cu_ledger.jsonl", "rot2-111")
    op = HandoffFakeOperator(gpu_sequence=["G4"])
    br = HandoffFakeBridge()

    now_dt = datetime.now(timezone.utc)
    vm_born = (now_dt - timedelta(hours=20.5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    att_start = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    # Fake monotonic clock advances 3.0 hours since Run 2 took over
    t_val = [1000.0]
    ex = StepExecutor(
        plan=plan,
        state=st,
        ledger=lg,
        operator=op,
        bridge=br,
        clock_fn=lambda: t_val[0],
        sleep_fn=lambda _: None,
        state_root=tmp_path,
    )
    # At t=0 (+0h on Run 2, vm_age=20.5h < 23.3h) -> ok!
    act0 = ex._check_budget_and_wall(
        attempt_num=1,
        session="mlr-donor-a1",
        gpu="G4",
        attempt_started_iso=att_start,
        attempt_start_mono=1000.0,
        cu_before=1000.0,
        vm_born_at_iso=vm_born,
    )
    assert act0 == "ok"

    # At t=+3.0h on Run 2 (run_elapsed=3.0h < max_gpu_hours=6.0h, vm_age=23.5h >= 23.3h) -> session_rotate!
    t_val[0] = 1000.0 + 3.0 * 3600.0
    act1 = ex._check_budget_and_wall(
        attempt_num=1,
        session="mlr-donor-a1",
        gpu="G4",
        attempt_started_iso=att_start,
        attempt_start_mono=1000.0,
        cu_before=1000.0,
        vm_born_at_iso=vm_born,
    )
    assert act1 == "session_rotate"
    assert any(ev["event"] == "session_rotate" for ev in lg.read_events())


# ================================================================ 8. HANDOFF_WAIT Guardrails, Timeout, Release, Sweep, Resume & CLI


def test_handoff_wait_timeout_and_release_and_unattended_skip(tmp_path: Path) -> None:
    # A. Unattended (no listener, no pre-queued claim) -> skips HANDOFF_WAIT, immediate teardown
    op_a = HandoffFakeOperator(gpu_sequence=["G4"])
    plan_a = _make_plan("unatt", gpus=["G4"], on_done="handoff", env_snapshot=None)
    orch_a = RunOrchestrator(
        operator=op_a,
        bridge=HandoffFakeBridge(),
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_listener_check=lambda *_: False,
    )
    res_a = orch_a.run(plan_a)
    assert res_a["state"] == "DONE"
    assert op_a.stopped_sessions == ["mlr-unatt-a1"]
    st_a = StateStore.load(tmp_path / "runs" / res_a["run_key"] / "run_state.json")
    assert st_a.data["handoff"]["eligible"] is False

    # B. Interactive timeout -> enters HANDOFF_WAIT, expires, auto-runs 5-layer TEARDOWN -> DONE
    clock, sleep = _make_clock()
    op_b = HandoffFakeOperator(gpu_sequence=["G4"])
    plan_b = _make_plan("hoto", gpus=["G4"], on_done="handoff", handoff_timeout_min=1.0, env_snapshot=None)
    orch_b = RunOrchestrator(
        operator=op_b,
        bridge=HandoffFakeBridge(),
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=30.0,
        clock_fn=clock,
        sleep_fn=sleep,
        handoff_listener_check=lambda *_: True,
    )
    res_b = orch_b.run(plan_b)
    assert res_b["state"] == "DONE"
    assert op_b.stopped_sessions == ["mlr-hoto-a1"]
    st_b = StateStore.load(tmp_path / "runs" / res_b["run_key"] / "run_state.json")
    assert st_b.data["handoff"]["resolution"] == "timeout"

    # C. Explicit `submit_release` during HANDOFF_WAIT -> immediate TEARDOWN -> DONE
    op_c = HandoffFakeOperator(gpu_sequence=["G4"])
    plan_c = _make_plan("horel", gpus=["G4"], on_done="handoff", handoff_timeout_min=10.0, env_snapshot=None)
    run_c_key = f"horel-{SHA1[:12]}"

    def _release_on_wait(stage: str) -> None:
        if stage == "HANDOFF_WAIT":
            submit_release(run_key=run_c_key, state_root=tmp_path, reason="done_for_today")

    orch_c = RunOrchestrator(
        operator=op_c,
        bridge=HandoffFakeBridge(),
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.05,
        handoff_listener_check=lambda *_: True,
        fault_hook=_release_on_wait,
    )
    res_c = orch_c.run(plan_c)
    assert res_c["state"] == "DONE"
    assert op_c.stopped_sessions == ["mlr-horel-a1"]
    st_c = StateStore.load(tmp_path / "runs" / run_c_key / "run_state.json")
    assert st_c.data["handoff"]["resolution"] == "released"
    assert not (tmp_path / "runs" / run_c_key / RELEASE_REQUEST_FILENAME).exists()


def test_wait_event_wakes_on_handoff_wait_and_sweep_respects_handoff_wait(tmp_path: Path) -> None:
    st = _seed_donor_state(tmp_path, run_key="we-111111111111", state_val=RunState.HANDOFF_WAIT, session="mlr-we-a1", gpu="G4")
    st.data["handoff"] = {
        "active": True,
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    st.save()

    ev = wait_for_state(
        st.state_path,
        run_key="we-111111111111",
        state_root=tmp_path,
        poll_s=0.2,
    )
    assert ev["state"] == "HANDOFF_WAIT"
    assert ev["matched"] is True

    # Sweep spares live HANDOFF_WAIT
    op = HandoffFakeOperator(gpu_sequence=["G4"])
    op.live_sessions = [{"name": "mlr-we-a1", "gpu": "G4"}]
    sw1 = sweep_orphans(operator=op, state_root=tmp_path)
    assert "mlr-we-a1" in sw1["excluded_active_sessions"]
    assert sw1["mlr"]["stopped"] == []

    # Expired HANDOFF_WAIT with dead local PID IS reaped by sweep
    st.data["handoff"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st.data["lock"]["pid"] = 99999999
    st.save()
    sw2 = sweep_orphans(operator=op, state_root=tmp_path)
    assert "mlr-we-a1" not in sw2["excluded_active_sessions"]
    assert "mlr-we-a1" in sw2["mlr"]["stopped"]


def test_resume_on_crashed_handoff_wait_spares_live_successor_and_stops_orphan(tmp_path: Path) -> None:
    # Case 1: Live successor owns session -> resume on donor MUST NOT stop VM!
    st1 = _seed_donor_state(tmp_path, run_key="r1-111111111111", state_val=RunState.HANDOFF_WAIT, session="mlr-shared-a1", gpu="G4", pid=99999999)
    st1.data["teardown"]["collected"] = True
    st1.data["handoff"] = {"active": True, "role": "donor"}
    st1.save()
    _seed_donor_state(tmp_path, run_key="r2-222222222222", state_val=RunState.RUNNING, session="mlr-shared-a1", gpu="G4", pid=os.getpid())

    assert is_session_owned_by_other_live_run(tmp_path, session="mlr-shared-a1", exclude_run_key="r1-111111111111") == "r2-222222222222"

    op = HandoffFakeOperator(gpu_sequence=["G4"])
    op.live_sessions = [{"name": "mlr-shared-a1", "gpu": "G4"}]
    orch = RunOrchestrator(
        operator=op,
        bridge=HandoffFakeBridge(),
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
    )
    res = orch.run(_make_plan("r1", gpus=["G4"], env_snapshot=None), resume_state=st1, force_resume=True)
    assert res["state"] == "DONE"
    assert res["handed_off_to"] == "r2-222222222222"
    assert op.stopped_sessions == []  # Never stopped successor's VM!

    # Case 2: No live successor -> resume on crashed HANDOFF_WAIT stops the orphan VM!
    st_orp = _seed_donor_state(tmp_path, run_key="orp-111111111111", state_val=RunState.HANDOFF_WAIT, session="mlr-orp-a1", gpu="G4", pid=99999999)
    st_orp.data["teardown"]["collected"] = True
    st_orp.data["handoff"] = {"active": True, "role": "donor"}
    st_orp.save()
    op2 = HandoffFakeOperator(gpu_sequence=["G4"])
    op2.live_sessions = [{"name": "mlr-orp-a1", "gpu": "G4"}]
    orch2 = RunOrchestrator(
        operator=op2,
        bridge=HandoffFakeBridge(),
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
    )
    res2 = orch2.run(_make_plan("orp", gpus=["G4"], env_snapshot=None), resume_state=st_orp, force_resume=True)
    assert res2["state"] == "DONE"
    assert op2.stopped_sessions == ["mlr-orp-a1"]


def test_cli_flags_status_and_manifest_reused_vm_from(tmp_path: Path) -> None:
    # Manifest with reused_vm_from validates cleanly against manifest.schema.json
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "res.json").write_text('{"ok": true}', encoding="utf-8")
    m = build_manifest(
        output_dir=out_dir,
        run_id="t2-222-20261214",
        run_key="t2-222222222222",
        task="t2",
        status="done",
        created_at=utc_now_iso(),
        finished_at=utc_now_iso(),
        commit={"sha": SHA2, "branch": "exp/t2", "dirty": False, "patch_sha256": None, "code_snapshot_sha256": "a" * 64},
        gpu={"requested_priority": ["G4"], "acquired": "G4", "nvidia_smi_name": "G4", "driver": "550", "cuda": "12.4", "gpu_history": ["G4"]},
        env={"python": "3.12", "torch": None, "transformers": None, "pip_freeze_sha256": None, "snapshot": None},
        inputs=[],
        steps=[],
        cu={"before": 100.0, "after": 95.0, "consumed": 5.0, "wall_hours": 0.5, "official_rate_per_hr": 10.0, "actual_cu_per_hr": 10.0, "delta_pct": 0.0, "contaminated": False},
        reused_vm_from="t1-111111111111",
        validate=True,
    )
    assert m["reused_vm_from"] == "t1-111111111111"

    # CLI validation: conflicting --on-done teardown --handoff-window 5m exits USAGE (2)
    plan_file = tmp_path / "plan.toml"
    plan_file.write_text(
        'task = "cli-ho"\ngpu_priority = ["G4"]\ncu_budget = 20\nmax_gpu_hours = 2\n'
        '[[steps]]\nid = "s1"\nkind = "train"\nio = "overlap"\ncmd = "echo ok"\n',
        encoding="utf-8",
    )
    runner = CliRunner()
    bad = runner.invoke(
        app,
        ["run", str(plan_file), "--on-done", "teardown", "--handoff-window", "5m", "--state-dir", str(tmp_path), "--json"],
    )
    assert bad.exit_code == int(ExitCode.USAGE)

    # CLI status & release on HANDOFF_WAIT
    st = _seed_donor_state(tmp_path, run_key="cliho-111111111111", state_val=RunState.HANDOFF_WAIT, session="mlr-cliho-a1", gpu="G4")
    st.data["handoff"] = {"active": True, "role": "donor"}
    st.data["reused_vm_from"] = "prev-000000000000"
    st.save()

    st_res = runner.invoke(app, ["status", "cliho-111111111111", "--state-dir", str(tmp_path), "--json"])
    assert st_res.exit_code == 0
    st_json = json.loads(st_res.stdout)
    assert st_json["data"]["state"] == "HANDOFF_WAIT"
    assert st_json["data"]["reused_vm_from"] == "prev-000000000000"

    rel_res = runner.invoke(app, ["release", "cliho-111111111111", "--reason", "stop_wait", "--state-dir", str(tmp_path), "--json"])
    assert rel_res.exit_code == 0
    assert json.loads(rel_res.stdout)["data"]["submitted"] is True


def test_e2e_three_hop_chain_preserves_original_vm_born_at(tmp_path: Path) -> None:
    """Run 1 -> Run 2 -> Run 3 chain preserves Run 1's original vm_born_at across all 3 runs."""
    op = HandoffFakeOperator(gpu_sequence=["G4"])
    bridge = HandoffFakeBridge(existing_files={"cache/datasets/core": 5000})
    inputs = [{"alias": "core", "kind": "dataset", "id": "core", "revision": "v1", "drive_path": "cache/datasets/core"}]

    plan1 = _make_plan("hop1", gpus=["G4"], on_done="handoff", env_snapshot=None, inputs=inputs)
    plan2 = _make_plan("hop2", gpus=["G4"], on_done="handoff", env_snapshot=None, inputs=inputs)
    plan3 = _make_plan("hop3", gpus=["G4"], on_done="teardown", env_snapshot=None, inputs=inputs)

    rk1, rk2, rk3 = f"hop1-{SHA1[:12]}", f"hop2-{SHA2[:12]}", f"hop3-{SHA3[:12]}"
    ev1, ev2 = threading.Event(), threading.Event()
    res: dict[str, Any] = {}
    errs: list[BaseException] = []

    def _mk_orch(sha: str, wait_ev: threading.Event | None = None) -> RunOrchestrator:
        return RunOrchestrator(
            operator=op,
            bridge=bridge,
            git=FakeGitForHandoff(sha=sha, repo_dir=tmp_path),
            state_root=tmp_path,
            poll_interval_s=0.0,
            settle_poll_s=0.0,
            settle_min_stable_s=0.0,
            handoff_poll_interval_s=0.05,
            handoff_armed_timeout_s=5.0,
            handoff_wait_timeout_s=10.0,
            handoff_listener_check=lambda *_: True,
            fault_hook=(lambda st: wait_ev.set() if st == "HANDOFF_WAIT" else None) if wait_ev else None,
        )

    def _run_t(name: str, fn: Any) -> None:
        try:
            res[name] = fn()
        except BaseException as exc:
            errs.append(exc)

    t1 = threading.Thread(target=_run_t, args=("r1", lambda: _mk_orch(SHA1, ev1).run(plan1)))
    t1.start()
    assert ev1.wait(timeout=5.0)

    t2 = threading.Thread(target=_run_t, args=("r2", lambda: _mk_orch(SHA2, ev2).run(plan2, reuse_vm_from=rk1)))
    t2.start()
    assert ev2.wait(timeout=5.0)

    res["r3"] = _mk_orch(SHA3).run(plan3, reuse_vm_from=rk2)
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not errs, f"Chain error: {errs}"

    assert res["r1"]["state"] == "DONE"
    assert res["r2"]["state"] == "DONE"
    assert res["r3"]["state"] == "DONE"
    assert len(op.acquire_calls) == 1
    assert op.stopped_sessions == ["mlr-hop1-a1"]

    st1 = StateStore.load(tmp_path / "runs" / rk1 / "run_state.json")
    st2 = StateStore.load(tmp_path / "runs" / rk2 / "run_state.json")
    st3 = StateStore.load(tmp_path / "runs" / rk3 / "run_state.json")
    born1 = st1.data["attempts"][0]["vm_born_at"]
    assert st2.data["attempts"][0]["vm_born_at"] == born1
    assert st3.data["attempts"][0]["vm_born_at"] == born1
    assert st3.data["reused_vm_from"] == rk2


def test_prequeued_claimant_fails_fast_when_donor_fails_and_tears_down(tmp_path: Path) -> None:
    """If donor enters TEARDOWN/FAILED while Run 2 is pre-queued, Run 2 gets rejected fast without hanging."""
    step_started = threading.Event()
    step_gate = threading.Event()

    class FailingDonorOp(HandoffFakeOperator):
        def job_progress(self, **kwargs: Any) -> dict[str, Any]:
            step_started.set()
            step_gate.wait(timeout=10.0)
            return {"state": "exited", "exit_code": 1, "log_tail": "RuntimeError: boom\n"}

    op = FailingDonorOp(gpu_sequence=["G4"])
    bridge = HandoffFakeBridge()
    plan1 = _make_plan("fail1", gpus=["G4"], on_done="handoff", env_snapshot=None)
    plan2 = _make_plan("wait2", gpus=["G4"], env_snapshot=None)
    rk1 = f"fail1-{SHA1[:12]}"

    claimed_ev = threading.Event()
    r2_exc: list[BaseException] = []

    orch1 = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.05,
        handoff_listener_check=lambda *_: True,
    )
    orch2 = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA2, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        handoff_poll_interval_s=0.05,
        handoff_wait_timeout_s=5.0,
        fault_hook=lambda st: claimed_ev.set() if st == "HANDOFF_CLAIMED" else None,
    )

    r1_res: dict[str, Any] = {}
    t1 = threading.Thread(target=lambda: r1_res.__setitem__("res", orch1.run(plan1)))
    t1.start()
    assert step_started.wait(timeout=5.0)

    def _run2() -> None:
        try:
            orch2.run(plan2, reuse_vm_from=rk1)
        except BaseException as exc:
            r2_exc.append(exc)

    t2 = threading.Thread(target=_run2)
    t2.start()
    assert claimed_ev.wait(timeout=5.0)

    step_gate.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert r1_res["res"]["state"] == "FAILED"
    assert op.stopped_sessions == ["mlr-fail1-a1"]
    assert len(r2_exc) == 1
    assert isinstance(r2_exc[0], RunnerError)
    assert r2_exc[0].error_class == ErrorClass.GUARDRAIL
    assert not (tmp_path / "runs" / rk1 / HANDOFF_CLAIM_FILENAME).exists()


def test_cli_teardown_on_handed_off_donor_never_stops_successor_vm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Running `colab-ml-runner teardown <run1_key>` after handoff must NEVER stop Run 2's live VM."""
    st1 = _seed_donor_state(tmp_path, run_key="d1-111111111111", state_val=RunState.HANDOFF_WAIT, session="mlr-d1-a1", gpu="G4")
    st1.data["handed_off_to"] = "d2-222222222222"
    st1.data["teardown"]["handed_off_to"] = "d2-222222222222"
    st1.save()
    _seed_donor_state(tmp_path, run_key="d2-222222222222", state_val=RunState.RUNNING, session="mlr-d1-a1", gpu="G4")

    stop_called: list[str] = []

    class DummyOp:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def stop(self, sess: str, **kwargs: Any) -> dict[str, Any]:
            stop_called.append(sess)
            return {"stopped": True, "verified": True}

    import colab_ml_runner.cli as cli_mod

    monkeypatch.setattr(cli_mod, "OperatorAdapter", DummyOp)
    runner = CliRunner()
    res = runner.invoke(app, ["teardown", "d1-111111111111", "--state-dir", str(tmp_path), "--json"])
    assert res.exit_code == 0
    payload = json.loads(res.stdout)
    assert payload["data"]["stop"]["skipped_handed_off_to"] == "d2-222222222222"
    assert stop_called == []


# ================================================================ 9. Critic P1/P2 Audit Regression Tests


def test_o_excl_concurrent_reap_of_dead_pid_stale_claim_single_winner(tmp_path: Path) -> None:
    """P1-2: 8 concurrent live claimants racing against a pre-planted dead-PID stale claim -> strictly 1 winner."""
    claim_path = tmp_path / "runs" / "donor-stale" / HANDOFF_CLAIM_FILENAME
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    claim_path.write_text(
        json.dumps(
            {
                "claim_id": "dead-seed",
                "run2_key": "dead-r2",
                "run2_pid": 99999999,
                "run2_host": socket.gethostname(),
            }
        ),
        encoding="utf-8",
    )

    n_threads = 8
    barrier = threading.Barrier(n_threads)
    winners: list[int] = []
    losers: list[int] = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        barrier.wait()
        try:
            create_claim_exclusive(
                claim_path,
                {
                    "claim_id": f"win-{idx}",
                    "run2_key": f"r2-{idx}",
                    "run2_pid": os.getpid(),
                    "run2_host": socket.gethostname(),
                },
                state_root=tmp_path,
                pid_alive=lambda pid: pid == os.getpid(),
            )
            with lock:
                winners.append(idx)
        except RunnerError as exc:
            assert exc.error_class == ErrorClass.GUARDRAIL
            with lock:
                losers.append(idx)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(winners) == 1
    assert len(losers) == n_threads - 1
    assert claim_path.is_file()
    stored = json.loads(claim_path.read_text(encoding="utf-8"))
    assert stored["claim_id"] == f"win-{winners[0]}"
    assert not claim_path.with_name(f".{claim_path.stem}.reap.lock").exists()


def test_attempt2_fresh_vm_clears_stale_reused_input_hits_and_runs_prefetches(tmp_path: Path) -> None:
    """P1-1 + P2-2: Attempt 2 fresh VM clears stale reused_input_hits so prefetches run, and wait_for_prefetches records meta."""
    op = HandoffFakeOperator(gpu_sequence=["G4"])
    # Pre-seed VM input meta on Attempt 1 reused VM so 'big' hits
    op.vm_input_meta["big"] = {
        "id": "big",
        "drive_path": "cache/datasets/big",
        "revision_sha": "v1",
        "bytes": 1000,
    }
    bridge = HandoffFakeBridge(existing_files={"cache/datasets/big": 1000})
    plan = parse_plan_dict(
        {
            "task": "att2pf",
            "gpu_priority": ["G4"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "inputs": [{"alias": "big", "kind": "dataset", "id": "big", "revision": "v1", "drive_path": "cache/datasets/big"}],
            "steps": [
                {"id": "s1", "kind": "preprocess", "io": "overlap", "cmd": "echo 1", "prefetch": ["big"]},
                {"id": "s2", "kind": "train", "io": "overlap", "cmd": "echo 2", "inputs": ["big"]},
            ],
        }
    )
    rk = f"att2pf-{SHA2[:12]}"
    st = StateStore.create_initial(
        state_path=tmp_path / "runs" / rk / "run_state.json",
        run_key=rk,
        task="att2pf",
        commit_sha=SHA2,
        commit_short=SHA2[:12],
        branch="exp/a2",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["G4"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["s1", "s2"],
    )
    st.data["stage0"]["inputs"] = {
        "big": {"id": "big", "revision_sha": "v1", "drive_path": "cache/datasets/big", "bytes": 1000}
    }
    st.data["stage0"]["status"] = "done"
    st.save()

    orch = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA2, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
    )
    lg = CULedger(tmp_path / "runs" / rk / "cu_ledger.jsonl", rk)
    ex = StepExecutor(plan=plan, state=st, ledger=lg, operator=op, bridge=bridge, poll_interval_s=0.0, state_root=tmp_path)

    # Attempt 1: reused VM -> 'big' hits in 0s and start_prefetches skips it
    orch._provision_vm(plan, st, "mlr-donor-a1", "G4", f"{rk}-r1", active_attempt=1, reused_vm=True)
    assert st.data["handoff"]["reused_input_hits"] == ["big"]
    ex.start_prefetches("mlr-donor-a1", ("big",))
    assert len(bridge.pull_calls) == 0

    # Attempt 2: fresh empty VM (e.g. after preemption/23.3h rotation) -> clears stale reused_input_hits!
    op.vm_input_meta.clear()
    orch._provision_vm(plan, st, "mlr-att2pf-a2", "G4", f"{rk}-r1", active_attempt=2, reused_vm=False)
    assert st.data["handoff"]["reused_input_hits"] == []

    # start_prefetches MUST now pull 'big' onto the empty Attempt 2 VM, and wait_for_prefetches records meta (P2-2)!
    ex.start_prefetches("mlr-att2pf-a2", ("big",))
    assert len(bridge.pull_calls) == 1
    assert bridge.pull_calls[0]["src_drive_rel"] == "cache/datasets/big"
    ex.wait_for_prefetches("mlr-att2pf-a2", ("big",))
    assert op.vm_input_meta.get("big", {}).get("drive_path") == "cache/datasets/big"


def test_provisioning_resume_preserves_reused_vm_flag_and_prune_syncs_state(tmp_path: Path) -> None:
    """P1-1(a)/(b): prune_unused=True syncs handoff.reused_input_hits and PROVISIONING resume passes reused_vm=True."""
    op = HandoffFakeOperator(gpu_sequence=["G4"])
    op.live_sessions = [{"name": "mlr-donor-a1", "gpu": "G4"}]
    op.vm_input_meta["big"] = {
        "id": "big",
        "drive_path": "cache/datasets/big",
        "revision_sha": "v1",
        "bytes": 1000,
    }
    # Disk free starts tight on first vm_info (500 bytes < 1.15 * 2000), then frees up after prune_unused=True!
    class PruneBridge(HandoffFakeBridge):
        def __init__(self) -> None:
            super().__init__(existing_files={"cache/datasets/big": 1000, "cache/datasets/new": 2000})
            self.vm_info_calls = 0

        def vm_info(self, session: str) -> dict[str, Any]:
            self.vm_info_calls += 1
            free = 500 if self.vm_info_calls == 1 else 10**9
            return {"python": "3.12.3", "gpu": "G4", "driver": "550", "cuda": "12.4", "disk_free": free}

    bridge = PruneBridge()
    plan = _make_plan(
        "resprov",
        gpus=["G4"],
        env_snapshot="py312-torch",
        inputs=[
            {"alias": "big", "kind": "dataset", "id": "big", "revision": "v1", "drive_path": "cache/datasets/big"},
            {"alias": "new", "kind": "dataset", "id": "new", "revision": "v1", "drive_path": "cache/datasets/new"},
        ],
    )
    rk = f"resprov-{SHA2[:12]}"
    st = StateStore.create_initial(
        state_path=tmp_path / "runs" / rk / "run_state.json",
        run_key=rk,
        task="resprov",
        commit_sha=SHA2,
        commit_short=SHA2[:12],
        branch="exp/rp",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["G4"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    st.data["stage0"] = {
        "status": "done",
        "session": None,
        "code_snapshot": None,
        "inputs": {
            "big": {"id": "big", "revision_sha": "v1", "drive_path": "cache/datasets/big", "bytes": 1000},
            "new": {"id": "new", "revision_sha": "v1", "drive_path": "cache/datasets/new", "bytes": 2000},
        },
    }
    st.data["state"] = RunState.PROVISIONING.value
    st.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-donor-a1",
            "gpu": "G4",
            "acquired_at": utc_now_iso(),
            "vm_born_at": utc_now_iso(),
            "reused_vm_from": "donor-111111111111",
            "released_at": None,
            "end_reason": None,
            "cu_before": 1000.0,
            "cu_after": None,
            "official_rate_per_hr": 10.0,
        }
    ]
    st.data["current"] = {"attempt": 1, "session": "mlr-donor-a1", "gpu": "G4", "run_id": f"{rk}-r1"}
    st.save()

    orch = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA2, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
    )
    res = orch.run(plan, resume_state=st, force_resume=True)
    assert res["state"] == "DONE"
    # Resumed PROVISIONING preserved reused_vm=True: skipped bridge.unpack, hit 'big' (0s), pulled only 'new', pruned!
    assert len(bridge.unpack_calls) == 0
    assert bridge.vm_info_calls == 2
    pulled_srcs = [c["src_drive_rel"] for c in bridge.pull_calls]
    assert "cache/datasets/big" not in pulled_srcs
    assert "cache/datasets/new" in pulled_srcs
    st_after = StateStore.load(tmp_path / "runs" / rk / "run_state.json")
    assert st_after.data["handoff"]["reused_input_hits"] == ["big"]


def test_ack_timeout_boundary_race_claimant_consumes_ack_donor_completes_in_grace(tmp_path: Path) -> None:
    """P1-3: Claimant atomically consumes HANDOFF_ACK right as Donor's armed_timeout elapses -> Donor waits grace & completes handoff without killing VM!"""
    op = HandoffFakeOperator(gpu_sequence=["G4"])
    bridge = HandoffFakeBridge()
    plan1 = _make_plan("race1", gpus=["G4"], on_done="handoff", env_snapshot=None)
    rk1 = f"race1-{SHA1[:12]}"
    rk2 = f"race2-{SHA2[:12]}"

    r2_dir = tmp_path / "runs" / rk2
    r2_st = StateStore.create_initial(
        state_path=r2_dir / "run_state.json",
        run_key=rk2,
        task="race2",
        commit_sha=SHA2,
        commit_short=SHA2[:12],
        branch="exp/r2",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["G4"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    r2_st.data["state"] = RunState.ACQUIRING.value
    r2_st.data["current"] = {"attempt": 1, "session": "mlr-race1-a1", "gpu": "G4", "run_id": f"{rk2}-r1"}
    r2_st.touch_heartbeat(save=True)

    t_clock = [0.0]
    ack_consumed = [False]
    armed_written = [False]
    r2_ack_path = r2_dir / HANDOFF_ACK_FILENAME
    r1_armed_path = tmp_path / "runs" / rk1 / HANDOFF_ARMED_FILENAME

    def _clock() -> float:
        return t_clock[0]

    def _sleep(dt: float) -> None:
        t_clock[0] += max(0.05, dt)
        # On first sleep after ACK is sent: Claimant atomically consumes ACK (simulating consumption at t=timeout)
        if r2_ack_path.exists() and not ack_consumed[0]:
            from colab_ml_runner.hot_patch import claim_request_file

            ok, _ = claim_request_file(r2_ack_path)
            assert ok is True
            ack_consumed[0] = True
            # Jump clock past armed_timeout_s (2.0s) so main loop exits with armed_ok=False!
            t_clock[0] += 3.0
        elif ack_consumed[0] and not armed_written[0]:
            # Now Donor is inside the grace window because claim_request_file(r2_ack_path) returned False!
            write_handoff_json(
                r1_armed_path,
                {
                    "schema_version": 1,
                    "claim_id": "cid-boundary",
                    "donor_run_key": rk1,
                    "run2_key": rk2,
                    "run2_pid": os.getpid(),
                    "session": "mlr-race1-a1",
                    "gpu": "G4",
                    "armed_at": utc_now_iso(),
                },
            )
            armed_written[0] = True

    def _plant(stage: str) -> None:
        if stage == "COLLECTING":
            create_claim_exclusive(
                tmp_path / "runs" / rk1 / HANDOFF_CLAIM_FILENAME,
                {
                    "claim_id": "cid-boundary",
                    "donor_run_key": rk1,
                    "run2_key": rk2,
                    "run2_pid": os.getpid(),
                    "run2_host": socket.gethostname(),
                    "session": "mlr-race1-a1",
                    "gpu": "G4",
                    "colab_config": None,
                },
                state_root=tmp_path,
            )

    orch1 = RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.1,
        handoff_armed_timeout_s=2.0,
        clock_fn=_clock,
        sleep_fn=_sleep,
        handoff_listener_check=lambda *_: True,
        fault_hook=_plant,
    )
    res1 = orch1.run(plan1)
    assert ack_consumed[0] is True
    assert armed_written[0] is True
    assert res1["state"] == "DONE"
    assert res1["handed_off_to"] == rk2
    # CRITICAL: Donor did NOT stop the VM Claimant just armed!
    assert op.stopped_sessions == []
    assert not (r2_dir / HANDOFF_REJECTED_FILENAME).exists()


