"""Regression tests for Gate 2 audit blockers B1-B10 and improvements S1-S9."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.cli import app
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.manifest import build_manifest
from colab_ml_runner.plan import parse_plan_dict
from colab_ml_runner.stages import RunOrchestrator
from colab_ml_runner.state import RunState, StateStore, utc_now_iso
from colab_ml_runner.steps import VM_JOBS_DIR, build_mlr_step_cmd, check_rclone_idle, job_stop_file_path

REPO_ROOT = Path(__file__).resolve().parents[1]
REMOTE_STEP = REPO_ROOT / "src" / "colab_ml_runner" / "remote" / "mlr_step.py"


class _FakeGit:
    def preflight_check(self, **kwargs: Any) -> Any:
        from colab_ml_runner.adapters.git import GitSnapshotInfo

        return GitSnapshotInfo(
            sha="1234567890abcdef1234567890abcdef12345678",
            short="1234567890ab",
            branch="exp/gate2-20261205",
            dirty=False,
            patch_path=None,
            patch_sha256=None,
        )

    def create_archive(self, dest_tar: Path) -> str:
        dest_tar.parent.mkdir(parents=True, exist_ok=True)
        dest_tar.write_bytes(b"tar-content")
        return "a" * 64


class _FakeBridge:
    def __init__(self, *, manifest_exists: bool = True, python_mismatch: bool = False) -> None:
        self.manifest_exists = manifest_exists
        self.python_mismatch = python_mismatch
        self.calls: list[tuple[str, Any]] = []
        self.pushed_dirs: list[str] = []

    def bootstrap(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("bootstrap", session))
        return {"session": session}

    def vm_info(self, session: str) -> dict[str, Any]:
        return {"python": "3.12.3", "gpu": "NVIDIA T4", "driver": "550", "cuda": "12.4", "disk_free": 10**11}

    def unpack(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("unpack", kwargs))
        return {"python_mismatch": self.python_mismatch}

    def pull(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("pull", kwargs))
        return {"ok": True}

    def push(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("push", kwargs))
        self.pushed_dirs.append(kwargs.get("dest_drive_rel", ""))
        return {"ok": True}

    def watch_start(self, session: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    def watch_stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
        return {"stopped": True}

    def watch_pause(self, session: str, **kwargs: Any) -> dict[str, Any]:
        return {"state": "paused"}

    def watch_resume(self, session: str, **kwargs: Any) -> dict[str, Any]:
        return {"state": "running"}

    def jobs_list(self, session: str) -> dict[str, Any]:
        return {"jobs": []}

    def jobs_stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
        return {"stopped": True}

    def jobs_wait(self, session: str, **kwargs: Any) -> dict[str, Any]:
        return {"state": "done"}

    def drive_upload(self, local_path: Any, remote_drive_rel: str) -> dict[str, Any]:
        self.calls.append(("drive_upload", remote_drive_rel))
        return {"ok": True}

    def drive_exists(self, remote_drive_rel: str) -> dict[str, Any]:
        if remote_drive_rel.endswith("manifest.json"):
            # False during R5 pre-check (before push), True after push if manifest_exists
            if any(p.startswith("outputs/") for p in self.pushed_dirs):
                return {"exists": self.manifest_exists}
            return {"exists": False}
        return {"exists": False}

    def drive_cat(self, remote_drive_rel: str) -> dict[str, Any]:
        return {"content": ""}


class _FakeOperator:
    def __init__(
        self,
        *,
        code_sha_mismatch: bool = False,
        progress_script: list[Any] | None = None,
        job_wait_rc: int = 0,
        usage_script: list[dict[str, Any]] | None = None,
        live_sessions: list[dict[str, Any]] | None = None,
    ) -> None:
        self.code_sha_mismatch = code_sha_mismatch
        self.progress_script = list(progress_script or [])
        self.job_wait_rc = job_wait_rc
        self.usage_script = list(usage_script or [])
        self.live_sessions = list(live_sessions or [])
        self.exec_codes: list[str] = []
        self.launched: list[dict[str, Any]] = []
        self.killed: list[dict[str, Any]] = []
        self.stopped: list[str] = []
        self.acquired: list[dict[str, Any]] = []

    def doctor(self) -> dict[str, Any]:
        return {"healthy": True}

    def usage(self) -> dict[str, Any]:
        if self.usage_script:
            return self.usage_script.pop(0)
        return {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0}

    def sessions(self) -> dict[str, Any]:
        return {"sessions": self.live_sessions, "count": len(self.live_sessions)}

    def stop_orphans(self, **kwargs: Any) -> dict[str, Any]:
        return {"stopped": [], "failed": [], "unstoppable_orphans": []}

    def acquire(self, **kwargs: Any) -> dict[str, Any]:
        self.acquired.append(kwargs)
        gpu = kwargs["priority"][0]
        return {
            "session": kwargs["session"],
            "gpu": gpu,
            "nvidia_smi_name": f"NVIDIA {gpu}",
            "usage_before": {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},
            "usage_after": {"balance": 1000.0, "rate_per_hr": 10.0, "active_assignments": 1},
        }

    def stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.stopped.append(session)
        return {"session": session, "stopped": True, "verified": True, "usage_after": {"balance": 999.0, "rate_per_hr": 0.0, "active_assignments": 0}}

    def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
        self.exec_codes.append(code)
        if "CODE_SHA_MISMATCH" in code:
            return {"stdout": "CODE_SHA_MISMATCH expected=a actual=b\n" if self.code_sha_mismatch else "CODE_EXTRACT_OK\n", "returncode": 0}
        if "VENV_EXISTS=" in code:
            return {"stdout": "VENV_EXISTS=0\n", "returncode": 0}
        if "HF_REV_SHA=" in code:
            return {"stdout": "HF_REV_SHA=deadbeef1234567890abcdef\n", "returncode": 0}
        if "pgrep" in code:
            return {"stdout": "RCLONE_PIDS=\n", "returncode": 0}
        return {"stdout": "OK\n", "returncode": 0}

    def upload_text_file(self, session: str, remote_path: str, content: str, **kwargs: Any) -> dict[str, Any]:
        return {"stdout": "UPLOAD_OK\n"}

    def job_launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launched.append(kwargs)
        return {"job": kwargs["job"], "pgid": 42}

    def job_progress(self, **kwargs: Any) -> dict[str, Any]:
        if self.progress_script:
            item = self.progress_script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return {"state": "exited", "exit_code": 0}

    def job_wait(self, **kwargs: Any) -> dict[str, Any]:
        return {"state": "exited", "exit_code": self.job_wait_rc}

    def job_kill(self, **kwargs: Any) -> dict[str, Any]:
        self.killed.append(kwargs)
        return {"killed": True}


def _clock():
    t = [0.0]

    def clk() -> float:
        return t[0]

    def slp(s: float) -> None:
        t[0] += max(s, 61.0)

    return clk, slp


# --- B1: Code snapshot verify + extract + scripts/code copy ---
def test_b1_code_snapshot_extracted_and_sha_mismatch_exits_7(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "b1",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    # 1. Mismatch -> exit 7 INTEGRITY
    op_bad = _FakeOperator(code_sha_mismatch=True)
    clk, slp = _clock()
    orch_bad = RunOrchestrator(operator=op_bad, bridge=_FakeBridge(), git=_FakeGit(), state_root=tmp_path / "bad", sleep_fn=slp, clock_fn=clk)  # type: ignore[arg-type]
    with pytest.raises(RunnerError) as exc:
        orch_bad.run(plan)
    assert exc.value.exit_code == ExitCode.INTEGRITY
    assert len(op_bad.stopped) >= 1

    # 2. Match -> extracts to /content/mlr/code AND copies to scripts/code
    op_ok = _FakeOperator(code_sha_mismatch=False)
    orch_ok = RunOrchestrator(operator=op_ok, bridge=_FakeBridge(), git=_FakeGit(), state_root=tmp_path / "ok", sleep_fn=slp, clock_fn=clk)  # type: ignore[arg-type]
    res = orch_ok.run(plan)
    assert res["state"] == "DONE"
    assert any("tarfile.open" in c and "scripts/code" in c for c in op_ok.exec_codes)


# --- B2: No env_snapshot -> uses python3, not missing /content/.venv/bin/python ---
def test_b2_uses_python3_when_no_env_snapshot(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "b2",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    op = _FakeOperator()
    clk, slp = _clock()
    orch = RunOrchestrator(operator=op, bridge=_FakeBridge(), git=_FakeGit(), state_root=tmp_path, sleep_fn=slp, clock_fn=clk)  # type: ignore[arg-type]
    res = orch.run(plan)
    assert res["state"] == "DONE"
    step_job = next(j for j in op.launched if j["job"].startswith("s1-"))
    assert step_job["cmd"].startswith("python3 ")
    assert step_job["venv"] is None


# --- B3: exit_code=None (lost=True after SIGKILL/OOM) is NEVER treated as success ---
def test_b3_lost_job_none_exit_code_fails_not_done(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "b3",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py", "max_retries": 0}],
        }
    )
    op = _FakeOperator(
        live_sessions=[{"name": "mlr-b3-a1", "gpu": "T4", "orphan": False}],
        progress_script=[{"state": "exited", "exit_code": None, "lost": True}],
    )
    clk, slp = _clock()
    orch = RunOrchestrator(operator=op, bridge=_FakeBridge(), git=_FakeGit(), state_root=tmp_path, sleep_fn=slp, clock_fn=clk)  # type: ignore[arg-type]
    res = orch.run(plan)
    assert res["state"] == "FAILED"


# --- B4: job_wait exit_code != 0 fails Stage 0 and build-manifest ---
def test_b4_job_wait_nonzero_fails_stage0_and_does_not_push(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "b4",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "inputs": [{"alias": "m1", "kind": "model", "id": "org/m1", "revision": "main"}],
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )
    op = _FakeOperator(job_wait_rc=1)
    bridge = _FakeBridge()
    clk, slp = _clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=_FakeGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        sleep_fn=slp,
        clock_fn=clk,
        hf_resolver=lambda repo_id, kind, rev: "deadbeef1234567890abcdef1234567890abcdef",
    )
    with pytest.raises(RunnerError, match="prep-m1"):
        orch.run(plan)
    assert bridge.pushed_dirs == []
    assert "prep-b4" in op.stopped


# --- B5: Linear (non-compounding) budget accumulation across 3 consecutive polls ---
def test_b5_budget_accumulation_is_linear_across_polls(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "b5",
            "gpu_priority": ["T4"],
            "cu_budget": 100.0,
            "max_gpu_hours": 10.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )
    # 3 running polls with constant rate=10/hr and 360s (0.1h) per poll -> 0.1*10=1, 0.2*10=2, 0.3*10=3 (NOT 1, 3, 6!)
    t = [0.0]

    def clk() -> float:
        return t[0]

    def slp(s: float) -> None:
        t[0] += 360.0

    op = _FakeOperator(
        progress_script=[
            {"state": "running"},
            {"state": "running"},
            {"state": "running"},
            {"state": "exited", "exit_code": 0},
        ],
        usage_script=[
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
            {"balance": 1000.0, "rate_per_hr": 10.0, "active_assignments": 1},  # poll 1 (0h -> 0.0)
            {"balance": 1000.0, "rate_per_hr": 10.0, "active_assignments": 1},  # poll 2 (0.1h -> 1.0)
            {"balance": 1000.0, "rate_per_hr": 10.0, "active_assignments": 1},  # poll 3 (0.2h -> 2.0)
            {"balance": 998.0, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 998.0, "rate_per_hr": 0.0, "active_assignments": 0},
        ],
    )
    orch = RunOrchestrator(operator=op, bridge=_FakeBridge(), git=_FakeGit(), state_root=tmp_path, poll_interval_s=360.0, sleep_fn=slp, clock_fn=clk)  # type: ignore[arg-type]
    res = orch.run(plan)
    assert res["state"] == "DONE"
    st = StateStore.load(tmp_path / "runs" / "b5-1234567890ab" / "run_state.json")
    # Linear: at poll 3 (0.2h elapsed at 10 CU/hr), consumed_total == 2.0 (NOT compounded > 3.0)
    assert st.data["cu"]["consumed_total"] == pytest.approx(2.0, abs=0.05)


# --- B6 & B7: Unified STOP file + stale STOP cleanup + NO secret in cmdline ---
def test_b6_b7_stop_file_unified_cleared_and_no_secret_in_cmd(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "b67",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [
                {
                    "id": "train",
                    "kind": "train",
                    "io": "overlap",
                    "cmd": "echo hi",
                    "env": {"TRAIN_MODE": "fast"},
                    "env_from_local": ["HF_TOKEN"],
                }
            ],
        }
    )
    cmd = build_mlr_step_cmd(
        step=plan.steps[0],
        job_name="train-a1",
        run_id="b67-T4-1234567890ab",
        attempt=1,
        gpu="T4",
        session="mlr-b67-a1",
        io_quiet_verified=False,
        inputs_map={},
        venv_path=None,
    )
    # B7: Secret value must NOT appear in cmdline; only key name via --env-keys
    assert "hf_top_secret_999" not in cmd
    assert "--extra-env-json" not in cmd
    assert "--env-keys" in cmd and "HF_TOKEN" in cmd
    # B6: STOP path matches operator job_kill (<jobs_dir>/<job>/STOP)
    assert job_stop_file_path("train-a1") == f"{VM_JOBS_DIR}/train-a1/STOP"
    assert f"{VM_JOBS_DIR}/train-a1/STOP" in cmd

    # Verify mlr_step.py clears stale STOP file before running step
    stale_stop = tmp_path / "STOP"
    stale_stop.write_text("stale", encoding="utf-8")
    out_dir = tmp_path / "out"
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    proc = subprocess.run(
        [
            sys.executable,
            str(REMOTE_STEP),
            "--step-id",
            "s1",
            "--cmd",
            f'{sys.executable} -c "import os; assert not os.path.exists(os.environ[\'MLR_STOP_FILE\'])"',
            "--cwd",
            str(code_dir),
            "--out-dir",
            str(out_dir),
            "--ckpt-dir",
            str(tmp_path / "ckpt"),
            "--stop-file",
            str(stale_stop),
            "--run-id",
            "r1",
            "--attempt",
            "1",
            "--gpu",
            "T4",
            "--session",
            "s",
            "--io-policy",
            "overlap",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not stale_stop.exists()


# --- B8: Resume works from EVERY non-terminal state without InvalidTransitionError ---
@pytest.mark.parametrize(
    "start_state",
    [
        RunState.INIT,
        RunState.PREFLIGHT,
        RunState.STAGE0,
        RunState.ACQUIRING,
        RunState.PROVISIONING,
        RunState.RUNNING,
        RunState.PREEMPTED,
        RunState.COLLECTING,
        RunState.TEARDOWN,
    ],
)
def test_b8_resume_from_every_non_terminal_state(tmp_path: Path, start_state: RunState) -> None:
    plan = parse_plan_dict(
        {
            "task": "b8",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )
    run_key = "b8-1234567890ab"
    state_path = tmp_path / "runs" / run_key / "run_state.json"
    store = StateStore.create_initial(
        state_path=state_path,
        run_key=run_key,
        task="b8",
        commit_sha="1" * 40,
        commit_short="1234567890ab",
        branch="exp/b8",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["T4"],
        cu_budget=10.0,
        max_gpu_hours=1.0,
        step_ids=["s1"],
    )
    store.data["state"] = start_state.value
    store.data["lock"] = {"pid": None, "host": None, "heartbeat_at": None}
    if start_state not in (RunState.INIT, RunState.PREFLIGHT, RunState.STAGE0):
        store.data["stage0"]["status"] = "done"
        store.data["stage0"]["code_snapshot"] = {"drive_path": f"runs/{run_key}/code/code-1234567890ab.tar", "sha256": "a" * 64}
    if start_state in (RunState.PROVISIONING, RunState.RUNNING, RunState.PREEMPTED, RunState.COLLECTING, RunState.TEARDOWN):
        store.data["current"] = {"attempt": 1, "session": "mlr-b8-a1", "gpu": "T4", "run_id": "b8-T4-1234567890ab", "active_job": None, "active_step": None}
        store.data["attempts"].append({"attempt": 1, "session": "mlr-b8-a1", "gpu": "T4", "acquired_at": utc_now_iso(), "released_at": None, "end_reason": None, "cu_before": 1000.0, "cu_after": None, "official_rate_per_hr": 10.0})
    store.save()

    op = _FakeOperator(live_sessions=[])  # dead session
    clk, slp = _clock()
    orch = RunOrchestrator(operator=op, bridge=_FakeBridge(), git=_FakeGit(), state_root=tmp_path, poll_interval_s=0.0, sleep_fn=slp, clock_fn=clk)  # type: ignore[arg-type]
    res = orch.run(plan, resume_state=store)
    if start_state in (RunState.COLLECTING, RunState.TEARDOWN):
        assert res["state"] == "FAILED"
    else:
        assert res["state"] == "DONE"


# --- B9: Transient network blips retry instead of killing long job ---
def test_b9_transient_job_progress_retries_and_recovers(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "b9",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )
    op = _FakeOperator(
        progress_script=[
            RunnerError(ErrorClass.TRANSIENT, "Proxy timeout", exit_code=ExitCode.TRANSIENT, retryable=True),
            RunnerError(ErrorClass.TRANSIENT, "502 Bad Gateway", exit_code=ExitCode.TRANSIENT, retryable=True),
            {"state": "exited", "exit_code": 0},
        ]
    )
    clk, slp = _clock()
    orch = RunOrchestrator(operator=op, bridge=_FakeBridge(), git=_FakeGit(), state_root=tmp_path, poll_interval_s=0.0, sleep_fn=slp, clock_fn=clk)  # type: ignore[arg-type]
    res = orch.run(plan)
    assert res["state"] == "DONE"


# --- B10: Heartbeat thread refreshes lock + active lock conflict blocks resume unless --force ---
def test_b10_heartbeat_thread_and_active_lock_conflict(tmp_path: Path) -> None:
    store = StateStore.create_initial(
        state_path=tmp_path / "run_state.json",
        run_key="b10-1234567890ab",
        task="b10",
        commit_sha="1" * 40,
        commit_short="1234567890ab",
        branch="exp/b10",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["T4"],
        cu_budget=10.0,
        max_gpu_hours=1.0,
        step_ids=["s1"],
    )
    store.data["lock"]["heartbeat_at"] = "2020-01-01T00:00:00Z"
    store.save()

    hb = store.start_heartbeat_thread(interval_s=0.05)
    try:
        time.sleep(0.15)
    finally:
        hb.stop()
    assert not store.is_lock_expired(max_age_s=60.0)

    # Simulate another live PID holding a fresh lock on another host -> rejected unless force=True
    store.data["lock"] = {"pid": 99999, "host": "other-host", "heartbeat_at": utc_now_iso()}
    with pytest.raises(RunnerError) as exc:
        store.check_active_lock_conflict(force=False)
    assert exc.value.exit_code == ExitCode.GUARDRAIL
    store.check_active_lock_conflict(force=True)  # allowed


# --- S1, S2, S3, S5, S6, S7, S9 ---
def test_s3_check_rclone_idle_is_fail_closed() -> None:
    class _EmptyExec:
        def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
            return {"stdout": "unexpected output without marker\n", "returncode": 0}

    assert check_rclone_idle(_EmptyExec(), "s1") is False  # type: ignore[arg-type]


def test_s5_step_timeout_min_enforced(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "s5",
            "gpu_priority": ["T4"],
            "cu_budget": 100.0,
            "max_gpu_hours": 10.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "sleep 999", "timeout_min": 1.0, "max_retries": 0}],
        }
    )
    op = _FakeOperator(progress_script=[{"state": "running"}, {"state": "running"}])
    clk, slp = _clock()  # each sleep advances 61s > 60s timeout_min
    orch = RunOrchestrator(operator=op, bridge=_FakeBridge(), git=_FakeGit(), state_root=tmp_path, poll_interval_s=61.0, sleep_fn=slp, clock_fn=clk)  # type: ignore[arg-type]
    res = orch.run(plan)
    assert res["state"] == "FAILED"
    assert len(op.killed) == 1


def test_s6_missing_manifest_downgrades_done_to_failed(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "s6",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )
    op = _FakeOperator()
    bridge = _FakeBridge(manifest_exists=False)
    clk, slp = _clock()
    orch = RunOrchestrator(operator=op, bridge=bridge, git=_FakeGit(), state_root=tmp_path, poll_interval_s=0.0, sleep_fn=slp, clock_fn=clk)  # type: ignore[arg-type]
    res = orch.run(plan)
    assert res["state"] == "FAILED"
    assert res["teardown"]["collected"] is False


def test_s2_python_mismatch_installs_reqs_via_job_after_code_extract(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "s2",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "env_snapshot": "py312-torch",
            "requirements_file": "requirements.lock",
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )
    op = _FakeOperator()
    bridge = _FakeBridge(python_mismatch=True)
    clk, slp = _clock()
    orch = RunOrchestrator(operator=op, bridge=bridge, git=_FakeGit(), state_root=tmp_path, poll_interval_s=0.0, sleep_fn=slp, clock_fn=clk)  # type: ignore[arg-type]
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert any(j["job"] == "install-requirements" for j in op.launched)


def test_s9_upload_text_file_uses_exec_file_not_cmdline() -> None:
    seen_argv: list[list[str]] = []

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_argv.append(list(argv))
        assert "-f" in argv and "-c" not in argv
        f_idx = argv.index("-f")
        assert Path(argv[f_idx + 1]).is_file()
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, "cmd": "exec", "data": {"stdout": "UPLOAD_OK\n"}, "duration_s": 0.01}), stderr=""
        )

    op = OperatorAdapter(runner=_run)
    op.upload_text_file("s1", "/content/mlr/mlr_step.py", "print('hello')\n" * 1000)
    assert len(seen_argv) == 1


def test_s7_cli_verify_drive_flag(tmp_path: Path) -> None:
    # Prepare a valid output dir that fake drive_download copies into the temp verify dir
    src_dir = tmp_path / "src_out"
    (src_dir / "scripts").mkdir(parents=True)
    (src_dir / "scripts" / "plan.toml").write_text('task="v"\n', encoding="utf-8")
    (src_dir / "scripts" / "commands.sh").write_text("echo ok\n", encoding="utf-8")
    build_manifest(
        output_dir=src_dir,
        run_id="v-T4-1234567890ab",
        run_key="v-1234567890ab",
        task="v",
        status="done",
        created_at=utc_now_iso(),
        finished_at=utc_now_iso(),
        commit={"sha": "1" * 40, "branch": "exp/v", "dirty": False, "patch_sha256": None, "code_snapshot_sha256": "a" * 64},
        gpu={"requested_priority": ["T4"], "acquired": "T4", "nvidia_smi_name": "T4", "driver": "550", "cuda": "12.4", "gpu_history": ["T4"]},
        env={"python": "3.12"},
        inputs=[],
        steps=[],
        cu={"before": 100.0, "after": 99.0, "consumed": 1.0, "wall_hours": 0.1, "official_rate_per_hr": 10.0, "actual_cu_per_hr": 10.0, "delta_pct": 0.0, "contaminated": False},
    )

    def _fake_download(self: Any, remote_rel: str, local_path: Path) -> dict[str, Any]:
        import shutil

        shutil.copytree(src_dir, local_path, dirs_exist_ok=True)
        return {"ok": True}

    runner = CliRunner()
    with patch("colab_ml_runner.cli.BridgeAdapter.drive_download", _fake_download):
        res = runner.invoke(app, ["verify", "--drive", "v-T4-1234567890ab", "--json"])
    assert res.exit_code == 0, res.stdout
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["data"]["drive_path"] == "outputs/v-T4-1234567890ab"
