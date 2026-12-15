"""R3 (resume), R4 (preemption), R5 (isolation), R8/R9 (quiet IO & prefetch), R10 (ledger/budget), R11 (sweep)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.ledger import CULedger, evaluate_budget, settle_usage
from colab_ml_runner.plan import parse_plan_dict
from colab_ml_runner.stages import RunOrchestrator, sweep_orphans
from colab_ml_runner.state import RunState, StateStore


class MockGit:
    def preflight_check(self, **kwargs: Any) -> Any:
        from colab_ml_runner.adapters.git import GitSnapshotInfo

        return GitSnapshotInfo(
            sha="aabbccddeeff00112233445566778899aabbccdd",
            short="aabbccddeeff",
            branch="exp/flow-test-20261205",
            dirty=False,
            patch_path=None,
            patch_sha256=None,
        )

    def create_archive(self, dest_tar: Path) -> str:
        dest_tar.parent.mkdir(parents=True, exist_ok=True)
        dest_tar.write_bytes(b"tar-bytes")
        return "d" * 64


class RichFakeBridge:
    def __init__(self, *, existing_files: dict[str, str] | None = None, fail_jobs_wait: bool = False) -> None:
        self.drive_files: dict[str, str] = dict(existing_files or {})
        self.calls: list[tuple[str, Any]] = []
        self.fail_jobs_wait = fail_jobs_wait

    def bootstrap(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("bootstrap", session))
        return {"session": session}

    def vm_info(self, session: str) -> dict[str, Any]:
        return {"python": "3.12.3", "gpu": "NVIDIA GPU", "driver": "550", "cuda": "12.4", "disk_free": 10**11}

    def pull(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("pull", kwargs))
        return {"ok": True}

    def push(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("push", kwargs))
        dest = kwargs.get("dest_drive_rel", "")
        if dest.startswith("outputs/"):
            self.drive_files[f"{dest}/manifest.json"] = "{}"
        return {"ok": True}

    def watch_start(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("watch_start", kwargs["tag"]))
        return {"ok": True}

    def watch_stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("watch_stop", kwargs["tag"]))
        return {"stopped": True}

    def watch_pause(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("watch_pause", kwargs["tag"]))
        return {"state": "paused"}

    def watch_resume(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("watch_resume", kwargs["tag"]))
        return {"state": "running"}

    def jobs_list(self, session: str) -> dict[str, Any]:
        return {"jobs": []}

    def jobs_stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("jobs_stop", kwargs["tag"]))
        return {"stopped": True}

    def jobs_wait(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("jobs_wait", kwargs["tag"]))
        if self.fail_jobs_wait:
            raise RunnerError(ErrorClass.UNKNOWN, "bg pull failed", exit_code=ExitCode.UNKNOWN)
        return {"state": "done"}

    def drive_upload(self, local_path: Any, remote_drive_rel: str) -> dict[str, Any]:
        self.calls.append(("drive_upload", remote_drive_rel))
        self.drive_files[remote_drive_rel] = "uploaded"
        return {"ok": True}

    def drive_exists(self, remote_drive_rel: str) -> dict[str, Any]:
        return {"exists": remote_drive_rel in self.drive_files, "size": 100}

    def drive_cat(self, remote_drive_rel: str) -> dict[str, Any]:
        return {"content": self.drive_files.get(remote_drive_rel, "")}


class RichFakeOperator:
    def __init__(
        self,
        *,
        gpu_sequence: list[str] | None = None,
        progress_script: list[Any] | None = None,
        usage_script: list[dict[str, Any]] | None = None,
        live_sessions: list[dict[str, Any]] | None = None,
        rclone_busy: bool = False,
        unstoppable_orphans: list[dict[str, Any]] | None = None,
    ) -> None:
        self.gpu_sequence = list(gpu_sequence or ["H100"])
        self.progress_script = list(progress_script or [])
        self.usage_script = list(usage_script or [])
        self.live_sessions = list(live_sessions or [])
        self.rclone_busy = rclone_busy
        self.unstoppable_orphans = list(unstoppable_orphans or [])
        self.launched_jobs: list[dict[str, Any]] = []
        self.killed_jobs: list[dict[str, Any]] = []
        self.stopped_sessions: list[str] = []
        self.acquire_calls: list[dict[str, Any]] = []
        self.orphan_stop_calls: list[dict[str, Any]] = []

    def doctor(self) -> dict[str, Any]:
        return {"healthy": True}

    def usage(self) -> dict[str, Any]:
        if self.usage_script:
            return self.usage_script.pop(0)
        return {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0}

    def sessions(self) -> dict[str, Any]:
        return {"sessions": self.live_sessions, "count": len(self.live_sessions)}

    def stop_orphans(self, **kwargs: Any) -> dict[str, Any]:
        self.orphan_stop_calls.append(kwargs)
        excluded = set(kwargs.get("exclude") or [])
        prefix = kwargs["prefix"]
        stopped = [
            s["name"]
            for s in self.live_sessions
            if s["name"].startswith(prefix) and s["name"] not in excluded and not s.get("orphan")
        ]
        return {
            "prefix": prefix,
            "excluded": sorted(excluded),
            "stopped": stopped,
            "failed": [],
            "unstoppable_orphans": self.unstoppable_orphans,
        }

    def acquire(self, **kwargs: Any) -> dict[str, Any]:
        self.acquire_calls.append(kwargs)
        if kwargs["priority"] == ["CPU"]:
            gpu = "CPU"
        else:
            gpu = self.gpu_sequence.pop(0) if self.gpu_sequence else kwargs["priority"][0]
        return {
            "session": kwargs["session"],
            "gpu": gpu,
            "nvidia_smi_name": f"NVIDIA {gpu}",
            "usage_before": {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},
            "usage_after": {"balance": 1000.0, "rate_per_hr": 10.0, "active_assignments": 1},
        }

    def stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.stopped_sessions.append(session)
        return {
            "session": session,
            "stopped": True,
            "verified": True,
            "usage_after": {"balance": 995.0, "rate_per_hr": 0.0, "active_assignments": 0},
        }

    def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
        if "CODE_EXTRACT_OK" in code:
            return {"stdout": "CODE_EXTRACT_OK\n", "returncode": 0}
        if "DIR_BYTES=" in code:
            return {"stdout": "DIR_BYTES=4096\n", "returncode": 0}
        if "pgrep" in code:
            return {"stdout": "RCLONE_PIDS=4242\n" if self.rclone_busy else "RCLONE_PIDS=\n", "returncode": 0}
        return {"stdout": "OK\n", "returncode": 0}

    def upload_text_file(self, session: str, remote_path: str, content: str, **kwargs: Any) -> dict[str, Any]:
        return {"stdout": "UPLOAD_OK\n"}

    def job_launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launched_jobs.append(kwargs)
        return {"job": kwargs["job"], "pgid": 123}

    def job_progress(self, **kwargs: Any) -> dict[str, Any]:
        if self.progress_script:
            item = self.progress_script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return {"state": "exited", "exit_code": 0}

    def job_wait(self, **kwargs: Any) -> dict[str, Any]:
        return {"state": "exited", "exit_code": 0}

    def job_kill(self, **kwargs: Any) -> dict[str, Any]:
        self.killed_jobs.append(kwargs)
        return {"killed": True}


def _make_clock():
    t = [0.0]

    def clock() -> float:
        return t[0]

    def sleep(s: float) -> None:
        t[0] += max(s, 61.0)

    return clock, sleep


def test_r4_preemption_reacquires_different_gpu_and_updates_gpu_history(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "preempt-exp",
            "gpu_priority": ["H100", "A100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "steps": [
                {"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "resumable": True},
                {"id": "bench", "kind": "bench_latency", "io": "quiet", "cmd": "python bench.py"},
            ],
        }
    )
    op = RichFakeOperator(
        gpu_sequence=["H100", "A100"],
        progress_script=[
            RunnerError(ErrorClass.NOT_FOUND, "Session lost (404)", exit_code=ExitCode.NOT_FOUND),
            {"state": "exited", "exit_code": 0},  # train resumed on A100
            {"state": "exited", "exit_code": 0},  # bench on A100
        ],
    )
    bridge = RichFakeBridge(existing_files={"ckpt/preempt-exp-aabbccddeeff": "ckpt"})
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert res["gpu_history"] == ["H100", "A100"]
    assert res["run_id"] == "preempt-exp-aabbccddeeff"
    # Both mlr-preempt-exp-a1 (preempted) and mlr-preempt-exp-a2 (final) were stopped
    assert "mlr-preempt-exp-a1" in op.stopped_sessions
    assert "mlr-preempt-exp-a2" in op.stopped_sessions


def test_r3_resume_skips_completed_steps_and_reattaches_live_session(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "resume-exp",
            "gpu_priority": ["H100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "steps": [
                {"id": "bench1", "kind": "bench_latency", "io": "quiet", "cmd": "python bench1.py"},
                {"id": "train2", "kind": "train", "io": "overlap", "cmd": "python train2.py", "resumable": True},
            ],
        }
    )
    run_key = "resume-exp-aabbccddeeff"
    run_id = "resume-exp-H100-aabbccddeeff"
    state_path = tmp_path / "runs" / run_key / "run_state.json"
    store = StateStore.create_initial(
        state_path=state_path,
        run_key=run_key,
        task="resume-exp",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/resume",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["H100"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["bench1", "train2"],
    )
    store.transition(RunState.PREFLIGHT)
    store.transition(RunState.ACQUIRING)
    store.transition(RunState.PROVISIONING)
    store.transition(RunState.RUNNING)
    store.data["current"] = {
        "attempt": 1,
        "session": "mlr-resume-exp-a1",
        "gpu": "H100",
        "run_id": run_id,
        "active_job": "train2-a1",
        "active_step": "train2",
    }
    store.data["attempts"].append(
        {
            "attempt": 1,
            "session": "mlr-resume-exp-a1",
            "gpu": "H100",
            "acquired_at": "2026-12-05T00:00:00Z",
            "released_at": None,
            "end_reason": None,
            "cu_before": 1000.0,
            "cu_after": None,
            "official_rate_per_hr": 10.0,
        }
    )
    store.data["steps"]["bench1"]["run_id"] = run_id
    store.data["steps"]["train2"]["status"] = "running"
    store.data["steps"]["train2"]["attempts"] = 1
    store.save()

    # Drive has completed marker for bench1 -> must be skipped!
    bridge = RichFakeBridge(
        existing_files={
            f"outputs/{run_id}/steps/bench1.json": json.dumps({"step_id": "bench1", "status": "done", "gpu": "H100"})
        }
    )
    op = RichFakeOperator(
        live_sessions=[{"name": "mlr-resume-exp-a1", "gpu": "H100", "orphan": False}],
        progress_script=[{"state": "exited", "exit_code": 0}],
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan, resume_state=store)
    assert res["state"] == "DONE"
    # Reattached to live session -> acquire was NEVER called!
    assert op.acquire_calls == []
    # bench1 was skipped and train2 was reattached without re-launching
    launched_names = [j["job"] for j in op.launched_jobs]
    assert not any(n.startswith("bench1") for n in launched_names)
    assert not any(n.startswith("train2") for n in launched_names)


def test_r5_output_isolation_refuses_overwrite_unless_resume(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "iso-exp",
            "gpu_priority": ["H100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )
    existing_manifest = "outputs/iso-exp-aabbccddeeff/manifest.json"
    bridge = RichFakeBridge(existing_files={existing_manifest: "{}"})
    op = RichFakeOperator(gpu_sequence=["H100"])
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with pytest.raises(RunnerError) as exc:
        orch.run(plan)
    assert exc.value.exit_code == ExitCode.GUARDRAIL
    assert "mlr-iso-exp-a1" in op.stopped_sessions


def test_r8_quiet_io_and_r9_prefetch_wait_and_fallback(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "io-exp",
            "gpu_priority": ["H100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "inputs": [
                {"alias": "m1", "kind": "model", "id": "org/m1", "revision": "1" * 40},
                {"alias": "m2", "kind": "model", "id": "org/m2", "revision": "2" * 40},
            ],
            "steps": [
                {"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "prefetch": ["m2"]},
                {"id": "bench", "kind": "bench_latency", "io": "quiet", "cmd": "python b.py", "inputs": ["m2"]},
            ],
        }
    )
    # Pre-seed cache on Drive so Stage 0 skips CPU download; simulate jobs_wait failure -> fallback foreground pull
    bridge = RichFakeBridge(
        existing_files={f"cache/hf/org__m1@{'1' * 12}": "1", f"cache/hf/org__m2@{'2' * 12}": "1"},
        fail_jobs_wait=True,
    )
    op = RichFakeOperator(gpu_sequence=["H100"])
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    call_names = [c[0] for c in bridge.calls]
    assert "watch_start" in call_names
    assert "jobs_wait" in call_names
    assert "watch_pause" in call_names
    assert "watch_resume" in call_names
    # Fallback foreground pull for m2 happened after jobs_wait failed
    bg_pulls = [c[1] for c in bridge.calls if c[0] == "pull" and c[1].get("background") is True]
    fg_pulls = [c[1] for c in bridge.calls if c[0] == "pull" and c[1].get("background") is False]
    assert any(p.get("tag") == "prefetch-m2" for p in bg_pulls)
    assert any("inputs/m2" in p.get("dest_vm", "") for p in fg_pulls)

    # Also verify quiet step is rejected if rclone is still busy
    op_busy = RichFakeOperator(gpu_sequence=["H100"], rclone_busy=True)
    orch_busy = RunOrchestrator(
        operator=op_busy,  # type: ignore[arg-type]
        bridge=RichFakeBridge(existing_files={f"cache/hf/org__m1@{'1' * 12}": "1", f"cache/hf/org__m2@{'2' * 12}": "1"}),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "busy",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with pytest.raises(RunnerError) as exc:
        orch_busy.run(plan)
    assert exc.value.exit_code == ExitCode.GUARDRAIL


def test_r10_ledger_settle_contamination_and_budget_circuit_breaker(tmp_path: Path) -> None:
    # 1. settle_usage waits for rate == 0.0 and two equal readings >= 60s apart
    readings = [
        {"balance": 990.0, "rate_per_hr": 10.0, "active_assignments": 1},
        {"balance": 989.5, "rate_per_hr": 0.0, "active_assignments": 0},
        {"balance": 989.5, "rate_per_hr": 0.0, "active_assignments": 0},
    ]
    clock, sleep = _make_clock()
    settled = settle_usage(lambda: readings.pop(0), poll_interval_s=60.0, min_stable_s=60.0, sleep_fn=sleep, clock_fn=clock)
    assert settled["settled"] is True
    assert settled["balance"] == 989.5

    # 2. evaluate_budget thresholds (95% soft_stop, 100% hard_abort)
    assert evaluate_budget(cu_budget=100, balance_start=1000, balance_now=950, rate_per_hr=10, elapsed_hours=1).action == "ok"
    assert evaluate_budget(cu_budget=100, balance_start=1000, balance_now=904, rate_per_hr=10, elapsed_hours=1).action == "soft_stop"
    assert evaluate_budget(cu_budget=100, balance_start=1000, balance_now=900, rate_per_hr=10, elapsed_hours=1).action == "hard_abort"

    # 3. End-to-end budget circuit breaker: STOP -> grace -> COLLECTING -> TEARDOWN -> ABORTED + contaminated flag
    plan = parse_plan_dict(
        {
            "task": "budget-exp",
            "gpu_priority": ["H100"],
            "cu_budget": 10.0,
            "cu_budget_mode": "strict_account",
            "max_gpu_hours": 6.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    op = RichFakeOperator(
        gpu_sequence=["H100"],
        progress_script=[{"state": "running"}],
        usage_script=[
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
            {"balance": 990.3, "rate_per_hr": 12.0, "active_assignments": 2},  # budget_check: 9.7/10 (97% -> soft_stop) & contaminated!
            {"balance": 990.0, "rate_per_hr": 0.0, "active_assignments": 0},  # settle 1
            {"balance": 990.0, "rate_per_hr": 0.0, "active_assignments": 0},  # settle 2
        ],
        unstoppable_orphans=[{"name": "?", "gpu": "T4", "orphan": True}],
    )
    bridge = RichFakeBridge(existing_files={"ckpt/preempt-exp-aabbccddeeff": "ckpt"})
    clock2, sleep2 = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        grace_s=600,
        sleep_fn=sleep2,
        clock_fn=clock2,
    )
    res = orch.run(plan)
    assert res["state"] == "ABORTED"
    assert len(op.killed_jobs) == 1
    assert op.killed_jobs[0]["grace"] == "600s"
    assert res["teardown"]["done"] is True
    assert res["cu"]["contaminated"] is True

    ledger = CULedger(tmp_path / "runs" / "budget-exp-aabbccddeeff" / "cu_ledger.jsonl", "budget-exp-aabbccddeeff")
    summaries = ledger.summarize_attempts()
    assert len(summaries) == 1
    assert summaries[0]["before"] == 1000.0
    assert summaries[0]["after"] == 990.0
    assert summaries[0]["official_rate_per_hr"] == 10.0


def test_r11_orphan_sweep_stops_expired_and_spares_active(tmp_path: Path) -> None:
    # Active run with fresh heartbeat
    active_store = StateStore.create_initial(
        state_path=tmp_path / "runs" / "active-111111111111" / "run_state.json",
        run_key="active-111111111111",
        task="active",
        commit_sha="1" * 40,
        commit_short="1" * 12,
        branch="exp/active",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["H100"],
        cu_budget=10.0,
        max_gpu_hours=1.0,
        step_ids=["s1"],
    )
    active_store.transition(RunState.PREFLIGHT)
    active_store.transition(RunState.ACQUIRING)
    active_store.transition(RunState.PROVISIONING)
    active_store.data["current"] = {"attempt": 1, "session": "mlr-active-a1", "gpu": "H100", "run_id": "active-H100-111111111111"}
    active_store.save()

    # Stale run with expired heartbeat (30 min ago)
    stale_store = StateStore.create_initial(
        state_path=tmp_path / "runs" / "stale-222222222222" / "run_state.json",
        run_key="stale-222222222222",
        task="stale",
        commit_sha="2" * 40,
        commit_short="2" * 12,
        branch="exp/stale",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["H100"],
        cu_budget=10.0,
        max_gpu_hours=1.0,
        step_ids=["s1"],
    )
    stale_store.transition(RunState.PREFLIGHT)
    stale_store.transition(RunState.ACQUIRING)
    stale_store.transition(RunState.PROVISIONING)
    stale_store.data["current"] = {"attempt": 1, "session": "mlr-stale-a1", "gpu": "H100", "run_id": "stale-H100-222222222222"}
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_store.data["lock"]["heartbeat_at"] = old_ts
    stale_store.save()

    op = RichFakeOperator(
        live_sessions=[
            {"name": "mlr-active-a1", "gpu": "H100", "orphan": False},
            {"name": "mlr-stale-a1", "gpu": "H100", "orphan": False},
            {"name": "?", "gpu": "T4", "orphan": True},
        ],
        unstoppable_orphans=[{"name": "?", "gpu": "T4", "orphan": True}],
    )
    res = sweep_orphans(operator=op, state_root=tmp_path)  # type: ignore[arg-type]
    assert "mlr-active-a1" in res["excluded_active_sessions"]
    assert "mlr-stale-a1" not in res["excluded_active_sessions"]
    assert res["mlr"]["stopped"] == ["mlr-stale-a1"]
    assert res["contaminated"] is True
