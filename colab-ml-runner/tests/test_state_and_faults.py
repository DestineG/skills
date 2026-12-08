"""R2: Strict state machine transition enforcement & fault injection at every post-PROVISIONING state."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from colab_ml_runner.errors import ErrorClass, ExitCode, InvalidTransitionError, RunnerError
from colab_ml_runner.plan import parse_plan_dict
from colab_ml_runner.stages import RunOrchestrator
from colab_ml_runner.state import TERMINAL_STATES, RunState, StateStore


class FakeGit:
    def preflight_check(self, **kwargs: Any) -> Any:
        from colab_ml_runner.adapters.git import GitSnapshotInfo

        return GitSnapshotInfo(
            sha="1234567890abcdef1234567890abcdef12345678",
            short="1234567890ab",
            branch="exp/fault-test-20261205",
            dirty=False,
            patch_path=None,
            patch_sha256=None,
        )

    def create_archive(self, dest_tar: Path) -> str:
        dest_tar.parent.mkdir(parents=True, exist_ok=True)
        dest_tar.write_bytes(b"fake-tar")
        return "c" * 64

    def push_exp_branch(self, branch: str) -> dict[str, str]:
        return {"pushed_branch": branch}


class FakeOperator:
    def __init__(self, *, trigger_preempt_once: bool = False) -> None:
        self.stop_calls: list[str] = []
        self.acquire_calls: list[dict[str, Any]] = []
        self._trigger_preempt_once = trigger_preempt_once
        self._progress_count = 0

    def doctor(self) -> dict[str, Any]:
        return {"healthy": True}

    def usage(self) -> dict[str, Any]:
        return {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0, "ts": "2026-12-05T00:00:00Z"}

    def sessions(self) -> dict[str, Any]:
        return {"sessions": [], "count": 0}

    def stop_orphans(self, **kwargs: Any) -> dict[str, Any]:
        return {"stopped": [], "failed": [], "unstoppable_orphans": []}

    def acquire(self, **kwargs: Any) -> dict[str, Any]:
        self.acquire_calls.append(kwargs)
        gpu = kwargs["priority"][0]
        return {
            "session": kwargs["session"],
            "gpu": gpu,
            "nvidia_smi_name": f"NVIDIA {gpu}",
            "usage_before": {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},
            "usage_after": {"balance": 1000.0, "rate_per_hr": 10.0, "active_assignments": 1},
        }

    def stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.stop_calls.append(session)
        return {
            "session": session,
            "stopped": True,
            "verified": True,
            "usage_after": {"balance": 999.0, "rate_per_hr": 0.0, "active_assignments": 0},
        }

    def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
        if "CODE_EXTRACT_OK" in code:
            return {"stdout": "CODE_EXTRACT_OK\n", "stderr": "", "returncode": 0}
        return {"stdout": "RCLONE_PIDS=\n", "stderr": "", "returncode": 0}

    def upload_text_file(self, session: str, remote_path: str, content: str, **kwargs: Any) -> dict[str, Any]:
        return {"stdout": "UPLOAD_OK\n"}

    def job_launch(self, **kwargs: Any) -> dict[str, Any]:
        return {"job": kwargs["job"], "pgid": 100}

    def job_progress(self, **kwargs: Any) -> dict[str, Any]:
        self._progress_count += 1
        if self._trigger_preempt_once and self._progress_count == 1:
            raise RunnerError(ErrorClass.NOT_FOUND, "Session lost (404)", exit_code=ExitCode.NOT_FOUND)
        return {"state": "exited", "exit_code": 0}

    def job_wait(self, **kwargs: Any) -> dict[str, Any]:
        return {"state": "exited", "exit_code": 0}

    def job_kill(self, **kwargs: Any) -> dict[str, Any]:
        return {"killed": True}


class FakeBridge:
    def bootstrap(self, session: str, **kwargs: Any) -> dict[str, Any]:
        return {"session": session}

    def vm_info(self, session: str) -> dict[str, Any]:
        return {"python": "3.12.3", "gpu": "NVIDIA H100", "driver": "550", "cuda": "12.4", "disk_free": 10**11}

    def pull(self, session: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    def push(self, session: str, **kwargs: Any) -> dict[str, Any]:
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
        return {"ok": True}

    def drive_exists(self, remote_drive_rel: str) -> dict[str, Any]:
        return {"exists": remote_drive_rel.endswith("manifest.json") and "outputs/" in remote_drive_rel and False}

    def drive_cat(self, remote_drive_rel: str) -> dict[str, Any]:
        return {"content": ""}


def _simple_plan():
    return parse_plan_dict(
        {
            "task": "faultdemo",
            "gpu_priority": ["H100"],
            "cu_budget": 50.0,
            "max_gpu_hours": 4.0,
            "steps": [
                {"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "resumable": True}
            ],
        }
    )


def test_illegal_state_transitions_raise(tmp_path: Path) -> None:
    store = StateStore.create_initial(
        state_path=tmp_path / "run_state.json",
        run_key="demo-1234567890ab",
        task="demo",
        commit_sha="1" * 40,
        commit_short="1" * 12,
        branch="exp/demo",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["H100"],
        cu_budget=10.0,
        max_gpu_hours=1.0,
        step_ids=["s1"],
    )
    with pytest.raises(InvalidTransitionError):
        store.transition(RunState.RUNNING)
    store.transition(RunState.PREFLIGHT)
    store.transition(RunState.FAILED)
    with pytest.raises(InvalidTransitionError):
        store.transition(RunState.RUNNING)


@pytest.mark.parametrize("fault_stage", ["PROVISIONING", "RUNNING", "PREEMPTED", "COLLECTING"])
def test_fault_injection_guarantees_operator_stop_and_teardown(tmp_path: Path, fault_stage: str) -> None:
    op = FakeOperator(trigger_preempt_once=(fault_stage == "PREEMPTED"))
    bridge = FakeBridge()
    git = FakeGit()

    clock_val = [0.0]

    def fake_clock() -> float:
        return clock_val[0]

    def fake_sleep(sec: float) -> None:
        clock_val[0] += max(sec, 61.0)

    def inject(stage: str) -> None:
        if stage == fault_stage:
            raise RuntimeError(f"Injected fault at {stage}")

    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=git,  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=60.0,
        settle_max_wait_s=120.0,
        sleep_fn=fake_sleep,
        clock_fn=fake_clock,
        fault_hook=inject,
    )

    if fault_stage == "COLLECTING":
        # COLLECTING catches exceptions, marks collected=false, and proceeds cleanly to TEARDOWN -> FAILED
        res = orch.run(_simple_plan())
        assert res["state"] == "FAILED"
    else:
        with pytest.raises(RuntimeError, match=f"Injected fault at {fault_stage}"):
            orch.run(_simple_plan())

    state_file = tmp_path / "runs" / "faultdemo-1234567890ab" / "run_state.json"
    loaded = StateStore.load(state_file)
    assert len(op.stop_calls) >= 1, f"operator.stop was not called for fault at {fault_stage}"
    assert loaded.state in TERMINAL_STATES
    assert loaded.data["teardown"]["done"] is True
