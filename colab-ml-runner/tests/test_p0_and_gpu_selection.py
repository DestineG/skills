"""Unit tests for P0-1..P0-4 stability fixes, GPU Flexible Selection Stages 1-3, and P1 closures."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from colab_ml_runner.adapters.bridge import BridgeAdapter
from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.advise import generate_advice
from colab_ml_runner.cli import app
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import make_run_id
from colab_ml_runner.hardware import filter_compatible_gpus, resolve_gpu_spec
from colab_ml_runner.ledger import CULedger
from colab_ml_runner.plan import RequiresSpec, parse_plan_dict
from colab_ml_runner.stages import RunOrchestrator, _select_ckpt_entries
from colab_ml_runner.state import RunState, StateStore, utc_now_iso
from colab_ml_runner.steps import _retry_control

from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator, _make_clock


class ListingBridge(RichFakeBridge):
    """Fake bridge supporting drive_ls and recording watch_start kwargs."""

    def __init__(
        self,
        *,
        existing_files: dict[str, str] | None = None,
        ls_entries: dict[str, list[dict[str, Any]]] | None = None,
        disk_free: int = 10**11,
        fail_watch_once: bool = False,
    ) -> None:
        super().__init__(existing_files=existing_files)
        self.ls_entries = dict(ls_entries or {})
        self.disk_free = disk_free
        self.fail_watch_once = fail_watch_once
        self.watch_kwargs: list[dict[str, Any]] = []
        self._watch_failed = False

    def vm_info(self, session: str) -> dict[str, Any]:
        return {"python": "3.12.3", "gpu": "NVIDIA A100-SXM4-40GB", "driver": "550", "cuda": "12.4", "disk_free": self.disk_free}

    def drive_ls(self, remote_drive_rel: str) -> dict[str, Any]:
        return {"entries": self.ls_entries.get(remote_drive_rel, [])}

    def watch_start(self, session: str, **kwargs: Any) -> dict[str, Any]:
        if self.fail_watch_once and not self._watch_failed:
            self._watch_failed = True
            raise RunnerError(ErrorClass.TRANSIENT, "watch_start transient timeout", exit_code=ExitCode.TRANSIENT, retryable=True)
        self.watch_kwargs.append({"session": session, **kwargs})
        return super().watch_start(session, **kwargs)


# --- P0-1: Cross-session resume recovery, rerun_on_new_vm, disk check, resumable fail-fast ---
def test_p0_1_select_ckpt_entries_keeps_latest_two_and_non_step_files() -> None:
    entries = [
        {"path": "tokenizer/tokenizer.pkl", "size": 500},
        {"path": "config.json", "size": 100},
        {"path": "ckpt_00100.pt", "size": 1000},
        {"path": "optim_00100.pt", "size": 2000},
        {"path": "ckpt_00200.pt", "size": 1000},
        {"path": "ckpt_00300.pt", "size": 1000},
        {"path": "ckpt_00300.pt.tmp", "size": 9999},
    ]
    selected, total_bytes = _select_ckpt_entries(entries, keep_latest=2)
    assert "tokenizer/tokenizer.pkl" in selected
    assert "config.json" in selected
    assert "ckpt_00300.pt" in selected
    assert "ckpt_00200.pt" in selected
    assert "ckpt_00100.pt" not in selected
    assert "optim_00100.pt" not in selected
    assert "ckpt_00300.pt.tmp" not in selected
    assert total_bytes == 2600


def test_p0_1_select_ckpt_entries_always_keeps_all_best_weights_plus_latest_two() -> None:
    """3-seed preemption safeguard: always preserve all `*_best.pt` / `*_best.*` weights alongside latest 2 ckpts."""
    entries = [
        # 3-seed best checkpoints (both plain and matching _CKPT_STEP_RE via model_/ckpt_/step_ dirs)
        {"Path": "stage1b_seed42_best.pt", "Size": 1000, "IsDir": False},
        {"Path": "stage1b_seed43_best.pt", "Size": 1100, "IsDir": False},
        {"Path": "stage1b_seed44_best.pt", "Size": 1200, "IsDir": False},
        {"Path": "model_42_best.pt", "Size": 500, "IsDir": False},
        {"Path": "model_43_best.pt", "Size": 500, "IsDir": False},
        {"Path": "model_44_best.pt", "Size": 500, "IsDir": False},
        {"Path": "step_00100/ckpt_00100_best.safetensors", "Size": 400, "IsDir": False},
        {"Path": "ckpt_00050/best.pt", "Size": 300, "IsDir": False},
        # Incomplete .tmp best file must still be excluded
        {"Path": "stage1b_seed44_best.pt.tmp", "Size": 9999, "IsDir": False},
        # Regular step checkpoints: only latest 2 (step 300 & 400) should be retained
        {"Path": "ckpt_00100.pt", "Size": 200, "IsDir": False},
        {"Path": "ckpt_00200.pt", "Size": 200, "IsDir": False},
        {"Path": "ckpt_00300.pt", "Size": 250, "IsDir": False},
        {"Path": "ckpt_00400.pt", "Size": 350, "IsDir": False},
        # Latest symlink/file without step number stays preserved too
        {"Path": "stage1b_seed44_latest.pt", "Size": 600, "IsDir": False},
    ]
    selected, total_bytes = _select_ckpt_entries(entries, keep_latest=2)

    # All best checkpoints preserved regardless of count or _CKPT_STEP_RE match
    for must_keep in (
        "stage1b_seed42_best.pt",
        "stage1b_seed43_best.pt",
        "stage1b_seed44_best.pt",
        "model_42_best.pt",
        "model_43_best.pt",
        "model_44_best.pt",
        "step_00100/ckpt_00100_best.safetensors",
        "ckpt_00050/best.pt",
        "stage1b_seed44_latest.pt",
        "ckpt_00300.pt",
        "ckpt_00400.pt",
    ):
        assert must_keep in selected, f"expected {must_keep} in selected"

    # Older regular step checkpoints and .tmp files still excluded
    assert "ckpt_00100.pt" not in selected
    assert "ckpt_00200.pt" not in selected
    assert "stage1b_seed44_best.pt.tmp" not in selected
    assert total_bytes == (1000 + 1100 + 1200 + 500 + 500 + 500 + 400 + 300 + 600 + 250 + 350)


def test_p0_1_ckpt_restore_disk_check_and_rerun_on_new_vm(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "resume-p01",
            "gpu_priority": ["H100", "A100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "steps": [
                {"id": "seed", "kind": "preprocess", "io": "overlap", "cmd": "python seed.py", "rerun_on_new_vm": True},
                {"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "resumable": True},
            ],
        }
    )
    run_key = "resume-p01-aabbccddeeff"
    ckpt_root = f"ckpt/{run_key}"

    # 1. Preemption triggers ckpt restore + seed rerun_on_new_vm on attempt 2
    bridge = ListingBridge(
        existing_files={ckpt_root: "dir"},
        ls_entries={
            ckpt_root: [
                {"path": "tokenizer/tokenizer.pkl", "size": 1000},
                {"path": "ckpt_100.pt", "size": 1000},
                {"path": "ckpt_200.pt", "size": 1000},
                {"path": "ckpt_300.pt", "size": 1000},
            ]
        },
    )
    op = RichFakeOperator(
        gpu_sequence=["H100", "A100"],
        progress_script=[
            {"state": "exited", "exit_code": 0},  # seed on a1
            RunnerError(ErrorClass.NOT_FOUND, "404 gone", exit_code=ExitCode.NOT_FOUND),  # train preempted on a1
            {"state": "exited", "exit_code": 0},  # seed rerun on a2!
            {"state": "exited", "exit_code": 0},  # train resumed on a2
        ],
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "ok",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    seed_jobs = [j for j in op.launched_jobs if j["job"].startswith("seed-")]
    assert len(seed_jobs) == 2  # ran on a1 AND re-ran on a2
    pulled_srcs = [c[1]["src_drive_rel"] for c in bridge.calls if c[0] == "pull"]
    assert f"{ckpt_root}/tokenizer/tokenizer.pkl" in pulled_srcs
    assert f"{ckpt_root}/ckpt_300.pt" in pulled_srcs
    assert f"{ckpt_root}/ckpt_200.pt" in pulled_srcs
    assert f"{ckpt_root}/ckpt_100.pt" not in pulled_srcs

    # 2. Insufficient disk when including ckpt size -> GUARDRAIL
    bridge_small = ListingBridge(
        existing_files={ckpt_root: "dir"},
        ls_entries={ckpt_root: [{"path": "ckpt_500.pt", "size": 10_000_000}]},
        disk_free=5_000_000,
    )
    op2 = RichFakeOperator(
        gpu_sequence=["H100", "A100"],
        progress_script=[
            {"state": "exited", "exit_code": 0},
            RunnerError(ErrorClass.NOT_FOUND, "404 gone", exit_code=ExitCode.NOT_FOUND),
        ],
    )
    orch2 = RunOrchestrator(
        operator=op2,  # type: ignore[arg-type]
        bridge=bridge_small,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "small",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with pytest.raises(RunnerError) as exc_disk:
        orch2.run(plan)
    assert exc_disk.value.exit_code == ExitCode.GUARDRAIL
    assert "disk space" in exc_disk.value.message.lower()


def test_p0_1_resumable_step_attempt2_without_ckpt_fails_fast(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "failfast",
            "gpu_priority": ["H100", "A100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "resumable": True}],
        }
    )
    op = RichFakeOperator(
        gpu_sequence=["H100", "A100"],
        progress_script=[RunnerError(ErrorClass.NOT_FOUND, "preempted", exit_code=ExitCode.NOT_FOUND)],
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # NO ckpt on Drive!
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with pytest.raises(RunnerError) as exc:
        orch.run(plan)
    assert exc.value.exit_code == ExitCode.INTEGRITY
    assert "fail-fast" in exc.value.message


# --- P0-2 & P0-3: _retry_control, idempotent job_launch, NOT_FOUND live probe, watch mirror/bwlimit ---
def test_p0_2_and_p0_3_retry_control_idempotent_launch_not_found_live_and_watch_flags(tmp_path: Path) -> None:
    # 1. _retry_control retries transient errors
    attempts = [0]

    def _flaky() -> str:
        attempts[0] += 1
        if attempts[0] < 3:
            raise RunnerError(ErrorClass.TRANSIENT, "blip", exit_code=ExitCode.TRANSIENT, retryable=True)
        return "ok"

    assert _retry_control(_flaky, label="test", base_delay_s=0.0, sleep_fn=lambda _: None) == "ok"
    assert attempts[0] == 3

    # 2. Idempotent job_launch + NOT_FOUND on live session + watch_start retry & mirror/bwlimit passthrough
    plan = parse_plan_dict(
        {
            "task": "ctrl-retry",
            "gpu_priority": ["A100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "ckpt_watch_mode": "mirror",
            "ckpt_watch_bwlimit": "25M",
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )

    class _IdempotentLaunchOp(RichFakeOperator):
        def __init__(self) -> None:
            super().__init__(
                gpu_sequence=["A100"],
                live_sessions=[{"name": "mlr-ctrl-retry-a1"}],
                progress_script=[
                    {"state": "running"},  # probed on retry of job_launch -> already running!
                    RunnerError(ErrorClass.NOT_FOUND, "transient 404 on live vm", exit_code=ExitCode.NOT_FOUND),
                    {"state": "exited", "exit_code": 0},
                ],
            )
            self.launch_calls = 0

        def job_launch(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs["job"] == "train-a1":
                self.launch_calls += 1
                if self.launch_calls == 1:
                    raise RunnerError(ErrorClass.TRANSIENT, "launch timeout", exit_code=ExitCode.TRANSIENT, retryable=True)
            return super().job_launch(**kwargs)

    op = _IdempotentLaunchOp()
    bridge = ListingBridge(fail_watch_once=True)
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
    assert op.launch_calls == 1  # idempotent: saw job already running on retry, did NOT double-launch!
    ckpt_watches = [w for w in bridge.watch_kwargs if w["tag"] == "mlr-ckpt"]
    assert ckpt_watches and ckpt_watches[0]["mode"] == "mirror" and ckpt_watches[0]["bwlimit"] == "25M"

    # 3. BridgeAdapter passes --mode, --bwlimit and uses >=300s timeout for watch/jobs
    seen: list[tuple[list[str], float]] = []

    def _fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((list(argv), float(kwargs["timeout"])))
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True, "data": {}}), stderr="")

    ba = BridgeAdapter(runner=_fake_run)
    ba.watch_start("s1", src_vm="/content/mlr/ckpt", dest_drive_rel="ckpt/k1", tag="mlr-ckpt", mode="mirror", bwlimit="25M")
    ba.jobs_list("s1")
    assert "--mode" in seen[0][0] and "mirror" in seen[0][0]
    assert "--bwlimit" in seen[0][0] and "25M" in seen[0][0]
    assert seen[0][1] >= 300.0
    assert seen[1][1] >= 300.0


# --- P0-4: Cooperative timeout grace + 24h proactive rotation ---
def test_p0_4_cooperative_step_timeout_and_proactive_24h_rotation(tmp_path: Path) -> None:
    # 1. Step timeout uses step stop_grace_s (default 600s for train), NOT 30s
    plan_to = parse_plan_dict(
        {
            "task": "coop-to",
            "gpu_priority": ["A100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "timeout_min": 1, "max_retries": 0}],
        }
    )
    t = [0.0]

    def _clock_to() -> float:
        t[0] += 70.0  # exceed 1 min timeout
        return t[0]

    op_to = RichFakeOperator(gpu_sequence=["A100"], progress_script=[{"state": "running"}])
    orch_to = RunOrchestrator(
        operator=op_to,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "to",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=lambda _: None,
        clock_fn=_clock_to,
    )
    res_to = orch_to.run(plan_to)
    assert res_to["state"] == "FAILED"
    assert op_to.killed_jobs and op_to.killed_jobs[0]["grace"] == "600s"

    # 2. Proactive 24h rotation at session_max_hours (23.3h) rotates cleanly to a2 without failing
    plan_rot = parse_plan_dict(
        {
            "task": "rot24",
            "gpu_priority": ["A100"],
            "cu_budget": 600.0,
            "max_gpu_hours": 48.0,
            "session_max_hours": 23.3,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "resumable": True}],
        }
    )
    clk = [0.0]

    def _clock_rot() -> float:
        return clk[0]

    class _RotateOp(RichFakeOperator):
        def job_progress(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs["session"] == "mlr-rot24-a1":
                clk[0] = 23.5 * 3600.0  # cross 23.3h on a1!
                return {"state": "running"}
            return {"state": "exited", "exit_code": 0}

    op_rot = _RotateOp(gpu_sequence=["A100", "A100"])
    bridge_rot = RichFakeBridge(existing_files={"ckpt/rot24-aabbccddeeff": "ckpt"})
    orch_rot = RunOrchestrator(
        operator=op_rot,  # type: ignore[arg-type]
        bridge=bridge_rot,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "rot",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=lambda _: None,
        clock_fn=_clock_rot,
    )
    res_rot = orch_rot.run(plan_rot)
    assert res_rot["state"] == "DONE"
    assert "mlr-rot24-a1" in op_rot.stopped_sessions
    assert "mlr-rot24-a2" in op_rot.stopped_sessions
    assert op_rot.killed_jobs and op_rot.killed_jobs[0]["grace"] == "600s"


# --- GPU Stage 1: Tiered patience, --unlock passthrough, AWAITING_DECISION (exit 10), resume --gpu-override ---
def test_gpu_stage1_tiers_unlock_awaiting_decision_and_override(tmp_path: Path) -> None:
    # 1. OperatorAdapter passes --unlock and dynamic timeout
    seen: list[tuple[list[str], float]] = []

    def _fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((list(argv), float(kwargs["timeout"])))
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True, "data": {"gpu": "G4"}}), stderr="")

    op_adapter = OperatorAdapter(runner=_fake_run)
    op_adapter.acquire(session="s1", priority=["G4", "A100"], max_wait="360m", unlock={"A100": 45})
    assert "--unlock" in seen[0][0]
    assert "A100=45m" in seen[0][0]
    assert "--max-wait" in seen[0][0] and "360m" in seen[0][0]
    assert seen[0][1] >= 360 * 60 + 600

    # 2. on_exhausted="ask" -> AWAITING_DECISION (Exit 10, 0 GPU held), then resume --gpu-override A100 -> DONE
    plan = parse_plan_dict(
        {
            "task": "stage1-ask",
            "cu_budget": 100.0,
            "max_gpu_hours": 10.0,
            "requires": {"bf16": True, "min_vram_gb": 40},
            "gpu": {
                "profiles": {
                    "train": {
                        "tiers": [
                            {"gpus": ["G4", "H100"], "from_min": 0},
                            {"gpus": ["A100"], "from_min": 45},
                        ],
                        "max_wait_min": 120,
                        "on_exhausted": "ask",
                    }
                }
            },
            "meta": {"gpu_decision": {"selected_option": "balanced", "reason": "best tradeoff"}},
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "gpu_profile": "train"}],
        }
    )

    class _TimeoutFirstAcquireOp(RichFakeOperator):
        def __init__(self) -> None:
            super().__init__(gpu_sequence=["A100"])
            self.fail_next = True

        def acquire(self, **kwargs: Any) -> dict[str, Any]:
            self.acquire_calls.append(kwargs)
            if self.fail_next:
                self.fail_next = False
                raise RunnerError(ErrorClass.WAIT_TIMEOUT, "wait timeout", exit_code=ExitCode.WAIT_TIMEOUT, retryable=True)
            return super().acquire(**kwargs)

    op = _TimeoutFirstAcquireOp()
    bridge = RichFakeBridge()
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
    with pytest.raises(RunnerError) as exc:
        orch.run(plan)
    assert exc.value.exit_code == ExitCode.WAIT_TIMEOUT
    assert op.acquire_calls[0]["unlock"] == {"A100": 45.0}
    assert op.acquire_calls[0]["max_wait"] == "120m"
    assert op.stopped_sessions == []  # No GPU held!

    sp = tmp_path / "runs" / "stage1-ask-aabbccddeeff" / "run_state.json"
    st = StateStore.load(sp)
    assert st.state == RunState.AWAITING_DECISION
    orig_plan_sha = st.data["plan_sha256"]

    # Resume with --gpu-override A100
    res = orch.run(plan, resume_state=st, gpu_override=["A100"])
    assert res["state"] == "DONE"
    st_after = StateStore.load(sp)
    assert st_after.data["plan_sha256"] == orig_plan_sha  # plan SHA unchanged!
    assert st_after.data["gpu_overrides"][0]["gpus"] == ["A100"]


# --- GPU Stage 2: hardware.py, numerics lock env & persistence, Exit 78 exclude without burning retries, run_id without GPU ---
def test_gpu_stage2_hardware_numerics_lock_exit78_and_run_id(tmp_path: Path) -> None:
    assert make_run_id("d20-base", "aabbccddeeff") == "d20-base-aabbccddeeff"
    assert resolve_gpu_spec("A100", "NVIDIA A100-SXM4-40GB").vram_gb == 40
    assert resolve_gpu_spec("A100", "NVIDIA A100-SXM4-80GB").vram_gb == 80

    req = RequiresSpec(bf16=True, min_vram_gb=40)
    assert filter_compatible_gpus(["T4", "L4", "A100", "G4", "H100"], requires=req) == ["A100", "G4", "H100"]
    assert filter_compatible_gpus(["A100", "G4", "H100"], numerics_lock={"precision": "fp8"}) == ["G4", "H100"]
    assert filter_compatible_gpus(["A100", "G4", "H100"], numerics_lock={"window_pattern": "SSSL"}) == ["H100"]

    plan = parse_plan_dict(
        {
            "task": "numlock",
            "gpu_priority": ["A100", "G4"],
            "cu_budget": 100.0,
            "max_gpu_hours": 10.0,
            "numerics": {"precision": "auto-pin", "window_pattern": "L", "allow_change": "never"},
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "max_retries": 0}],
        }
    )
    run_id = "numlock-aabbccddeeff"
    bridge = RichFakeBridge(
        existing_files={
            f"outputs/{run_id}/results/numerics.train.json": json.dumps(
                {"precision": "fp8", "window_pattern": "L", "device_bs": 16}
            )
        }
    )
    op = RichFakeOperator(
        gpu_sequence=["A100", "G4"],
        progress_script=[
            {"state": "exited", "exit_code": 78},  # A100 incompatible -> exclude without burning max_retries=0!
            {"state": "exited", "exit_code": 0},  # G4 succeeds!
        ],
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
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert res["run_id"] == run_id
    assert "MLR_NUMERICS_LOCK" in op.launched_jobs[0]["env"]
    # Second acquire excluded A100
    assert op.acquire_calls[1]["priority"] == ["G4"]
    st = StateStore.load(tmp_path / "runs" / "numlock-aabbccddeeff" / "run_state.json")
    assert "A100" in st.data["excluded_gpus"]
    assert st.data["numerics_lock"]["precision"] == "fp8"


# --- GPU Stage 3: Heterogeneous segment planned handover & `advise` CLI ---
def test_gpu_stage3_segment_planned_handover_and_advise_cli(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "hetero",
            "cu_budget": 120.0,
            "max_gpu_hours": 12.0,
            "gpu": {
                "profiles": {
                    "train": {"tiers": [{"gpus": ["G4"], "from_min": 0}], "max_wait_min": 120, "on_exhausted": "fail"},
                    "eval": {"tiers": [{"gpus": ["L4"], "from_min": 0}], "max_wait_min": 60, "on_exhausted": "fail"},
                }
            },
            "steps": [
                {"id": "train1", "kind": "train", "io": "overlap", "cmd": "python t1.py", "gpu_profile": "train"},
                {"id": "train2", "kind": "train", "io": "overlap", "cmd": "python t2.py", "gpu_profile": "train"},
                {"id": "eval1", "kind": "eval", "io": "quiet", "cmd": "python eval.py", "gpu_profile": "eval"},
            ],
        }
    )
    segs = plan.build_segments()
    assert len(segs) == 2
    assert [s.id for s in segs[0].steps] == ["train1", "train2"]
    assert [s.id for s in segs[1].steps] == ["eval1"]

    op = RichFakeOperator(gpu_sequence=["G4", "L4"])
    bridge = RichFakeBridge(existing_files={"ckpt/hetero-aabbccddeeff": "ckpt"})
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
    assert res["gpu_history"] == ["G4", "L4"]
    assert op.acquire_calls[0]["priority"] == ["G4"]
    assert op.acquire_calls[1]["priority"] == ["L4"]

    # Test `advise` command with historical ledger data
    plan_toml = tmp_path / "plan.toml"
    plan_toml.write_text(
        'task = "advise-demo"\n'
        'gpu_priority = ["G4", "A100"]\n'
        "cu_budget = 400\n"
        "max_gpu_hours = 36\n"
        "[requires]\nbf16 = true\nmin_vram_gb = 40\n"
        '[[steps]]\nid = "train"\nkind = "train"\nio = "overlap"\ntimeout_min = 1200\ncmd = "python train.py"\n',
        encoding="utf-8",
    )
    adv_state = tmp_path / "adv_state"
    hist_ledger = CULedger(adv_state / "runs" / "past-run" / "cu_ledger.jsonl", "past-run")
    hist_ledger.append("acquire_start", attempt=1, session="mlr-p-a1", ts="2026-12-01T00:00:00Z")
    hist_ledger.append("acquired", attempt=1, session="mlr-p-a1", gpu="G4", rate_per_hr=12.4, ts="2026-12-01T00:30:00Z")

    runner = CliRunner()
    cli_res = runner.invoke(app, ["advise", str(plan_toml), "--state-dir", str(adv_state), "--json"])
    assert cli_res.exit_code == 0, cli_res.stdout
    payload = json.loads(cli_res.stdout)
    assert payload["ok"] is True
    data = payload["data"]
    assert "T4" in data["excluded_by_constraints"] and "L4" in data["excluded_by_constraints"]
    assert len(data["options"]) >= 2
    assert any(o["recommended"] for o in data["options"])
    assert data["historical_stats"]["queue_wait_min"]["G4"]["p50_min"] == 30.0


# --- P1: skip-step sentinel, manual abort ledger settle, control_stall >5m, auto requirements without env_snapshot ---
def test_p1_skip_step_abort_ledger_control_stall_and_auto_requirements(tmp_path: Path) -> None:
    # 1. skip-step CLI writes sentinel, running step stops via STOP and is marked done so next step runs
    plan = parse_plan_dict(
        {
            "task": "p1combo",
            "gpu_priority": ["A100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "requirements_file": "requirements.txt",  # no env_snapshot -> auto-install!
            "steps": [
                {"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"},
                {"id": "eval", "kind": "eval", "io": "quiet", "cmd": "python eval.py"},
            ],
        }
    )
    run_key = "p1combo-aabbccddeeff"
    run_dir = tmp_path / "runs" / run_key
    clk = [0.0]

    class _SkipAndStallOp(RichFakeOperator):
        def __init__(self) -> None:
            super().__init__(gpu_sequence=["A100"])
            self.train_polls = 0

        def job_progress(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs["job"].startswith("train-"):
                self.train_polls += 1
                if self.train_polls == 1:
                    clk[0] += 360.0  # >300s single poll iteration -> triggers control_stall!
                    return {"state": "running"}
                # Write SKIP_STEP via CLI
                CliRunner().invoke(app, ["skip-step", run_key, "--step", "train", "--state-dir", str(tmp_path), "--json"])
                return {"state": "running"}
            return {"state": "exited", "exit_code": 0}

    op = _SkipAndStallOp()
    alerts: list[str] = []
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=lambda _: None,
        clock_fn=lambda: clk[0],
        status_callback=alerts.append,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    # Auto-installed requirements_file without env_snapshot
    assert any(j["job"] == "install-requirements" for j in op.launched_jobs)
    # eval ran after train was skipped
    assert any(j["job"].startswith("eval-") for j in op.launched_jobs)
    # control_stall alert recorded
    assert any("control_stall" in a for a in alerts)
    ledger_events = CULedger(run_dir / "cu_ledger.jsonl", run_key).read_events()
    assert any(e["event"] == "control_stall" for e in ledger_events)

    # 2. Manual CLI abort settles CU ledger
    ab_key = "absettle-aabbccddeeff"
    ab_sp = tmp_path / "ab" / "runs" / ab_key / "run_state.json"
    st = StateStore.create_initial(
        state_path=ab_sp,
        run_key=ab_key,
        task="absettle",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/ab",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["A100"],
        cu_budget=50.0,
        max_gpu_hours=5.0,
        step_ids=["s1"],
    )
    st.data["state"] = RunState.RUNNING.value
    st.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-absettle-a1",
            "gpu": "A100",
            "acquired_at": utc_now_iso(),
            "released_at": None,
            "end_reason": None,
            "cu_before": 100.0,
            "cu_after": None,
            "official_rate_per_hr": 9.56,
        }
    ]
    st.data["current"] = {"attempt": 1, "session": "mlr-absettle-a1", "gpu": "A100", "run_id": ab_key, "active_job": "s1-a1", "active_step": "s1"}
    st.save()
    ab_ledger = CULedger(ab_sp.parent / "cu_ledger.jsonl", ab_key)
    ab_ledger.append("acquired", attempt=1, session="mlr-absettle-a1", gpu="A100", balance=100.0, rate_per_hr=9.56)

    with patch("colab_ml_runner.cli.OperatorAdapter.job_kill", return_value={"killed": True}), \
         patch(
             "colab_ml_runner.cli.OperatorAdapter.stop",
             return_value={
                 "stopped": True,
                 "verified": True,
                 "usage_after": {"balance": 96.5, "rate_per_hr": 0.0, "active_assignments": 0},
             },
         ):
        ab_res = CliRunner().invoke(app, ["abort", ab_key, "--force", "--state-dir", str(tmp_path / "ab"), "--json"])
    assert ab_res.exit_code == 0, ab_res.stdout
    ab_payload = json.loads(ab_res.stdout)
    assert ab_payload["data"]["cu"]["consumed"] == 3.5
    evs = CULedger(ab_sp.parent / "cu_ledger.jsonl", ab_key).read_events()
    assert any(e["event"] == "settled" for e in evs)


# --- Opus #17 Review Regression Tests (CRITICAL 1/2, HIGH 3/4/5, MEDIUM) ---
def test_opus17_critical1_rclone_lsjson_pascalcase_recursive_and_parent_dest_vm(tmp_path: Path) -> None:
    # 1. BridgeAdapter.drive_ls passes --recursive by default
    seen_argv: list[list[str]] = []

    def _fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_argv.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True, "data": {"items": []}}), stderr="")

    ba = BridgeAdapter(runner=_fake_run)
    ba.drive_ls("ckpt/demo-aabbccddeeff")
    assert "--recursive" in seen_argv[0]

    # 2. Realistic rclone lsjson nested PascalCase output with IsDir, Size=-1, meta_*.json
    rclone_items = [
        {"Path": "base_checkpoints", "Name": "base_checkpoints", "Size": -1, "IsDir": True},
        {"Path": "base_checkpoints/d20", "Name": "d20", "Size": -1, "IsDir": True},
        {"Path": "base_checkpoints/d20/model_014000.pt", "Name": "model_014000.pt", "Size": 1000, "IsDir": False},
        {"Path": "base_checkpoints/d20/meta_014000.json", "Name": "meta_014000.json", "Size": 100, "IsDir": False},
        {"Path": "base_checkpoints/d20/model_014500.pt", "Name": "model_014500.pt", "Size": 2000, "IsDir": False},
        {"Path": "base_checkpoints/d20/meta_014500.json", "Name": "meta_014500.json", "Size": 200, "IsDir": False},
        {"Path": "base_checkpoints/d20/model_015000.pt", "Name": "model_015000.pt", "Size": 3000, "IsDir": False},
        {"Path": "base_checkpoints/d20/meta_015000.json", "Name": "meta_015000.json", "Size": 300, "IsDir": False},
        {"Path": "tokenizer", "Name": "tokenizer", "Size": -1, "IsDir": True},
        {"Path": "tokenizer/tokenizer.pkl", "Name": "tokenizer.pkl", "Size": 500, "IsDir": False},
    ]
    selected, total_bytes = _select_ckpt_entries(rclone_items, keep_latest=2)
    assert "tokenizer/tokenizer.pkl" in selected
    assert "base_checkpoints/d20/model_015000.pt" in selected
    assert "base_checkpoints/d20/meta_015000.json" in selected
    assert "base_checkpoints/d20/model_014500.pt" in selected
    assert "base_checkpoints/d20/meta_014500.json" in selected
    # Older step 14000 (both model AND meta!) must be excluded, and directories excluded
    assert "base_checkpoints/d20/model_014000.pt" not in selected
    assert "base_checkpoints/d20/meta_014000.json" not in selected
    assert "base_checkpoints" not in selected
    assert total_bytes == 6000

    # 3. End-to-end restore passes parent directory to bridge.pull (never file path!)
    plan = parse_plan_dict(
        {
            "task": "rclone-nested",
            "gpu_priority": ["H100", "A100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "resumable": True}],
        }
    )
    run_key = "rclone-nested-aabbccddeeff"
    ckpt_root = f"ckpt/{run_key}"

    class _RcloneBridge(RichFakeBridge):
        def drive_ls(self, remote_drive_rel: str, *, recursive: bool = True) -> dict[str, Any]:
            assert recursive is True
            return {"target": remote_drive_rel, "exists": True, "items": rclone_items}

    bridge = _RcloneBridge(existing_files={ckpt_root: "dir"})
    op = RichFakeOperator(
        gpu_sequence=["H100", "A100"],
        progress_script=[
            RunnerError(ErrorClass.NOT_FOUND, "404 gone", exit_code=ExitCode.NOT_FOUND),
            {"state": "exited", "exit_code": 0},
        ],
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
    res = orch.run(plan)
    assert res["state"] == "DONE"
    ckpt_pulls = [c[1] for c in bridge.calls if c[0] == "pull" and c[1]["src_drive_rel"].startswith(ckpt_root)]
    assert len(ckpt_pulls) == 5
    by_src = {p["src_drive_rel"]: p["dest_vm"] for p in ckpt_pulls}
    assert by_src[f"{ckpt_root}/base_checkpoints/d20/model_015000.pt"] == "/content/mlr/ckpt/base_checkpoints/d20"
    assert by_src[f"{ckpt_root}/tokenizer/tokenizer.pkl"] == "/content/mlr/ckpt/tokenizer"


def test_opus17_critical2_rotate_stops_watchers_before_single_push(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "rot-order",
            "gpu_priority": ["A100"],
            "cu_budget": 600.0,
            "max_gpu_hours": 48.0,
            "session_max_hours": 23.3,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "resumable": True}],
        }
    )
    clk = [0.0]

    class _RotOp(RichFakeOperator):
        def job_progress(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs["session"] == "mlr-rot-order-a1":
                clk[0] = 23.5 * 3600.0
                return {"state": "running"}
            return {"state": "exited", "exit_code": 0}

    bridge = RichFakeBridge(existing_files={"ckpt/rot-order-aabbccddeeff": "ckpt"})
    orch = RunOrchestrator(
        operator=_RotOp(gpu_sequence=["A100", "A100"]),  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=lambda _: None,
        clock_fn=lambda: clk[0],
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    # Verify watch_stop happened BEFORE ckpt push on session a1, and ckpt was pushed only once during rotation
    call_names = [c[0] for c in bridge.calls]
    first_stop_idx = call_names.index("watch_stop")
    ckpt_push_indices = [
        i for i, c in enumerate(bridge.calls) if c[0] == "push" and c[1].get("dest_drive_rel", "").startswith("ckpt/")
    ]
    assert ckpt_push_indices[0] > first_stop_idx
    assert len(ckpt_push_indices) == 2  # 1 for rotation on a1, 1 for final collect on a2


def test_opus17_high3_budget_enforced_during_control_stall_and_live_not_found(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "stall-bgt",
            "gpu_priority": ["A100"],
            "cu_budget": 10.0,
            "max_gpu_hours": 6.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    # 1. Persistent TRANSIENT past max_transient_s on live VM still trips 100% CU budget
    t_err = RunnerError(ErrorClass.TRANSIENT, "proxy 502", exit_code=ExitCode.TRANSIENT, retryable=True)
    clk = [0.0]

    def _sleep(s: float) -> None:
        clk[0] += max(s, 60.0)

    op = RichFakeOperator(
        gpu_sequence=["A100"],
        live_sessions=[{"name": "mlr-stall-bgt-a1"}],
        progress_script=[t_err] * 10,
        usage_script=[
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
            {"balance": 989.0, "rate_per_hr": 10.0, "active_assignments": 1},  # budget_check -> 11 CU >= 10 CU!
            {"balance": 989.0, "rate_per_hr": 0.0, "active_assignments": 0},  # settle
            {"balance": 989.0, "rate_per_hr": 0.0, "active_assignments": 0},  # settle
        ],
    )
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "stall",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        max_transient_s=50.0,
        sleep_fn=_sleep,
        clock_fn=lambda: clk[0],
    )
    res = orch.run(plan)
    assert res["state"] == "ABORTED"
    assert len(op.killed_jobs) == 1

    # 2. Live NOT_FOUND retry also enforces budget circuit-breaker
    nf_err = RunnerError(ErrorClass.NOT_FOUND, "transient 404", exit_code=ExitCode.NOT_FOUND)
    op2 = RichFakeOperator(
        gpu_sequence=["A100"],
        live_sessions=[{"name": "mlr-stall-bgt-a1"}],
        progress_script=[nf_err] * 5,
        usage_script=[
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 989.0, "rate_per_hr": 10.0, "active_assignments": 1},
            {"balance": 989.0, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 989.0, "rate_per_hr": 0.0, "active_assignments": 0},
        ],
    )
    orch2 = RunOrchestrator(
        operator=op2,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "nf",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=_sleep,
        clock_fn=lambda: clk[0],
    )
    res2 = orch2.run(plan)
    assert res2["state"] == "ABORTED"


def test_opus17_high4_cli_run_overrides_preserve_new_plan_fields(tmp_path: Path) -> None:
    plan_toml = tmp_path / "plan.toml"
    plan_toml.write_text(
        'task = "cli-pres"\n'
        'gpu_priority = ["G4", "A100"]\n'
        "cu_budget = 100\n"
        "max_gpu_hours = 10\n"
        "session_max_hours = 22.5\n"
        'ckpt_watch_mode = "copy"\n'
        'ckpt_watch_bwlimit = "10M"\n'
        "[requires]\nbf16 = true\nmin_vram_gb = 40\n"
        '[numerics]\nprecision = "bf16"\nwindow_pattern = "L"\n'
        '[meta.gpu_decision]\nselected_option = "balanced"\n'
        '[[steps]]\nid = "s1"\nkind = "train"\nio = "overlap"\ncmd = "echo hi"\n',
        encoding="utf-8",
    )
    captured_plans: list[Any] = []

    def _fake_run(self: Any, plan: Any, **kwargs: Any) -> dict[str, Any]:
        captured_plans.append(plan)
        return {"state": "DONE", "dry_run": True}

    with patch("colab_ml_runner.cli.RunOrchestrator.run", new=_fake_run):
        res = CliRunner().invoke(
            app,
            ["run", str(plan_toml), "--cu-budget", "250", "--dry-run", "--json"],
        )
    assert res.exit_code == 0, res.stdout
    p = captured_plans[0]
    assert p.cu_budget == 250.0
    assert p.session_max_hours == 22.5
    assert p.ckpt_watch_mode == "copy"
    assert p.ckpt_watch_bwlimit == "10M"
    assert p.requires is not None and p.requires.bf16 is True and p.requires.min_vram_gb == 40.0
    assert p.numerics is not None and p.numerics.precision == "bf16"
    assert p.gpu_decision == {"selected_option": "balanced"}


def test_opus17_high5_advise_cards_consistent_with_numerics_lock_and_rates(tmp_path: Path) -> None:
    # Plan without [requires]: bf16-locked cards must NOT include T4; G4 is cheapest per work unit, A100 ahead of L4
    plan = parse_plan_dict(
        {
            "task": "d20-like",
            "gpu_priority": ["H100", "G4", "A100"],
            "cu_budget": 500.0,
            "max_gpu_hours": 40.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "timeout_min": 2400, "cmd": "python train.py"}],
        }
    )
    advice = generate_advice(plan, state_root=tmp_path)
    by_id = {o["id"]: o for o in advice["options"]}
    assert by_id["economy"]["tiers"][0]["gpus"] == ["G4"]
    for card in advice["options"]:
        flat_gpus = [g for t in card["tiers"] for g in t["gpus"]]
        if card["numerics_lock"].get("precision") == "bf16":
            assert "T4" not in flat_gpus
        if card["numerics_lock"].get("precision") == "fp8":
            assert all(g in ("G4", "H100") for g in flat_gpus)
    bal_tier1 = by_id["balanced"]["tiers"][1]["gpus"]
    assert bal_tier1.index("A100") < bal_tier1.index("L4")


def test_opus17_medium_provision_retry_and_fractional_max_wait(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "prov-retry",
            "cu_budget": 50.0,
            "max_gpu_hours": 5.0,
            "gpu": {
                "profiles": {
                    "fast": {"tiers": [{"gpus": ["A100"], "from_min": 0}], "max_wait_min": 0.25, "on_exhausted": "fail"}
                }
            },
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi", "gpu_profile": "fast"}],
        }
    )

    class _FlakyVmInfoBridge(RichFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.vm_info_calls = 0

        def vm_info(self, session: str) -> dict[str, Any]:
            self.vm_info_calls += 1
            if self.vm_info_calls == 1:
                raise RunnerError(ErrorClass.TRANSIENT, "vm-info blip", exit_code=ExitCode.TRANSIENT, retryable=True)
            return super().vm_info(session)

    bridge = _FlakyVmInfoBridge()
    op = RichFakeOperator(gpu_sequence=["A100"])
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
    assert bridge.vm_info_calls == 2
    assert len(op.acquire_calls) == 1  # Did NOT teardown and re-acquire!
    assert op.acquire_calls[0]["max_wait"] == "15s"  # NOT "0m"!

