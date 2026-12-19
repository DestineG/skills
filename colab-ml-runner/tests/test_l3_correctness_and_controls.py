"""Comprehensive offline regression tests for L3 P0 correctness bugs, Backlog #1/#2/#3, and SKILL doc integrity."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from colab_ml_runner.adapters.operator import (
    ACQUIRE_SUBPROCESS_OVERHEAD_S,
    OPERATOR_NEW_SESSION_TIMEOUT_S,
    STOP_SUBPROCESS_TIMEOUT_S,
    OperatorAdapter,
)
from colab_ml_runner.cli import app
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.handoff import (
    HANDOFF_CLAIM_FILENAME,
    HARD_SESSION_ROTATION_CEILING_H,
    create_claim_exclusive,
    evaluate_handoff_eligibility,
    validate_source_for_claimant,
)
from colab_ml_runner.ledger import CULedger, _normalize_scope_path, discover_sibling_colab_configs
from colab_ml_runner.plan import load_plan, parse_plan_dict, validate_against_schema, write_plan_copy
from colab_ml_runner.runtime_overrides import (
    BUDGET_OVERRIDE_FILENAME,
    HANDOFF_OVERRIDE_FILENAME,
    HARD_ROTATION_CEILING_HOURS,
    apply_budget_override_if_present,
    submit_budget_override,
    submit_handoff_override,
)
from colab_ml_runner.stages import RunOrchestrator
from colab_ml_runner.state import RunState, StateStore, utc_now_iso
from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator, _make_clock
from test_session_handoff import (
    SHA1,
    SHA2,
    FakeGitForHandoff,
    HandoffFakeBridge,
    HandoffFakeOperator,
    _make_plan as _make_handoff_plan,
)

cli_runner = CliRunner()
REPO_ROOT = Path(__file__).resolve().parents[1]

_ISOLATED_MLR_ENV_VARS = (
    "COLAB_MLR_ACCOUNT_LOCK",
    "COLAB_MLR_ACCOUNT_LOCK_TIMEOUT",
    "COLAB_MLR_SIBLING_RECHECK",
    "COLAB_MLR_MIN_BALANCE",
    "COLAB_MLR_ACCOUNT_ID",
    "COLAB_MLR_STOP_TIMEOUT_S",
)


@pytest.fixture(autouse=True)
def _isolate_mlr_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear host-level COLAB_MLR_* overrides so ambient machine env vars never leak into tests."""
    for env_var in _ISOLATED_MLR_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)


def _sample_plan_text(task: str = "l3-demo", cu_budget: float = 60, max_gpu_hours: float = 6) -> str:
    return (
        f'task = "{task}"\n'
        'gpu_priority = ["H100", "G4", "A100"]\n'
        f"cu_budget = {cu_budget}\n"
        f"max_gpu_hours = {max_gpu_hours}\n"
        "\n"
        "[[steps]]\n"
        'id = "train"\n'
        'kind = "train"\n'
        'io = "overlap"\n'
        "resumable = true\n"
        "max_retries = 1\n"
        "timeout_min = 120\n"
        'cmd = "python train.py"\n'
    )


# ==============================================================================
# Bug 1: Windows CRLF plan corruption (CRCRLF) -> exact LF/CRLF byte + SHA256
# ==============================================================================


@pytest.mark.parametrize("newline_seq", [b"\n", b"\r\n"], ids=["LF", "CRLF"])
def test_bug1_lf_and_crlf_plan_preserve_exact_bytes_and_sha256_across_save_and_reload(
    tmp_path: Path, newline_seq: bytes
) -> None:
    raw_bytes = _sample_plan_text("crlf-test").encode("utf-8").replace(b"\n", newline_seq)
    src_plan = tmp_path / "plan.toml"
    src_plan.write_bytes(raw_bytes)
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()

    plan = load_plan(src_plan)
    assert plan.plan_sha256 == expected_sha
    assert plan.raw_toml_bytes() == raw_bytes

    # 1. Direct write_plan_copy preserves exact bytes (no CRCRLF, no LF->CRLF mutation)
    copied = tmp_path / "copied_plan.toml"
    write_plan_copy(plan, copied)
    copied_bytes = copied.read_bytes()
    assert b"\r\r\n" not in copied_bytes
    assert copied_bytes == raw_bytes
    reloaded = load_plan(copied)
    assert reloaded.plan_sha256 == expected_sha
    assert reloaded.raw_toml_bytes() == raw_bytes

    # 2. Full Stage 0 save into runs/<run_key>/plan.toml preserves exact bytes & reloads cleanly
    op = RichFakeOperator(gpu_sequence=["H100"])
    bridge = RichFakeBridge()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "state",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"

    saved_plan_path = tmp_path / "state" / "runs" / res["run_key"] / "plan.toml"
    saved_bytes = saved_plan_path.read_bytes()
    assert b"\r\r\n" not in saved_bytes
    assert saved_bytes == raw_bytes
    reloaded_stage0 = load_plan(saved_plan_path)
    assert reloaded_stage0.plan_sha256 == expected_sha
    assert reloaded_stage0.task == "crlf-test"


def test_bug1_cli_init_plan_roundtrips_without_crcrlf_on_windows(tmp_path: Path) -> None:
    plan_file = tmp_path / "init_plan.toml"
    r_init = cli_runner.invoke(app, ["init", "--task", "win-init", "--out", str(plan_file), "--json"])
    assert r_init.exit_code == 0, r_init.stdout
    raw_init = plan_file.read_bytes()
    assert b"\r\r\n" not in raw_init
    p1 = load_plan(plan_file)

    # Also force CRLF (simulating Windows editor save) and ensure copy + reload never produces CRCRLF
    crlf_file = tmp_path / "win_crlf.toml"
    crlf_bytes = raw_init.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    crlf_file.write_bytes(crlf_bytes)
    p_crlf = load_plan(crlf_file)
    dest = tmp_path / "runs" / "win-init-1234567890ab" / "plan.toml"
    write_plan_copy(p_crlf, dest)
    assert dest.read_bytes() == crlf_bytes
    assert load_plan(dest).plan_sha256 == p_crlf.plan_sha256
    assert p1.task == "win-init"


# ==============================================================================
# Bug 2: `resume` preserves launch-time CLI overrides & 95% soft-stop
# ==============================================================================


def test_bug2_resume_restores_launch_overrides_and_enforces_95pct_soft_stop(tmp_path: Path) -> None:
    plan_file = tmp_path / "plan.toml"
    plan_bytes = _sample_plan_text("ov-exp", cu_budget=60, max_gpu_hours=6).encode("utf-8")
    plan_file.write_bytes(plan_bytes)
    orig_sha = hashlib.sha256(plan_bytes).hexdigest()
    state_root = tmp_path / "state"

    # Phase 1: Launch via CLI with overrides (15 CU, 2h, handoff 8m, hold 7m, gpu L4,T4) and interrupt right after PROVISIONING
    class _InterruptAtRunning(RuntimeError):
        pass

    op1 = RichFakeOperator(
        gpu_sequence=["L4"],
        live_sessions=[{"name": "mlr-ov-exp-a1"}],
        usage_script=[
            {"balance": 500.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
            {"balance": 500.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
        ],
    )
    # Override acquire usage_after to start at 500 CU
    orig_acq = op1.acquire

    def _acq1(**kw: Any) -> dict[str, Any]:
        d = orig_acq(**kw)
        d["usage_before"] = {"balance": 500.0, "rate_per_hr": 0.0, "active_assignments": 0}
        d["usage_after"] = {"balance": 500.0, "rate_per_hr": 3.0, "active_assignments": 1}
        return d

    op1.acquire = _acq1  # type: ignore[assignment]

    def _stop_at_running(stage: str) -> None:
        if stage == "RUNNING":
            raise _InterruptAtRunning("simulated crash before step")

    orig_init = RunOrchestrator.__init__

    def _patched_init_1(self: RunOrchestrator, **kwargs: Any) -> None:
        kwargs["poll_interval_s"] = 0.0
        kwargs["settle_poll_s"] = 0.0
        kwargs["settle_min_stable_s"] = 0.0
        kwargs["fault_hook"] = _stop_at_running
        orig_init(self, **kwargs)

    with (
        patch.object(RunOrchestrator, "__init__", _patched_init_1),
        patch("colab_ml_runner.cli.OperatorAdapter", return_value=op1),
        patch("colab_ml_runner.cli.BridgeAdapter", return_value=RichFakeBridge()),
        patch("colab_ml_runner.cli.GitAdapter", return_value=MockGit()),
    ):
        r1 = cli_runner.invoke(
            app,
            [
                "run",
                str(plan_file),
                "--cu-budget",
                "15",
                "--max-gpu-hours",
                "2",
                "--on-done",
                "handoff",
                "--handoff-window",
                "8m",
                "--on-step-fail",
                "hold",
                "--hold-timeout-min",
                "7",
                "--gpu-priority",
                "L4,T4",
                "--state-dir",
                str(state_root),
                "--json",
            ],
        )
    assert r1.exit_code != 0  # interrupted cleanly

    run_key = "ov-exp-aabbccddeeff"
    sp = state_root / "runs" / run_key / "run_state.json"
    st1 = StateStore.load(sp)
    assert st1.data["plan_sha256"] == orig_sha
    assert (state_root / "runs" / run_key / "plan.toml").read_bytes() == plan_bytes
    assert st1.data["config"]["cu_budget"] == 15.0
    assert st1.data["config"]["max_gpu_hours"] == 2.0
    assert st1.data["config"]["on_done"] == "handoff"
    assert st1.data["config"]["handoff_timeout_min"] == 8.0
    assert st1.data["config"]["on_step_fail"] == "hold"
    assert st1.data["config"]["hold_timeout_min"] == 7.0
    assert st1.data["config"]["gpu_priority"] == ["L4", "T4"]
    assert st1.data["config"]["launch_overrides"]["cu_budget"] == 15.0

    # Reset state to RUNNING (simulating unclean crash where session stayed alive) so resume reattaches & runs step
    st1.data["state"] = RunState.RUNNING.value
    st1.data["teardown"]["done"] = False
    st1.release_lock(save=True)

    # Phase 2: Resume via CLI WITHOUT passing any override flags -> MUST restore cu_budget=15 and trip 95% soft-stop at 14.3 CU!
    captured_plans: list[Any] = []
    op2 = RichFakeOperator(
        gpu_sequence=["L4"],
        live_sessions=[{"name": "mlr-ov-exp-a1"}],
        progress_script=[{"state": "running"}, {"state": "exited", "exit_code": 75}],
        usage_script=[
            # 500.0 -> 485.6 = 14.4 CU consumed -> 14.4 / 15.0 = 96% (>= 95% soft_stop, whereas 14.4/60 = 24% would NOT trip!)
            {"balance": 485.6, "rate_per_hr": 3.0, "active_assignments": 1},
            {"balance": 485.6, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 485.6, "rate_per_hr": 0.0, "active_assignments": 0},
        ],
    )
    orig_run = RunOrchestrator.run

    def _spy_run(self: RunOrchestrator, plan: Any, **kwargs: Any) -> dict[str, Any]:
        captured_plans.append(plan)
        return orig_run(self, plan, **kwargs)

    def _patched_init_2(self: RunOrchestrator, **kwargs: Any) -> None:
        kwargs["poll_interval_s"] = 0.0
        kwargs["settle_poll_s"] = 0.0
        kwargs["settle_min_stable_s"] = 0.0
        orig_init(self, **kwargs)

    with (
        patch.object(RunOrchestrator, "__init__", _patched_init_2),
        patch.object(RunOrchestrator, "run", _spy_run),
        patch("colab_ml_runner.cli.OperatorAdapter", return_value=op2),
        patch("colab_ml_runner.cli.BridgeAdapter", return_value=RichFakeBridge()),
        patch("colab_ml_runner.cli.GitAdapter", return_value=MockGit()),
    ):
        r2 = cli_runner.invoke(
            app,
            ["resume", run_key, "--state-dir", str(state_root), "--json"],
        )
    assert r2.exit_code == 0, r2.stdout
    p2 = json.loads(r2.stdout)["data"]
    assert p2["state"] == "ABORTED"  # 95% soft-stop tripped on restored 15 CU budget!
    resumed_plan = captured_plans[0]
    assert resumed_plan.cu_budget == 15.0
    assert resumed_plan.max_gpu_hours == 2.0
    assert resumed_plan.on_done == "handoff"
    assert resumed_plan.handoff_timeout_min == 8.0
    assert resumed_plan.on_step_fail == "hold"
    assert resumed_plan.hold_timeout_min == 7.0
    assert resumed_plan.gpu_priority == ("L4", "T4")
    assert resumed_plan.plan_sha256 == orig_sha

    st2 = StateStore.load(sp)
    assert st2.data["cu"]["tripped"] is True
    assert st2.data["cu"]["trip_reason"] == "cu_budget_soft"
    assert st2.data["plan_sha256"] == orig_sha
    assert (state_root / "runs" / run_key / "plan.toml").read_bytes() == plan_bytes


def test_bug2_resume_allows_explicit_cli_override_without_mutating_plan_sha(tmp_path: Path) -> None:
    plan_file = tmp_path / "plan.toml"
    plan_bytes = _sample_plan_text("res-cli-ov", cu_budget=60, max_gpu_hours=6).encode("utf-8")
    plan_file.write_bytes(plan_bytes)
    orig_sha = hashlib.sha256(plan_bytes).hexdigest()
    state_root = tmp_path / "state"
    run_key = "res-cli-ov-aabbccddeeff"
    rdir = state_root / "runs" / run_key
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "plan.toml").write_bytes(plan_bytes)

    st = StateStore.create_initial(
        state_path=rdir / "run_state.json",
        run_key=run_key,
        task="res-cli-ov",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/res-cli-ov",
        dirty=False,
        patch_sha256=None,
        plan_sha256=orig_sha,
        gpu_priority=["L4"],
        cu_budget=15.0,
        max_gpu_hours=2.0,
        step_ids=["train"],
    )
    st.data["config"]["on_done"] = "handoff"
    st.data["config"]["handoff_timeout_min"] = 8.0
    st.data["stage0"]["status"] = "done"
    st.data["stage0"]["code_snapshot"] = {"drive_path": f"runs/{run_key}/code/code-aabbccddeeff.tar", "sha256": "d" * 64}
    st.transition(RunState.PREFLIGHT, note="pre")
    st.transition(RunState.ACQUIRING, note="acq")
    st.transition(RunState.AWAITING_DECISION, note="wait")
    st.release_lock(save=True)

    captured_plans: list[Any] = []
    orig_init = RunOrchestrator.__init__
    orig_run = RunOrchestrator.run

    def _patched_init(self: RunOrchestrator, **kwargs: Any) -> None:
        kwargs["poll_interval_s"] = 0.0
        kwargs["settle_poll_s"] = 0.0
        kwargs["settle_min_stable_s"] = 0.0
        orig_init(self, **kwargs)

    def _spy_run(self: RunOrchestrator, plan: Any, **kwargs: Any) -> dict[str, Any]:
        captured_plans.append(plan)
        return orig_run(self, plan, **kwargs)

    with (
        patch.object(RunOrchestrator, "__init__", _patched_init),
        patch.object(RunOrchestrator, "run", _spy_run),
        patch("colab_ml_runner.cli.OperatorAdapter", return_value=RichFakeOperator(gpu_sequence=["A100"])),
        patch("colab_ml_runner.cli.BridgeAdapter", return_value=RichFakeBridge()),
        patch("colab_ml_runner.cli.GitAdapter", return_value=MockGit()),
    ):
        r = cli_runner.invoke(
            app,
            [
                "resume",
                run_key,
                "--cu-budget",
                "25",
                "--max-gpu-hours",
                "4",
                "--on-done",
                "teardown",
                "--state-dir",
                str(state_root),
                "--json",
            ],
        )
    assert r.exit_code == 0, r.stdout
    assert captured_plans[0].cu_budget == 25.0
    assert captured_plans[0].max_gpu_hours == 4.0
    assert captured_plans[0].on_done == "teardown"
    assert captured_plans[0].plan_sha256 == orig_sha
    st_after = StateStore.load(rdir / "run_state.json")
    assert st_after.data["config"]["cu_budget"] == 25.0
    assert st_after.data["cu"]["budget"] == 25.0
    assert st_after.data["plan_sha256"] == orig_sha


# ==============================================================================
# Bug 3: `--dry-run` isolation (no blocking state, 0 real orphan VM cleanups)
# ==============================================================================


def test_bug3_dry_run_does_not_pollute_state_or_trigger_orphan_cleanup(tmp_path: Path) -> None:
    plan_file = tmp_path / "plan.toml"
    plan_file.write_bytes(_sample_plan_text("dry-iso").encode("utf-8"))
    plan = load_plan(plan_file)
    state_root = tmp_path / "state"
    run_key = "dry-iso-aabbccddeeff"

    pushed: list[str] = []

    class _SpyGit(MockGit):
        def push_exp_branch(self, branch: str) -> None:
            pushed.append(branch)

    op = RichFakeOperator(
        gpu_sequence=["H100"],
        live_sessions=[{"name": "mlr-other-live-a1", "gpu": "A100", "orphan": False}],
    )
    bridge = RichFakeBridge()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=_SpyGit(),  # type: ignore[arg-type]
        state_root=state_root,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )

    # 1. Dry-run MUST NOT call stop_orphans, MUST NOT push branch, MUST NOT create runs/<run_key>
    dry_res = orch.run(plan, dry_run=True, push_branch=True)
    assert dry_res["dry_run"] is True
    assert dry_res["state"] == "PREFLIGHT"
    assert dry_res["orphan_cleanup_skipped"] is True
    assert op.orphan_stop_calls == []
    assert pushed == []
    assert not (state_root / "runs" / run_key).exists()

    # 2. Subsequent real run on the exact same plan + state_root MUST succeed (no Exit 8 GUARDRAIL!)
    real_res = orch.run(plan, dry_run=False)
    assert real_res["state"] == "DONE"
    assert len(op.orphan_stop_calls) == 2  # real run sweeps mlr- and prep-

    # 3. Running --dry-run AFTER a terminal run MUST NOT archive/rename the terminal run directory
    run_dir = state_root / "runs" / run_key
    assert run_dir.is_dir()
    op.orphan_stop_calls.clear()
    dry_res2 = orch.run(plan, dry_run=True)
    assert dry_res2["dry_run"] is True
    assert op.orphan_stop_calls == []
    assert run_dir.is_dir()
    assert list((state_root / "runs").glob(f"{run_key}.archived-*")) == []


# ==============================================================================
# Backlog #2: Sibling `--colab-config` forwarding to `colab-operator acquire`
# ==============================================================================


def test_backlog2_operator_adapter_forwards_sibling_config_and_lock_flags(tmp_path: Path) -> None:
    captured: list[list[str]] = []

    def _fake_run(argv: list[str], **kwargs: Any) -> Any:
        captured.append(list(argv))
        payload = {"ok": True, "cmd": "acquire", "data": {"session": "mlr-x-a1", "gpu": "G4"}, "duration_s": 0.01}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    op_dir = tmp_path / "colab-operator"
    cfg_dir = tmp_path / "cfg"
    own_cfg = str(cfg_dir / "track_a.json")
    sib_b = str(cfg_dir / "track_b.json")
    sib_c = str(cfg_dir / "track_c.json")
    sib_dir = str(cfg_dir / "dir")
    acct_lock = str(tmp_path / "locks" / "acct.lock")

    op = OperatorAdapter(
        project_dir=op_dir,
        colab_config=own_cfg,
        runner=_fake_run,
    )
    op.acquire(
        session="mlr-x-a1",
        priority=["G4"],
        sibling_configs=[sib_b, sib_c],
        sibling_config_dir=sib_dir,
        sibling_recheck="5s",
        account_lock=acct_lock,
        account_lock_timeout="12m",
    )
    argv = captured[0]
    sib_pairs = [(argv[i], argv[i + 1]) for i in range(len(argv) - 1) if argv[i] == "--sibling-config"]
    assert sib_pairs == [
        ("--sibling-config", sib_b),
        ("--sibling-config", sib_c),
    ]
    assert "--sibling-config-dir" in argv and sib_dir in argv
    assert "--sibling-recheck" in argv and "5s" in argv
    assert "--account-lock" in argv and acct_lock in argv
    assert "--account-lock-timeout" in argv and "12m" in argv


def test_backlog2_orchestrator_discovers_and_forwards_same_account_sibling_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state"
    own_cfg = str(tmp_path / "track_a.json")
    sib1_cfg = str(tmp_path / "track_b.json")
    sib2_cfg = str(tmp_path / "track_c.json")
    other_acct_cfg = str(tmp_path / "other_account.json")
    done_cfg = str(tmp_path / "done_track.json")
    stale_cfg = str(tmp_path / "stale_track.json")

    def _seed_sibling(
        rk: str,
        st_val: RunState,
        cfg_path: str,
        *,
        acct_id: str | None = None,
        hb_age_s: float = 10.0,
    ) -> None:
        rdir = state_root / "runs" / rk
        st = StateStore.create_initial(
            state_path=rdir / "run_state.json",
            run_key=rk,
            task=rk.split("-")[0],
            commit_sha="1" * 40,
            commit_short="111111111111",
            branch="exp/sib",
            dirty=False,
            patch_sha256=None,
            plan_sha256="a" * 64,
            gpu_priority=["G4"],
            cu_budget=20.0,
            max_gpu_hours=2.0,
            step_ids=["train"],
            colab_config=cfg_path,
            account_id=acct_id,
        )
        st.data["state"] = st_val.value
        st.data["current"] = {"attempt": 1, "session": f"mlr-{rk}-a1", "gpu": "G4", "run_id": f"{rk}-r1"}
        hb_ts = (datetime.now(timezone.utc) - timedelta(seconds=hb_age_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        st.data["lock"]["heartbeat_at"] = hb_ts
        st.save()

    monkeypatch.setenv("COLAB_MLR_ACCOUNT_ID", "acct_main")
    _seed_sibling("sib-b-111111111111", RunState.RUNNING, sib1_cfg, acct_id="acct_main")
    _seed_sibling("sib-c-222222222222", RunState.ACQUIRING, sib2_cfg, acct_id="acct_main")
    _seed_sibling("sib-dup-333333333333", RunState.RUNNING, sib1_cfg, acct_id="acct_main")  # duplicate path
    _seed_sibling("sib-other-444444444444", RunState.RUNNING, other_acct_cfg, acct_id="acct_other")
    _seed_sibling("sib-done-555555555555", RunState.DONE, done_cfg, acct_id="acct_main")
    _seed_sibling("sib-stale-666666666666", RunState.RUNNING, stale_cfg, acct_id="acct_main", hb_age_s=900.0)
    _seed_sibling("sib-own-777777777777", RunState.RUNNING, own_cfg, acct_id="acct_main")  # same as own config

    found = discover_sibling_colab_configs(
        state_root,
        current_run_key="main-aabbccddeeff",
        colab_config=own_cfg,
        account_id="acct_main",
    )
    assert len(found) == 2
    assert {Path(p).name for p in found} == {"track_b.json", "track_c.json"}

    # Full orchestrator run forwards sibling_configs & account_lock to operator.acquire()
    op = RichFakeOperator(gpu_sequence=["G4"])
    op.colab_config = own_cfg  # type: ignore[attr-defined]
    bridge = RichFakeBridge()
    plan = parse_plan_dict(
        {
            "task": "main",
            "gpu_priority": ["G4"],
            "cu_budget": 20.0,
            "max_gpu_hours": 2.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=state_root,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert len(op.acquire_calls) == 1
    acq_kw = op.acquire_calls[0]
    assert {Path(p).name for p in acq_kw["sibling_configs"]} == {"track_b.json", "track_c.json"}
    assert "acct_main" in str(acq_kw["account_lock"])


# ==============================================================================
# Backlog #3: Runtime `extend` (`BUDGET_OVERRIDE.json`) + hard guardrails
# ==============================================================================


def test_backlog3_extend_at_90pct_avoids_false_soft_stop_and_logs_audit(tmp_path: Path) -> None:
    plan_file = tmp_path / "plan.toml"
    plan_bytes = _sample_plan_text("ext-live", cu_budget=20, max_gpu_hours=2).encode("utf-8")
    plan_file.write_bytes(plan_bytes)
    orig_sha = hashlib.sha256(plan_bytes).hexdigest()
    plan = load_plan(plan_file)
    state_root = tmp_path / "state"
    run_key = "ext-live-aabbccddeeff"

    # Scripted usage:
    # Poll 1: 500 -> 482.0 (18.0 CU = 90% of 20 CU, OK -> hook invokes `extend --cu-budget 40 --max-gpu-hours 6 --step-timeout-min 240`)
    # Poll 2: 500 -> 475.0 (25.0 CU = 62.5% of 40 CU! Would have been 125% hard_abort under old 20 CU!)
    # Poll 3: step finishes cleanly -> DONE!
    class _ExtendTestOperator(RichFakeOperator):
        def __init__(self) -> None:
            super().__init__(
                gpu_sequence=["G4"],
                progress_script=[
                    {"state": "running"},
                    {"state": "running"},
                    {"state": "exited", "exit_code": 0},
                ],
                usage_script=[
                    {"balance": 500.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
                    {"balance": 500.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
                    {"balance": 482.0, "rate_per_hr": 10.0, "active_assignments": 1},  # tick 1: 18 CU (90%)
                    {"balance": 475.0, "rate_per_hr": 10.0, "active_assignments": 1},  # tick 2: 25 CU (62.5% of 40)
                    {"balance": 474.0, "rate_per_hr": 0.0, "active_assignments": 0},  # settle 1
                    {"balance": 474.0, "rate_per_hr": 0.0, "active_assignments": 0},  # settle 2
                ],
            )
            self._progress_calls = 0

        def acquire(self, **kwargs: Any) -> dict[str, Any]:
            d = super().acquire(**kwargs)
            d["usage_before"] = {"balance": 500.0, "rate_per_hr": 0.0, "active_assignments": 0}
            d["usage_after"] = {"balance": 500.0, "rate_per_hr": 10.0, "active_assignments": 1}
            return d

        def job_progress(self, **kwargs: Any) -> dict[str, Any]:
            self._progress_calls += 1
            if self._progress_calls == 2:
                # Right after tick 1 hit 90% (18/20 CU), user calls CLI `extend`!
                r_ext = cli_runner.invoke(
                    app,
                    [
                        "extend",
                        run_key,
                        "--cu-budget",
                        "40",
                        "--max-gpu-hours",
                        "6",
                        "--step-timeout-min",
                        "240",
                        "--reason",
                        "converging nicely at 90% budget",
                        "--state-dir",
                        str(state_root),
                        "--json",
                    ],
                )
                assert r_ext.exit_code == 0, r_ext.stdout
                ext_data = json.loads(r_ext.stdout)["data"]
                assert ext_data["cu_budget"] == 40.0
                assert ext_data["plan_sha256"] == orig_sha
            return super().job_progress(**kwargs)

    op = _ExtendTestOperator()
    bridge = RichFakeBridge()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=state_root,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"  # Did NOT false-trip at 25 CU!

    rdir = state_root / "runs" / run_key
    assert not (rdir / BUDGET_OVERRIDE_FILENAME).exists()  # claimed & consumed atomically
    assert (rdir / "plan.toml").read_bytes() == plan_bytes  # plan.toml untouched

    st = StateStore.load(rdir / "run_state.json")
    validate_against_schema(st.data, "run_state.schema.json")
    assert st.data["plan_sha256"] == orig_sha
    assert st.data["config"]["cu_budget"] == 40.0
    assert st.data["config"]["max_gpu_hours"] == 6.0
    assert st.data["config"]["step_timeout_overrides"]["train"] == 240.0
    assert st.data["cu"]["budget"] == 40.0
    assert st.data["cu"]["tripped"] is False
    assert len(st.data["budget_overrides"]) == 1
    ov = st.data["budget_overrides"][0]
    assert ov["reason"] == "converging nicely at 90% budget"
    assert ov["changes"]["cu_budget"] == {"from": 20.0, "to": 40.0}
    assert ov["changes"]["max_gpu_hours"] == {"from": 2.0, "to": 6.0}
    assert ov["changes"]["step_timeout_min"]["train"] == {"from": 120.0, "to": 240.0}

    ledger_events = CULedger(rdir / "cu_ledger.jsonl", run_key).read_events()
    ov_events = [e for e in ledger_events if e["event"] == "budget_override"]
    assert len(ov_events) == 1
    validate_against_schema(ov_events[0], "cu_ledger.schema.json")
    assert "cu_budget 20->40" in ov_events[0]["note"]


def test_backlog3_extend_enforces_raise_only_default_force_and_hard_guardrails(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    run_key = "ext-guard-aabbccddeeff"
    rdir = state_root / "runs" / run_key
    rdir.mkdir(parents=True, exist_ok=True)
    plan_bytes = _sample_plan_text("ext-guard", cu_budget=20, max_gpu_hours=4).encode("utf-8")
    (rdir / "plan.toml").write_bytes(plan_bytes)
    orig_sha = hashlib.sha256(plan_bytes).hexdigest()

    st = StateStore.create_initial(
        state_path=rdir / "run_state.json",
        run_key=run_key,
        task="ext-guard",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/ext-guard",
        dirty=False,
        patch_sha256=None,
        plan_sha256=orig_sha,
        gpu_priority=["G4"],
        cu_budget=20.0,
        max_gpu_hours=4.0,
        step_ids=["train"],
        min_account_balance=50.0,
    )
    st.data["state"] = RunState.RUNNING.value
    st.data["current"] = {"attempt": 1, "session": "mlr-ext-guard-a1", "gpu": "G4", "run_id": f"{run_key}-r1", "active_step": "train"}
    st.data["cu"]["last_balance"] = 100.0
    st.data["cu"]["consumed_own_est"] = 10.0
    st.save()

    # 1. Lowering without --force -> GUARDRAIL (exit 8)
    with pytest.raises(RunnerError) as e_low:
        submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=15.0)
    assert e_low.value.exit_code == ExitCode.GUARDRAIL

    # 2. Lowering WITH --force -> allowed
    ok_low = submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=15.0, force=True, reason="tighten")
    assert ok_low["cu_budget"] == 15.0
    (rdir / BUDGET_OVERRIDE_FILENAME).unlink()

    # 3. Hard guardrail: exceeding min_account_balance headroom (balance=100, floor=50, consumed=10 -> max safe=60)
    #    MUST fail even with --force!
    with pytest.raises(RunnerError) as e_bal:
        submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=65.0, force=True)
    assert e_bal.value.exit_code == ExitCode.GUARDRAIL
    assert "min_account_balance" in e_bal.value.message

    # 4. Hard guardrail: max_gpu_hours > 23.3h ceiling MUST fail even with --force!
    with pytest.raises(RunnerError) as e_rot:
        submit_budget_override(run_key=run_key, state_root=state_root, max_gpu_hours=24.0, force=True)
    assert e_rot.value.exit_code == ExitCode.GUARDRAIL
    assert "23.3" in e_rot.value.message

    # 5. Hard guardrail: step_timeout_min > 23.3h (1398m) MUST fail even with --force!
    with pytest.raises(RunnerError) as e_st:
        submit_budget_override(run_key=run_key, state_root=state_root, step_timeout_min=1500, force=True)
    assert e_st.value.exit_code == ExitCode.GUARDRAIL

    # 6. Valid raise within balance (60 CU) & rotation ceiling (23.3h) -> succeeds
    ok_raise = submit_budget_override(
        run_key=run_key, state_root=state_root, cu_budget=55.0, max_gpu_hours=23.3, step_timeout_min=600
    )
    assert ok_raise["cu_budget"] == 55.0
    assert ok_raise["max_gpu_hours"] == 23.3
    assert ok_raise["step_timeout_min"] == 600.0
    assert (rdir / "plan.toml").read_bytes() == plan_bytes

    # 7. Terminal run refused with Exit 8
    st.data["state"] = RunState.DONE.value
    st.save()
    with pytest.raises(RunnerError) as e_term:
        submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=60.0)
    assert e_term.value.exit_code == ExitCode.GUARDRAIL


# ==============================================================================
# Backlog #1: Runtime `set-handoff` (`HANDOFF_OVERRIDE.json`)
# ==============================================================================


def test_backlog1_set_handoff_validation_15m_cap_and_cancel_removal(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    run_key = "sh-val-aabbccddeeff"
    rdir = state_root / "runs" / run_key
    st = StateStore.create_initial(
        state_path=rdir / "run_state.json",
        run_key=run_key,
        task="sh-val",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/sh-val",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["G4"],
        cu_budget=20.0,
        max_gpu_hours=2.0,
        step_ids=["train"],
    )
    st.data["state"] = RunState.RUNNING.value
    st.data["config"]["on_done"] = "teardown"
    st.save()

    # >15m cap rejected via CLI (exit 2 USAGE)
    r_cap = cli_runner.invoke(
        app, ["set-handoff", run_key, "--window", "16m", "--state-dir", str(state_root), "--json"]
    )
    assert r_cap.exit_code == int(ExitCode.USAGE)

    # Combining --window and --cancel rejected (exit 2 USAGE)
    r_both = cli_runner.invoke(
        app, ["set-handoff", run_key, "--window", "10m", "--cancel", "--state-dir", str(state_root), "--json"]
    )
    assert r_both.exit_code == int(ExitCode.USAGE)

    # Enable 10m -> writes HANDOFF_OVERRIDE.json
    r_en = cli_runner.invoke(
        app, ["set-handoff", run_key, "--window", "10m", "--reason", "chain-eval", "--state-dir", str(state_root), "--json"]
    )
    assert r_en.exit_code == 0, r_en.stdout
    assert (rdir / HANDOFF_OVERRIDE_FILENAME).is_file()
    ov_json = json.loads((rdir / HANDOFF_OVERRIDE_FILENAME).read_text(encoding="utf-8"))
    assert ov_json["action"] == "enable" and ov_json["window_min"] == 10.0

    # Cancel writes explicit cancel marker (eliminates enable-vs-cancel race during COLLECTING -> HANDOFF_WAIT)
    r_can = cli_runner.invoke(
        app, ["set-handoff", run_key, "--cancel", "--state-dir", str(state_root), "--json"]
    )
    assert r_can.exit_code == 0, r_can.stdout
    can_data = json.loads(r_can.stdout)["data"]
    assert can_data["action"] == "cancelled"
    assert can_data["cancel_marker_written"] is True
    can_json = json.loads((rdir / HANDOFF_OVERRIDE_FILENAME).read_text(encoding="utf-8"))
    assert can_json["action"] == "cancel" and can_json["on_done"] == "teardown"


def test_backlog1_set_handoff_switches_teardown_run_into_handoff_wait_and_completes_takeover(tmp_path: Path) -> None:
    """Running `on_done='teardown'` run receives `set-handoff --window 10m`, enters HANDOFF_WAIT, and hands off VM to Run 2."""
    op1 = HandoffFakeOperator(gpu_sequence=["G4"])
    bridge1 = HandoffFakeBridge()
    # Run 1 starts with default on_done="teardown"!
    plan1 = _make_handoff_plan("ho-rt1", gpus=["G4"], on_done="teardown", env_snapshot=None)
    rk1 = f"ho-rt1-{SHA1[:12]}"
    in_handoff_wait = threading.Event()
    res1_box: list[dict[str, Any]] = []
    err1_box: list[BaseException] = []

    def _fault1(stage: str) -> None:
        if stage == "RUNNING":
            # Mid-run: switch on_done="teardown" -> interactive HANDOFF_WAIT via `set-handoff`!
            submit_handoff_override(run_key=rk1, state_root=tmp_path, window="10m", reason="pilot passed")
        elif stage == "HANDOFF_WAIT":
            in_handoff_wait.set()

    orch1 = RunOrchestrator(
        operator=op1,  # type: ignore[arg-type]
        bridge=bridge1,  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.02,
        handoff_armed_timeout_s=5.0,
        fault_hook=_fault1,
    )

    def _run1() -> None:
        try:
            res1_box.append(orch1.run(plan1))
        except BaseException as exc:
            err1_box.append(exc)
            in_handoff_wait.set()

    t1 = threading.Thread(target=_run1, daemon=True)
    t1.start()
    assert in_handoff_wait.wait(timeout=5.0), f"Run 1 never entered HANDOFF_WAIT (err={err1_box})"
    assert not err1_box, f"Run 1 raised early: {err1_box}"

    # Run 2 chains onto Run 1's live warm VM!
    op2 = HandoffFakeOperator(gpu_sequence=["G4"])
    bridge2 = HandoffFakeBridge()
    plan2 = _make_handoff_plan("ho-rt2", gpus=["G4"], on_done="teardown", env_snapshot=None)
    orch2 = RunOrchestrator(
        operator=op2,  # type: ignore[arg-type]
        bridge=bridge2,  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA2, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.02,
        handoff_wait_timeout_s=10.0,
    )
    res2 = orch2.run(plan2, reuse_vm_from=rk1)
    t1.join(timeout=10.0)
    assert not err1_box, f"Run 1 failed: {err1_box}"
    assert res1_box and res1_box[0]["state"] == "DONE"
    assert res2["state"] == "DONE"
    assert res1_box[0]["handed_off_to"] == res2["run_key"]
    assert res2["reused_vm_from"] == rk1
    # Run 1 NEVER stopped the handed-off VM; Run 2 stopped it at the end
    assert op1.stopped_sessions == []
    assert op2.stopped_sessions == ["mlr-ho-rt1-a1"]
    assert op2.acquire_calls == []


def test_backlog1_set_handoff_timeout_auto_teardown_and_cancel_and_guardrails(tmp_path: Path) -> None:
    # A. Enable `set-handoff --window 5m` -> timeout -> auto 5-layer TEARDOWN -> DONE
    op_to = HandoffFakeOperator(gpu_sequence=["G4"])
    plan_to = _make_handoff_plan("ho-to", gpus=["G4"], on_done="teardown", env_snapshot=None)
    rk_to = f"ho-to-{SHA1[:12]}"
    t_now = [0.0]

    def _clock() -> float:
        return t_now[0]

    def _sleep(s: float) -> None:
        t_now[0] += max(s, 400.0)  # advance past 5m (300s) window immediately

    orch_to = RunOrchestrator(
        operator=op_to,  # type: ignore[arg-type]
        bridge=HandoffFakeBridge(),  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path / "to",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.0,
        clock_fn=_clock,
        sleep_fn=_sleep,
        fault_hook=lambda st: submit_handoff_override(run_key=rk_to, state_root=tmp_path / "to", window="5m")
        if st == "RUNNING"
        else None,
    )
    res_to = orch_to.run(plan_to)
    assert res_to["state"] == "DONE"
    assert op_to.stopped_sessions == ["mlr-ho-to-a1"]  # auto 5-layer teardown fired!
    st_to = StateStore.load(tmp_path / "to" / "runs" / rk_to / "run_state.json")
    assert st_to.data["handoff"]["resolution"] == "timeout"
    assert st_to.data["handoff"]["runtime_override"] is True

    # B. Launch with `on_done='handoff'` then revoke via `set-handoff --cancel` -> skips HANDOFF_WAIT -> immediate teardown!
    op_can = HandoffFakeOperator(gpu_sequence=["G4"])
    plan_can = _make_handoff_plan("ho-can", gpus=["G4"], on_done="handoff", env_snapshot=None)
    rk_can = f"ho-can-{SHA1[:12]}"
    entered_hw: list[bool] = []

    def _fault_can(stage: str) -> None:
        if stage == "RUNNING":
            submit_handoff_override(run_key=rk_can, state_root=tmp_path / "can", cancel=True, reason="no longer needed")
        elif stage == "HANDOFF_WAIT":
            entered_hw.append(True)

    orch_can = RunOrchestrator(
        operator=op_can,  # type: ignore[arg-type]
        bridge=HandoffFakeBridge(),  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path / "can",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        fault_hook=_fault_can,
    )
    res_can = orch_can.run(plan_can)
    assert res_can["state"] == "DONE"
    assert entered_hw == []
    assert op_can.stopped_sessions == ["mlr-ho-can-a1"]

    # C. Guardrail: low balance rejects `set-handoff` and falls through to immediate teardown
    op_bal = RichFakeOperator(
        gpu_sequence=["G4"],
        usage_script=[
            {"balance": 51.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
            {"balance": 51.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
            {"balance": 50.5, "rate_per_hr": 10.0, "active_assignments": 1},  # step budget check
            {"balance": 50.5, "rate_per_hr": 0.0, "active_assignments": 0},  # settle
            {"balance": 50.5, "rate_per_hr": 0.0, "active_assignments": 0},
        ],
    )
    orig_acq_bal = op_bal.acquire

    def _acq_bal(**kw: Any) -> dict[str, Any]:
        d = orig_acq_bal(**kw)
        d["usage_before"] = {"balance": 51.0, "rate_per_hr": 0.0, "active_assignments": 0}
        d["usage_after"] = {"balance": 51.0, "rate_per_hr": 10.0, "active_assignments": 1}
        return d

    op_bal.acquire = _acq_bal  # type: ignore[assignment]
    plan_bal = _make_handoff_plan("ho-bal", gpus=["G4"], on_done="teardown", env_snapshot=None)
    rk_bal = f"ho-bal-{SHA1[:12]}"
    entered_hw_bal: list[bool] = []
    orch_bal = RunOrchestrator(
        operator=op_bal,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path / "bal",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        fault_hook=lambda st: (
            submit_handoff_override(run_key=rk_bal, state_root=tmp_path / "bal", window="10m")
            if st == "RUNNING"
            else (entered_hw_bal.append(True) if st == "HANDOFF_WAIT" else None)
        ),
    )
    res_bal = orch_bal.run(plan_bal)
    assert res_bal["state"] == "DONE"
    assert entered_hw_bal == []  # balance guardrail prevented HANDOFF_WAIT!
    assert op_bal.stopped_sessions == ["mlr-ho-bal-a1"]
    st_bal = StateStore.load(tmp_path / "bal" / "runs" / rk_bal / "run_state.json")
    assert st_bal.data["handoff"]["eligible"] is False
    assert "min_account_balance" in st_bal.data["handoff"]["rejected_reason"]

    # D. Guardrail: < 2.0h remaining before 23.3h rotation ceiling rejects `set-handoff` -> immediate teardown
    op_rot = HandoffFakeOperator(gpu_sequence=["G4"])
    plan_rot = _make_handoff_plan("ho-rot", gpus=["G4"], on_done="teardown", env_snapshot=None)
    rk_rot = f"ho-rot-{SHA1[:12]}"
    entered_hw_rot: list[bool] = []
    t_rot = [0.0]

    def _fault_rot(stage: str) -> None:
        if stage == "RUNNING":
            submit_handoff_override(run_key=rk_rot, state_root=tmp_path / "rot", window="10m")
            # Simulate VM already 21.8h old (only 1.5h < 2.0h left before 23.3h rotation!)
            t_rot[0] = 21.8 * 3600.0
        elif stage == "HANDOFF_WAIT":
            entered_hw_rot.append(True)

    orch_rot = RunOrchestrator(
        operator=op_rot,  # type: ignore[arg-type]
        bridge=HandoffFakeBridge(),  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path / "rot",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        clock_fn=lambda: t_rot[0],
        sleep_fn=lambda s: None,
        fault_hook=_fault_rot,
    )
    res_rot = orch_rot.run(plan_rot)
    assert res_rot["state"] == "DONE"
    assert entered_hw_rot == []
    assert op_rot.stopped_sessions == ["mlr-ho-rot-a1"]
    st_rot = StateStore.load(tmp_path / "rot" / "runs" / rk_rot / "run_state.json")
    assert st_rot.data["handoff"]["eligible"] is False
    assert "rotation headroom" in st_rot.data["handoff"]["rejected_reason"]


def test_backlog3_extend_step_timeout_live_prevents_mid_step_timeout(tmp_path: Path) -> None:
    """Issue #1: Live `extend --step-timeout-min` consumed during `_check_budget_and_wall` still updates
    the active step's `step_timeout_s` with `max_retries=0` (zero exit 124, single attempt)."""
    plan = parse_plan_dict(
        {
            "task": "ext-st",
            "gpu_priority": ["G4"],
            "cu_budget": 50.0,
            "max_gpu_hours": 10.0,
            "steps": [
                {
                    "id": "train",
                    "kind": "train",
                    "io": "overlap",
                    "cmd": "python train.py",
                    "max_retries": 0,  # Disable auto-retry so any false exit 124 immediately fails!
                    "timeout_min": 5,  # 300s initial timeout
                }
            ],
        }
    )
    state_root = tmp_path / "state"
    run_key = "ext-st-aabbccddeeff"
    t = [0.0]

    def _clock() -> float:
        return t[0]

    def _sleep(s: float) -> None:
        t[0] += 200.0  # tick 1 -> 200s (<300s), tick 2 -> 400s (>300s old timeout, <1200s extended!)

    class _TimeoutExtendOp(RichFakeOperator):
        def __init__(self) -> None:
            super().__init__(
                gpu_sequence=["G4"],
                progress_script=[
                    {"state": "running"},
                    {"state": "running"},
                    {"state": "exited", "exit_code": 0},
                ],
            )
            self._calls = 0

        def job_progress(self, **kwargs: Any) -> dict[str, Any]:
            self._calls += 1
            if self._calls == 1:
                # Written during tick 1 job_progress -> consumed on tick 1 inside _check_budget_and_wall!
                # Tick 2 (at t=400s) MUST sync the updated 20m timeout instead of killing with exit 124!
                submit_budget_override(
                    run_key=run_key,
                    state_root=state_root,
                    step_timeout_min=20,
                    reason="slow epoch",
                )
            return super().job_progress(**kwargs)

    op = _TimeoutExtendOp()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=state_root,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        clock_fn=_clock,
        sleep_fn=_sleep,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert op.killed_jobs == []
    st = StateStore.load(state_root / "runs" / run_key / "run_state.json")
    assert st.data["steps"]["train"]["status"] == "done"
    assert st.data["steps"]["train"]["attempts"] == 1
    assert not st.data["steps"]["train"].get("failures")
    assert st.data["config"]["step_timeout_overrides"]["train"] == 20.0


# ==============================================================================
# Blind-Review Blocking Regressions (Issues #2 – #8)
# ==============================================================================


def test_review_issue2_extend_balance_guardrail_when_last_balance_is_none(tmp_path: Path) -> None:
    """Issue #2: When last_balance is None, probe ledger/attempts or fail-closed against min_account_balance."""
    state_root = tmp_path / "state"
    run_key = "bal-none-aabbccddeeff"
    rdir = state_root / "runs" / run_key
    rdir.mkdir(parents=True, exist_ok=True)
    plan_bytes = _sample_plan_text("bal-none", cu_budget=20, max_gpu_hours=4).encode("utf-8")
    (rdir / "plan.toml").write_bytes(plan_bytes)
    plan = load_plan(rdir / "plan.toml")

    st = StateStore.create_initial(
        state_path=rdir / "run_state.json",
        run_key=run_key,
        task="bal-none",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/bal-none",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["G4"],
        cu_budget=20.0,
        max_gpu_hours=4.0,
        step_ids=["train"],
        min_account_balance=50.0,
    )
    st.data["state"] = RunState.RUNNING.value
    st.data["cu"]["last_balance"] = None
    st.save()

    # A. Completely unknown balance (None everywhere) with min_account_balance=50 -> FAIL CLOSED!
    with pytest.raises(RunnerError) as e_unk:
        submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=150.0, force=True)
    assert e_unk.value.exit_code == ExitCode.GUARDRAIL
    assert "min_account_balance" in e_unk.value.message

    # Also fail-closed on runner consumption even if BUDGET_OVERRIDE.json was hand-written
    (rdir / BUDGET_OVERRIDE_FILENAME).write_text(
        json.dumps({"cu_budget": 150.0, "force": True, "reason": "bypass-attempt"}),
        encoding="utf-8",
    )
    ledger = CULedger(rdir / "cu_ledger.jsonl", run_key)
    updated_p, audit = apply_budget_override_if_present(
        plan=plan, state=st, ledger=ledger, run_dir=rdir, active_step_id="train"
    )
    assert audit is None
    assert updated_p.cu_budget == 20.0

    # B. last_balance still None in state, but ledger has balance=52.0 (headroom=2 CU above 50 floor) -> reject 150 CU!
    ledger.append("acquired", attempt=1, session="mlr-bal-none-a1", gpu="G4", balance=52.0, rate_per_hr=10.0)
    with pytest.raises(RunnerError) as e_lg:
        submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=150.0, force=True)
    assert e_lg.value.exit_code == ExitCode.GUARDRAIL
    assert "52.00" in e_lg.value.message

    # Runner consumption also probes ledger (52.0) and rejects 150 CU
    (rdir / BUDGET_OVERRIDE_FILENAME).write_text(
        json.dumps({"cu_budget": 150.0, "force": True, "reason": "hand-written"}),
        encoding="utf-8",
    )
    updated_p2, audit2 = apply_budget_override_if_present(
        plan=plan, state=st, ledger=ledger, run_dir=rdir, active_step_id="train"
    )
    assert audit2 is None
    assert updated_p2.cu_budget == 20.0

    # C. Explicit min_account_balance=0 allows extend when balance is None
    st.data["cu"]["min_account_balance"] = 0.0
    st.save()
    res_zero = submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=40.0)
    assert res_zero["cu_budget"] == 40.0


def test_review_issue3_explicit_resume_override_beats_stale_pending_budget_override(tmp_path: Path) -> None:
    """Issue #3: Explicit `resume --cu-budget 15` must NOT be overwritten by a stale pending BUDGET_OVERRIDE.json (80 CU)."""
    plan_file = tmp_path / "plan.toml"
    plan_bytes = _sample_plan_text("res-prec", cu_budget=60, max_gpu_hours=6).encode("utf-8")
    plan_file.write_bytes(plan_bytes)
    orig_sha = hashlib.sha256(plan_bytes).hexdigest()
    state_root = tmp_path / "state"
    run_key = "res-prec-aabbccddeeff"
    rdir = state_root / "runs" / run_key
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "plan.toml").write_bytes(plan_bytes)

    st = StateStore.create_initial(
        state_path=rdir / "run_state.json",
        run_key=run_key,
        task="res-prec",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/res-prec",
        dirty=False,
        patch_sha256=None,
        plan_sha256=orig_sha,
        gpu_priority=["G4"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    st.data["cu"]["last_balance"] = 500.0
    st.data["stage0"]["status"] = "done"
    st.data["stage0"]["code_snapshot"] = {"drive_path": f"runs/{run_key}/code/code-aabbccddeeff.tar", "sha256": "d" * 64}
    st.transition(RunState.PREFLIGHT, note="pre")
    st.transition(RunState.ACQUIRING, note="acq")
    st.transition(RunState.AWAITING_DECISION, note="wait")
    st.release_lock(save=True)

    # Queue a stale pending BUDGET_OVERRIDE.json raising cu_budget -> 80 AND step_timeout_min -> 300
    submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=80.0, step_timeout_min=300)
    assert (rdir / BUDGET_OVERRIDE_FILENAME).is_file()

    orig_init = RunOrchestrator.__init__

    def _patched_init(self: RunOrchestrator, **kwargs: Any) -> None:
        kwargs["poll_interval_s"] = 0.0
        kwargs["settle_poll_s"] = 0.0
        kwargs["settle_min_stable_s"] = 0.0
        orig_init(self, **kwargs)

    with (
        patch.object(RunOrchestrator, "__init__", _patched_init),
        patch("colab_ml_runner.cli.OperatorAdapter", return_value=RichFakeOperator(gpu_sequence=["G4"])),
        patch("colab_ml_runner.cli.BridgeAdapter", return_value=RichFakeBridge()),
        patch("colab_ml_runner.cli.GitAdapter", return_value=MockGit()),
    ):
        r = cli_runner.invoke(
            app,
            ["resume", run_key, "--cu-budget", "15", "--state-dir", str(state_root), "--json"],
        )
    assert r.exit_code == 0, r.stdout
    assert not (rdir / BUDGET_OVERRIDE_FILENAME).exists()  # stale file consumed cleanly
    st_after = StateStore.load(rdir / "run_state.json")
    assert st_after.data["config"]["cu_budget"] == 15.0  # explicit resume 15 CU WON over stale 80 CU!
    assert st_after.data["cu"]["budget"] == 15.0
    assert st_after.data["config"]["step_timeout_overrides"]["train"] == 300.0  # non-conflicting field preserved!


def test_review_issue4_merged_budget_overrides_do_not_leak_force_across_fields(tmp_path: Path) -> None:
    """Issue #4: Merging a forced override with a subsequent non-forced override MUST NOT inherit force=True."""
    state_root = tmp_path / "state"
    run_key = "merge-f-aabbccddeeff"
    rdir = state_root / "runs" / run_key
    rdir.mkdir(parents=True, exist_ok=True)
    # Intentionally omit plan.toml from rdir to also verify runner-side per-field force enforcement!
    plan = parse_plan_dict(
        {
            "task": "merge-f",
            "gpu_priority": ["G4"],
            "cu_budget": 20.0,
            "max_gpu_hours": 6.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "timeout_min": 120}],
        }
    )
    st = StateStore.create_initial(
        state_path=rdir / "run_state.json",
        run_key=run_key,
        task="merge-f",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/merge-f",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["G4"],
        cu_budget=20.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    st.data["state"] = RunState.RUNNING.value
    st.data["cu"]["last_balance"] = 500.0
    st.save()

    # Request 1: lower cu_budget 20 -> 15 WITH --force
    r1 = submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=15.0, force=True, reason="cut cu")
    assert r1["force_fields"] == {"cu_budget": True}

    # Request 2a: attempt to lower max_gpu_hours 6 -> 3 WITHOUT --force -> MUST be rejected immediately!
    with pytest.raises(RunnerError) as e_hrs:
        submit_budget_override(run_key=run_key, state_root=state_root, max_gpu_hours=3.0, force=False)
    assert e_hrs.value.exit_code == ExitCode.GUARDRAIL

    # Request 2b: submit step_timeout_min=60 (< plan's 120) WITHOUT --force (plan.toml absent locally)
    r2 = submit_budget_override(run_key=run_key, state_root=state_root, step_timeout_min=60, force=False, reason="no-force")
    assert r2["force"] is False
    assert r2["force_fields"] == {"cu_budget": True, "step_timeout_min": False}

    # Runner consumes merged payload: cu_budget (force=True) lowers 20->15, step_timeout_min (force=False) REJECTED!
    ledger = CULedger(rdir / "cu_ledger.jsonl", run_key)
    updated, audit = apply_budget_override_if_present(
        plan=plan, state=st, ledger=ledger, run_dir=rdir, active_step_id="train"
    )
    assert audit is not None
    assert updated.cu_budget == 15.0
    assert updated.steps[0].timeout_min == 120.0  # lowering 120->60 MUST be rejected!
    assert "partial_rejections" in audit
    assert any("requires force" in r for r in audit["partial_rejections"])


def test_review_issue5_set_handoff_cancel_race_after_enable_read(tmp_path: Path) -> None:
    """Issue #5: Calling `set-handoff --cancel` on an `on_done='teardown'` run right after the runner reads
    an earlier enable override (or right as it enters HANDOFF_WAIT) must abort waiting immediately (0 idle wait)."""
    op = HandoffFakeOperator(gpu_sequence=["G4"])
    plan = _make_handoff_plan("ho-race", gpus=["G4"], on_done="teardown", env_snapshot=None)
    rk = f"ho-race-{SHA1[:12]}"
    sleep_calls: list[float] = []

    def _fault(stage: str) -> None:
        if stage == "RUNNING":
            submit_handoff_override(run_key=rk, state_root=tmp_path, window="10m", reason="initially hold")
        elif stage == "HANDOFF_WAIT":
            # Simulate cancel landing right after runner read "enable" and transitioned into HANDOFF_WAIT!
            submit_handoff_override(run_key=rk, state_root=tmp_path, cancel=True, reason="abort wait immediately")

    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=HandoffFakeBridge(),  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=1.0,
        sleep_fn=lambda s: sleep_calls.append(s),
        fault_hook=_fault,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert op.stopped_sessions == ["mlr-ho-race-a1"]
    assert all(s == 0.0 for s in sleep_calls)  # ZERO handoff_poll_interval_s (1.0s) idle sleeps!
    st = StateStore.load(tmp_path / "runs" / rk / "run_state.json")
    assert st.data["handoff"]["resolution"] == "released"
    assert not (tmp_path / "runs" / rk / HANDOFF_OVERRIDE_FILENAME).exists()


def test_review_issue6_handoff_clamps_session_max_hours_to_23_3h_ceiling(tmp_path: Path) -> None:
    """Issue #6: Even if plan configures `session_max_hours=26.0`, handoff MUST hard-clamp rotation ceiling to 23.3h."""
    eligible, reason = evaluate_handoff_eligibility(
        on_done="handoff",
        handoff_timeout_min=15.0,
        has_prequeued_claim=False,
        listener_ok=True,
        gpu="G4",
        vm_age_h=23.2,  # 26.0 - 23.2 = 2.8h would look OK unclamped, but 23.3 - 23.2 = 0.1h < 2.0h!
        session_max_hours=26.0,
        attempt_elapsed_h=1.0,
        max_gpu_hours=6.0,
        cu_budget=50.0,
        consumed_cu=5.0,
        own_rate_per_hr=10.0,
        min_account_balance=50.0,
        last_balance=500.0,
        account_delta_cap=None,
        account_delta=5.0,
        cu_tripped=False,
        abort_exists=False,
        session_alive=True,
        runtime_override=True,
    )
    assert eligible is False
    assert "23.30" in reason or "rotation headroom" in reason

    # Claimant-side preflight validation ALSO enforces hard 23.3h ceiling when donor has session_max_hours=26.0
    donor_rk = "donor-ceil-111111111111"
    rdir = tmp_path / "runs" / donor_rk
    st = StateStore.create_initial(
        state_path=rdir / "run_state.json",
        run_key=donor_rk,
        task="donor-ceil",
        commit_sha=SHA1,
        commit_short=SHA1[:12],
        branch="exp/donor-ceil",
        dirty=False,
        patch_sha256=None,
        plan_sha256="c" * 64,
        gpu_priority=["G4"],
        cu_budget=50.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    born_23_2h_ago = (datetime.now(timezone.utc) - timedelta(hours=23.2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st.data["state"] = RunState.HANDOFF_WAIT.value
    st.data["config"]["session_max_hours"] = 26.0
    st.data["current"] = {
        "attempt": 1,
        "session": "mlr-donor-ceil-a1",
        "gpu": "G4",
        "run_id": f"{donor_rk}-r1",
        "vm_born_at": born_23_2h_ago,
    }
    st.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-donor-ceil-a1",
            "gpu": "G4",
            "acquired_at": born_23_2h_ago,
            "vm_born_at": born_23_2h_ago,
            "released_at": None,
            "end_reason": None,
            "cu_before": 500.0,
            "cu_after": None,
            "official_rate_per_hr": 10.0,
        }
    ]
    st.save()

    claimant_plan = parse_plan_dict(
        {
            "task": "claim-ceil",
            "gpu_priority": ["G4"],
            "cu_budget": 20.0,
            "max_gpu_hours": 4.0,
            "session_max_hours": 26.0,
            "steps": [{"id": "s1", "kind": "eval", "io": "quiet", "cmd": "python eval.py"}],
        }
    )
    with pytest.raises(RunnerError) as e_cl:
        validate_source_for_claimant(
            source_run_key=donor_rk,
            state_root=tmp_path,
            plan=claimant_plan,
            claimant_colab_config=None,
            pid_alive=lambda _pid: True,
        )
    assert e_cl.value.exit_code == ExitCode.GUARDRAIL
    assert e_cl.value.details.get("gate") == "session_headroom"


def test_review_issue7_resume_from_collecting_honors_handoff_policy_and_override(tmp_path: Path) -> None:
    """Issue #7: Resuming a run interrupted in COLLECTING must still evaluate handoff (`HANDOFF_OVERRIDE.json` / `on_done`)."""
    rk1 = f"col-ho1-{SHA1[:12]}"
    r1_dir = tmp_path / "runs" / rk1
    plan1 = _make_handoff_plan("col-ho1", gpus=["G4"], on_done="teardown", env_snapshot=None)
    now_iso = utc_now_iso()

    st1 = StateStore.create_initial(
        state_path=r1_dir / "run_state.json",
        run_key=rk1,
        task="col-ho1",
        commit_sha=SHA1,
        commit_short=SHA1[:12],
        branch="exp/col-ho1",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan1.plan_sha256,
        gpu_priority=["G4"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    st1.data["state"] = RunState.COLLECTING.value
    st1.data["config"]["on_done"] = "teardown"
    st1.data["config"]["session_max_hours"] = 23.3
    st1.data["stage0"]["status"] = "done"
    st1.data["stage0"]["code_snapshot"] = {"drive_path": f"runs/{rk1}/code/code-{SHA1[:12]}.tar", "sha256": "d" * 64}
    st1.data["steps"]["train"]["status"] = "done"
    st1.data["steps"]["train"]["attempts"] = 1
    st1.data["steps"]["train"]["gpu"] = "G4"
    st1.data["current"] = {
        "attempt": 1,
        "session": "mlr-col-ho1-a1",
        "gpu": "G4",
        "run_id": f"{rk1}-r1",
        "vm_born_at": now_iso,
    }
    st1.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-col-ho1-a1",
            "gpu": "G4",
            "acquired_at": now_iso,
            "vm_born_at": now_iso,
            "released_at": None,
            "end_reason": None,
            "cu_before": 500.0,
            "cu_after": None,
            "official_rate_per_hr": 10.0,
        }
    ]
    st1.data["cu"]["last_balance"] = 495.0
    st1.release_lock(save=True)

    # Enable runtime handoff override before resuming from COLLECTING
    submit_handoff_override(run_key=rk1, state_root=tmp_path, window="10m", reason="resume-collecting-handoff")

    op1 = HandoffFakeOperator(gpu_sequence=["G4"])
    op1.live_sessions = [{"name": "mlr-col-ho1-a1", "gpu": "G4"}]
    bridge1 = HandoffFakeBridge()
    in_hw = threading.Event()
    res1_box: list[dict[str, Any]] = []
    err1_box: list[BaseException] = []

    orch1 = RunOrchestrator(
        operator=op1,  # type: ignore[arg-type]
        bridge=bridge1,  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.02,
        handoff_armed_timeout_s=5.0,
        fault_hook=lambda st: in_hw.set() if st == "HANDOFF_WAIT" else None,
    )

    def _run1() -> None:
        try:
            res1_box.append(orch1.run(plan1, resume_state=StateStore.load(r1_dir / "run_state.json"), force_resume=True))
        except BaseException as exc:
            err1_box.append(exc)
            in_hw.set()

    t1 = threading.Thread(target=_run1, daemon=True)
    t1.start()
    assert in_hw.wait(timeout=5.0), f"Resumed COLLECTING run never entered HANDOFF_WAIT (err={err1_box})"
    assert not err1_box

    # Run 2 claims the warm VM handed off from resumed COLLECTING run!
    op2 = HandoffFakeOperator(gpu_sequence=["G4"])
    plan2 = _make_handoff_plan("col-ho2", gpus=["G4"], on_done="teardown", env_snapshot=None)
    orch2 = RunOrchestrator(
        operator=op2,  # type: ignore[arg-type]
        bridge=HandoffFakeBridge(),  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA2, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.02,
        handoff_wait_timeout_s=10.0,
    )
    res2 = orch2.run(plan2, reuse_vm_from=rk1)
    t1.join(timeout=10.0)
    assert not err1_box
    assert res1_box and res1_box[0]["state"] == "DONE"
    assert res1_box[0]["handed_off_to"] == res2["run_key"]
    assert res2["state"] == "DONE"
    assert res2["reused_vm_from"] == rk1
    assert op1.stopped_sessions == []
    assert op2.stopped_sessions == ["mlr-col-ho1-a1"]


def test_review_issue8_dry_run_never_mutates_git_branch_or_formal_tmp_patches(tmp_path: Path) -> None:
    """Issue #8: `--dry-run --create-branch --allow-dirty` must NOT run `git switch -c` or overwrite formal `tmp_patches/dirty.patch`."""
    import subprocess

    from colab_ml_runner.adapters.git import GitAdapter

    repo = tmp_path / "repo"
    repo.mkdir()

    def _git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    _git("init", "-b", "main")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test User")
    (repo / "train.py").write_text("print('v1')\n", encoding="utf-8")
    _git("add", "train.py")
    _git("commit", "-m", "initial")
    # Introduce an uncommitted dirty edit on `main`
    (repo / "train.py").write_text("print('v2-dirty')\n", encoding="utf-8")

    # Seed a pre-existing real dirty.patch in formal state_root/tmp_patches
    state_root = tmp_path / "state"
    formal_patch = state_root / "tmp_patches" / "dirty.patch"
    formal_patch.parent.mkdir(parents=True, exist_ok=True)
    formal_patch.write_bytes(b"REAL-PATCH-MUST-SURVIVE\n")

    plan_file = tmp_path / "plan.toml"
    plan_file.write_bytes(_sample_plan_text("dry-git").encode("utf-8"))
    plan = load_plan(plan_file)

    op = RichFakeOperator(gpu_sequence=["G4"])
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=GitAdapter(repo_dir=repo),
        state_root=state_root,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
    )

    dry_res = orch.run(plan, dry_run=True, create_branch=True, allow_dirty=True)
    assert dry_res["dry_run"] is True
    assert dry_res["commit"]["branch"].startswith("exp/dry-git-")
    assert dry_res["commit"]["dirty"] is True
    assert dry_res["commit"]["patch_sha256"] is not None

    # 1. Real git repo MUST still be on `main` and NO `exp/*` branch was created!
    assert _git("rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git("branch", "--list", "exp/*") == ""

    # 2. Formal `<state_root>/tmp_patches/dirty.patch` MUST be untouched!
    assert formal_patch.read_bytes() == b"REAL-PATCH-MUST-SURVIVE\n"

    # 3. Formal `<state_root>/runs/` MUST be untouched & 0 orphan cleanup calls!
    assert not (state_root / "runs").exists()
    assert op.orphan_stop_calls == []


# ==============================================================================
# Round-2 Blind-Review Residual Boundary Regressions (#2, #3, #6, #7)
# ==============================================================================


def test_round2_issue2_ledger_balance_beats_stale_fallback_cu_before(tmp_path: Path) -> None:
    """Round-2 #2: Latest balance in cu_ledger.jsonl (52 CU) MUST beat stale fallback_balance/cu_before (220 CU)."""
    state_root = tmp_path / "state"
    run_key = "bal-ord-aabbccddeeff"
    rdir = state_root / "runs" / run_key
    rdir.mkdir(parents=True, exist_ok=True)
    plan_bytes = _sample_plan_text("bal-ord", cu_budget=20, max_gpu_hours=4).encode("utf-8")
    (rdir / "plan.toml").write_bytes(plan_bytes)
    plan = load_plan(rdir / "plan.toml")

    st = StateStore.create_initial(
        state_path=rdir / "run_state.json",
        run_key=run_key,
        task="bal-ord",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/bal-ord",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["G4"],
        cu_budget=20.0,
        max_gpu_hours=4.0,
        step_ids=["train"],
        min_account_balance=50.0,
    )
    st.data["state"] = RunState.RUNNING.value
    st.data["cu"]["last_balance"] = None
    st.save()

    ledger = CULedger(rdir / "cu_ledger.jsonl", run_key)
    t1 = "2026-12-19T10:00:00Z"
    t2 = "2026-12-19T10:30:00Z"
    ledger.append("acquired", attempt=1, session="mlr-bal-ord-a1", gpu="G4", balance=220.0, rate_per_hr=10.0, ts=t1)
    ledger.append("budget_check", attempt=1, session="mlr-bal-ord-a1", gpu="G4", balance=52.0, rate_per_hr=10.0, ts=t2)

    # Case A: last_balance=None, stale fallback_balance=220.0, ledger latest=52.0 -> MUST reject 150 CU!
    (rdir / BUDGET_OVERRIDE_FILENAME).write_text(
        json.dumps({"cu_budget": 150.0, "force": True, "reason": "stale-fallback-probe"}),
        encoding="utf-8",
    )
    updated, audit = apply_budget_override_if_present(
        plan=plan,
        state=st,
        ledger=ledger,
        run_dir=rdir,
        active_step_id="train",
        fallback_balance=220.0,
    )
    assert audit is None
    assert updated.cu_budget == 20.0

    # Case B: state.cu.last_balance=220.0 at older T1, ledger latest=52.0 at newer T2 -> MUST still reject 150 CU!
    st.data["cu"]["last_balance"] = 220.0
    st.data["cu"]["last_check_ts"] = t1
    st.save()
    (rdir / BUDGET_OVERRIDE_FILENAME).write_text(
        json.dumps({"cu_budget": 150.0, "force": True, "reason": "stale-state-probe"}),
        encoding="utf-8",
    )
    updated2, audit2 = apply_budget_override_if_present(
        plan=plan,
        state=st,
        ledger=ledger,
        run_dir=rdir,
        active_step_id="train",
        fallback_balance=220.0,
    )
    assert audit2 is None
    assert updated2.cu_budget == 20.0


def test_round2_issue3_resume_override_watermark_survives_initial_claim_failure(tmp_path: Path) -> None:
    """Round-2 #3: Even if claiming stale BUDGET_OVERRIDE.json fails transiently on resume startup,
    persisted resume watermarks keep suppressing pre-resume 80 CU on later ticks while allowing new post-resume extends."""
    import colab_ml_runner.runtime_overrides as ro_mod

    state_root = tmp_path / "state"
    run_key = "wm-res-aabbccddeeff"
    rdir = state_root / "runs" / run_key
    rdir.mkdir(parents=True, exist_ok=True)
    plan_bytes = _sample_plan_text("wm-res", cu_budget=60, max_gpu_hours=6).encode("utf-8")
    (rdir / "plan.toml").write_bytes(plan_bytes)
    plan = load_plan(rdir / "plan.toml")

    st = StateStore.create_initial(
        state_path=rdir / "run_state.json",
        run_key=run_key,
        task="wm-res",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/wm-res",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["G4"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    st.data["state"] = RunState.RUNNING.value
    st.data["stage0"]["status"] = "done"
    st.data["stage0"]["code_snapshot"] = {"drive_path": f"runs/{run_key}/code/code-aabbccddeeff.tar", "sha256": "d" * 64}
    st.data["current"] = {
        "attempt": 1,
        "session": "mlr-wm-res-a1",
        "gpu": "G4",
        "run_id": f"{run_key}-r1",
        "active_job": "train-a1",
        "active_step": "train",
    }
    st.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-wm-res-a1",
            "gpu": "G4",
            "acquired_at": utc_now_iso(),
            "released_at": None,
            "end_reason": None,
            "cu_before": 500.0,
            "cu_after": None,
            "official_rate_per_hr": 10.0,
        }
    ]
    st.data["steps"]["train"]["status"] = "running"
    st.data["steps"]["train"]["attempts"] = 1
    st.data["cu"]["last_balance"] = 500.0
    st.release_lock(save=True)

    # Pre-resume stale `extend --cu-budget 80`
    submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=80.0, reason="stale-pre-resume")
    assert (rdir / BUDGET_OVERRIDE_FILENAME).is_file()

    # Simulate transient Windows lock failure on the VERY FIRST claim_request_file call (at resume startup)
    real_claim = ro_mod.claim_request_file
    claim_calls = [0]

    def _flaky_first_claim(path: Path) -> tuple[bool, dict[str, Any] | None]:
        claim_calls[0] += 1
        if claim_calls[0] == 1:
            return False, None  # transient lock failure on startup!
        return real_claim(path)

    class _PostResumeExtendOp(RichFakeOperator):
        def __init__(self) -> None:
            super().__init__(
                gpu_sequence=["G4"],
                live_sessions=[{"name": "mlr-wm-res-a1", "gpu": "G4"}],
                progress_script=[
                    {"state": "running"},
                    {"state": "running"},
                    {"state": "exited", "exit_code": 0},
                ],
                usage_script=[
                    {"balance": 498.0, "rate_per_hr": 10.0, "active_assignments": 1},  # tick 1: stale 80 suppressed -> 15!
                    {"balance": 496.0, "rate_per_hr": 10.0, "active_assignments": 1},  # tick 2: post-resume 35 applied!
                    {"balance": 496.0, "rate_per_hr": 0.0, "active_assignments": 0},
                    {"balance": 496.0, "rate_per_hr": 0.0, "active_assignments": 0},
                ],
            )
            self._prog_calls = 0
            self.budget_after_tick1: float | None = None

        def job_progress(self, **kwargs: Any) -> dict[str, Any]:
            self._prog_calls += 1
            if self._prog_calls == 2:
                # Stale file was already claimed on tick 1 -> cu_budget MUST still be 15.0, NOT 80.0!
                cur_st = StateStore.load(rdir / "run_state.json")
                self.budget_after_tick1 = float(cur_st.data["config"]["cu_budget"])
                # Now issue a BRAND NEW post-resume extend to 35 CU -> MUST succeed!
                submit_budget_override(run_key=run_key, state_root=state_root, cu_budget=35.0, reason="post-resume-ok")
            return super().job_progress(**kwargs)

    op = _PostResumeExtendOp()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=state_root,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        clock_fn=clock,
        sleep_fn=sleep,
    )
    with patch.object(ro_mod, "claim_request_file", side_effect=_flaky_first_claim):
        res = orch.run(
            plan,
            resume_state=StateStore.load(rdir / "run_state.json"),
            resume_overrides={"cu_budget": 15.0},
        )
    assert res["state"] == "DONE"
    assert claim_calls[0] >= 2
    assert op.budget_after_tick1 == 15.0  # stale 80 CU stayed suppressed across tick 1!
    st_final = StateStore.load(rdir / "run_state.json")
    assert st_final.data["config"]["cu_budget"] == 35.0  # fresh post-resume extend WAS applied!


def test_round2_issue6_donor_pre_ack_and_claimant_pre_arm_clamp_23_3h_ceiling(tmp_path: Path) -> None:
    """Round-2 #6: Both donor pre-ACK (stages.py:3375) and claimant pre-ARM (stages.py:3819) MUST clamp
    session_max_hours to 23.3h even when plan sets session_max_hours=26.0 (e.g. 1h59m55s remaining)."""
    # Part A: Donor enters HANDOFF_WAIT at vm_age=21.0h (2.3h left), then clock advances to vm_age=21.302h
    # (1h59m53s < 2.0h left before 23.3h; unclamped 26.0h would falsely see 4.7h left!) when claim arrives.
    t_base = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
    wall_box = [t_base]
    mono_box = [0.0]

    op1 = HandoffFakeOperator(gpu_sequence=["G4"])
    plan1 = _make_handoff_plan(
        "ho-c6d", gpus=["G4"], on_done="handoff", max_gpu_hours=24.0, session_max_hours=26.0, env_snapshot=None
    )
    rk1 = f"ho-c6d-{SHA1[:12]}"
    rk2 = f"ho-c6c-{SHA2[:12]}"

    # Seed valid live claimant run2 state so validate_claim_from_donor passes and reaches pre-ACK headroom gate
    r2_dir = tmp_path / "runs" / rk2
    st2 = StateStore.create_initial(
        state_path=r2_dir / "run_state.json",
        run_key=rk2,
        task="ho-c6c",
        commit_sha=SHA2,
        commit_short=SHA2[:12],
        branch="exp/ho-c6c",
        dirty=False,
        patch_sha256=None,
        plan_sha256="e" * 64,
        gpu_priority=["G4"],
        cu_budget=20.0,
        max_gpu_hours=4.0,
        step_ids=["train"],
    )
    st2.data["state"] = RunState.ACQUIRING.value
    st2.data["current"] = {"attempt": 1, "session": "mlr-ho-c6d-a1", "gpu": "G4", "run_id": f"{rk2}-r1"}
    st2.data["lock"]["heartbeat_at"] = (t_base + timedelta(hours=21, minutes=18, seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st2.save()

    def _fault_donor(stage: str) -> None:
        if stage == "RUNNING":
            # Fast-forward to 21.0h age right after step completes so donor is eligible to enter HANDOFF_WAIT
            wall_box[0] = t_base + timedelta(hours=21.0)
            mono_box[0] = 21.0 * 3600.0
            # Note: RunOrchestrator holds in-memory `state.data` too, so backdating `acquired_at`/`vm_born_at`
            # happens via wall_box/mono_box starting from t_base; no need to mutate on-disk file!
        elif stage == "HANDOFF_WAIT":
            # Advance clock just past 21.3h (21h18m05s -> 1h59m55s left before 23.3h!) and drop valid claim
            wall_box[0] = t_base + timedelta(hours=21, minutes=18, seconds=5)
            mono_box[0] = (21 * 3600.0) + (18 * 60.0) + 5.0
            create_claim_exclusive(
                tmp_path / "runs" / rk1 / HANDOFF_CLAIM_FILENAME,
                {
                    "schema_version": 1,
                    "claim_id": "cid-clamp-1",
                    "donor_run_key": rk1,
                    "run2_key": rk2,
                    "run2_pid": st2.data["lock"]["pid"],
                    "session": "mlr-ho-c6d-a1",
                    "gpu": "G4",
                    "colab_config": None,
                },
                state_root=tmp_path,
                pid_alive=lambda _p: True,
            )

    orch1 = RunOrchestrator(
        operator=op1,  # type: ignore[arg-type]
        bridge=HandoffFakeBridge(),  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        handoff_poll_interval_s=0.0,
        clock_fn=lambda: mono_box[0],
        wall_now_fn=lambda: wall_box[0],
        sleep_fn=lambda _s: None,
        handoff_listener_check=lambda _root, _rk: True,
        pid_alive=lambda _p: True,
        fault_hook=_fault_donor,
    )
    res1 = orch1.run(plan1)
    assert res1["state"] == "DONE"
    assert op1.stopped_sessions == ["mlr-ho-c6d-a1"]  # Donor REJECTED claim & tore down VM!
    st1_after = StateStore.load(tmp_path / "runs" / rk1 / "run_state.json")
    assert st1_after.data["handoff"]["resolution"] == "headroom_exhausted"
    assert (r2_dir / "HANDOFF_REJECTED.json").is_file()

    # Part B: Claimant pre-ARM check (stages.py:3819) refuses ACK when vm_born_at leaves 1h59m55s before 23.3h
    # even though claimant plan sets session_max_hours=26.0!
    root_b = tmp_path / "part_b"
    donor_b = "donor-b-111111111111"
    claimant_b = "claim-b-222222222222"
    born_iso = t_base.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_b = [t_base + timedelta(hours=21.0)]  # Initially 2.3h left -> passes initial preflight

    st_db = StateStore.create_initial(
        state_path=root_b / "runs" / donor_b / "run_state.json",
        run_key=donor_b,
        task="donor-b",
        commit_sha=SHA1,
        commit_short=SHA1[:12],
        branch="exp/donor-b",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["G4"],
        cu_budget=50.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    st_db.data["state"] = RunState.HANDOFF_WAIT.value
    st_db.data["config"]["session_max_hours"] = 26.0
    st_db.data["current"] = {
        "attempt": 1,
        "session": "mlr-donor-b-a1",
        "gpu": "G4",
        "run_id": f"{donor_b}-r1",
        "vm_born_at": born_iso,
    }
    st_db.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-donor-b-a1",
            "gpu": "G4",
            "acquired_at": born_iso,
            "vm_born_at": born_iso,
            "released_at": None,
            "end_reason": None,
            "cu_before": 500.0,
            "cu_after": None,
            "official_rate_per_hr": 10.0,
        }
    ]
    st_db.data["handoff"] = {"role": "donor", "active": True, "claim_id": None}
    st_db.data["lock"]["heartbeat_at"] = (t_base + timedelta(hours=21, minutes=18)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st_db.save()

    st_cb = StateStore.create_initial(
        state_path=root_b / "runs" / claimant_b / "run_state.json",
        run_key=claimant_b,
        task="claim-b",
        commit_sha=SHA2,
        commit_short=SHA2[:12],
        branch="exp/claim-b",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["G4"],
        cu_budget=50.0,
        max_gpu_hours=6.0,
        step_ids=["train"],
    )
    st_cb.data["state"] = RunState.ACQUIRING.value
    st_cb.save()

    plan_cb = _make_handoff_plan(
        "claim-b", gpus=["G4"], on_done="teardown", session_max_hours=26.0, env_snapshot=None
    )

    def _sleep_write_ack(_s: float) -> None:
        # Advance clock to 21h18m05s (1h59m55s left before 23.3h) and plant matching HANDOFF_ACK.json
        now_b[0] = t_base + timedelta(hours=21, minutes=18, seconds=5)
        claim_data = json.loads((root_b / "runs" / donor_b / HANDOFF_CLAIM_FILENAME).read_text(encoding="utf-8"))
        cid = claim_data["claim_id"]
        st_db_live = StateStore.load(root_b / "runs" / donor_b / "run_state.json")
        st_db_live.data["handoff"]["claim_id"] = cid
        st_db_live.save()
        (root_b / "runs" / claimant_b / "HANDOFF_ACK.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "claim_id": cid,
                    "donor_run_key": donor_b,
                    "session": "mlr-donor-b-a1",
                    "gpu": "G4",
                    "vm_born_at": born_iso,
                }
            ),
            encoding="utf-8",
        )

    orch_cb = RunOrchestrator(
        operator=HandoffFakeOperator(gpu_sequence=["G4"]),  # type: ignore[arg-type]
        bridge=HandoffFakeBridge(),  # type: ignore[arg-type]
        git=FakeGitForHandoff(sha=SHA2, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=root_b,
        handoff_poll_interval_s=0.01,
        handoff_wait_timeout_s=5.0,
        wall_now_fn=lambda: now_b[0],
        sleep_fn=_sleep_write_ack,
        pid_alive=lambda _p: True,
    )
    with pytest.raises(RunnerError) as e_ack:
        orch_cb._claim_and_wait_handoff(
            plan=plan_cb,
            state=st_cb,
            source_run_key=donor_b,
            run_id=f"{claimant_b}-r1",
            gpu_override=None,
        )
    assert e_ack.value.exit_code == ExitCode.GUARDRAIL
    assert "23.30" in e_ack.value.message or "Refusing ACK" in e_ack.value.message


def test_round2_issue7_resume_from_collecting_failed_or_aborted_never_enters_handoff_or_done(tmp_path: Path) -> None:
    """Round-2 #7: Resuming from COLLECTING after step failure, budget trip/abort, or incomplete steps
    MUST preserve FAILED/ABORTED and NEVER enter HANDOFF_WAIT or return DONE."""

    def _run_collecting_resume(
        subdir: str,
        *,
        steps_def: list[dict[str, Any]],
        step_statuses: dict[str, tuple[str, str | None]],
        cu_tripped: bool = False,
        recorded_target: str | None = None,
    ) -> tuple[dict[str, Any], list[bool], list[str]]:
        root = tmp_path / subdir
        rk = f"col-{subdir}-{SHA1[:12]}"
        rdir = root / "runs" / rk
        plan = parse_plan_dict(
            {
                "task": f"col-{subdir}",
                "gpu_priority": ["G4"],
                "cu_budget": 60.0,
                "max_gpu_hours": 6.0,
                "on_done": "handoff",
                "steps": steps_def,
            }
        )
        now_iso = utc_now_iso()
        st = StateStore.create_initial(
            state_path=rdir / "run_state.json",
            run_key=rk,
            task=f"col-{subdir}",
            commit_sha=SHA1,
            commit_short=SHA1[:12],
            branch=f"exp/col-{subdir}",
            dirty=False,
            patch_sha256=None,
            plan_sha256=plan.plan_sha256,
            gpu_priority=["G4"],
            cu_budget=60.0,
            max_gpu_hours=6.0,
            step_ids=[s["id"] for s in steps_def],
        )
        st.data["state"] = RunState.COLLECTING.value
        st.data["config"]["on_done"] = "handoff"
        st.data["stage0"]["status"] = "done"
        st.data["stage0"]["code_snapshot"] = {"drive_path": f"runs/{rk}/code/code-{SHA1[:12]}.tar", "sha256": "d" * 64}
        for sid, (s_stat, s_err) in step_statuses.items():
            st.data["steps"][sid]["status"] = s_stat
            st.data["steps"][sid]["last_error"] = s_err
            st.data["steps"][sid]["attempts"] = 1 if s_stat != "pending" else 0
        st.data["cu"]["tripped"] = cu_tripped
        st.data["cu"]["last_balance"] = 495.0
        if recorded_target is not None:
            st.data["teardown"]["target_state"] = recorded_target
        st.data["current"] = {
            "attempt": 1,
            "session": f"mlr-col-{subdir}-a1",
            "gpu": "G4",
            "run_id": f"{rk}-r1",
            "vm_born_at": now_iso,
        }
        st.data["attempts"] = [
            {
                "attempt": 1,
                "session": f"mlr-col-{subdir}-a1",
                "gpu": "G4",
                "acquired_at": now_iso,
                "vm_born_at": now_iso,
                "released_at": None,
                "end_reason": None,
                "cu_before": 500.0,
                "cu_after": None,
                "official_rate_per_hr": 10.0,
            }
        ]
        st.release_lock(save=True)

        # Even with an explicit runtime `set-handoff` active, failed/aborted runs MUST NOT enter HANDOFF_WAIT!
        submit_handoff_override(run_key=rk, state_root=root, window="10m", reason="must-be-ignored-on-failure")

        op = HandoffFakeOperator(gpu_sequence=["G4"])
        op.live_sessions = [{"name": f"mlr-col-{subdir}-a1", "gpu": "G4"}]
        entered_hw: list[bool] = []
        orch = RunOrchestrator(
            operator=op,  # type: ignore[arg-type]
            bridge=HandoffFakeBridge(),  # type: ignore[arg-type]
            git=FakeGitForHandoff(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
            state_root=root,
            poll_interval_s=0.0,
            settle_poll_s=0.0,
            settle_min_stable_s=0.0,
            handoff_listener_check=lambda _r, _k: True,
            fault_hook=lambda stage: entered_hw.append(True) if stage == "HANDOFF_WAIT" else None,
        )
        res = orch.run(plan, resume_state=StateStore.load(rdir / "run_state.json"), force_resume=True)
        return res, entered_hw, op.stopped_sessions

    one_step = [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"}]
    two_steps = [
        {"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"},
        {"id": "eval", "kind": "eval", "io": "quiet", "cmd": "python eval.py"},
    ]

    # Case A: Step failed -> MUST stay FAILED & tear down (no HANDOFF_WAIT!)
    res_fail, hw_fail, stopped_fail = _run_collecting_resume(
        "fail", steps_def=one_step, step_statuses={"train": ("failed", "exit_code=1")}
    )
    assert res_fail["state"] == "FAILED"
    assert hw_fail == []
    assert stopped_fail == ["mlr-col-fail-a1"]

    # Case B: Budget tripped -> MUST stay ABORTED & tear down (no HANDOFF_WAIT!)
    res_trip, hw_trip, stopped_trip = _run_collecting_resume(
        "trip", steps_def=one_step, step_statuses={"train": ("stopped", "budget soft_stop")}, cu_tripped=True
    )
    assert res_trip["state"] == "ABORTED"
    assert hw_trip == []
    assert stopped_trip == ["mlr-col-trip-a1"]

    # Case C: Incomplete required step (eval still pending) -> MUST stay FAILED & tear down (no HANDOFF_WAIT!)
    res_inc, hw_inc, stopped_inc = _run_collecting_resume(
        "inc",
        steps_def=two_steps,
        step_statuses={"train": ("done", None), "eval": ("pending", None)},
    )
    assert res_inc["state"] == "FAILED"
    assert hw_inc == []
    assert stopped_inc == ["mlr-col-inc-a1"]


def test_zero_python_imports_of_colab_operator() -> None:
    src_root = REPO_ROOT / "src" / "colab_ml_runner"
    for py_file in sorted(src_root.rglob("*.py")):
        content = py_file.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(?:from|import)\s+colab_operator\b", content, re.MULTILINE), (
            f"Forbidden Python import of colab_operator in {py_file}"
        )


# ==============================================================================
# Progressive-Disclosure SKILL.md & Doc Consistency Checks
# ==============================================================================


def test_skill_md_slimmed_with_zero_broken_links_and_gh_cli_tar_sync() -> None:
    skill_path = REPO_ROOT / "SKILL.md"
    raw = skill_path.read_bytes()
    text = raw.decode("utf-8")
    lines = text.splitlines()

    assert len(raw) <= 12 * 1024, f"SKILL.md too large: {len(raw)} bytes"
    assert len(lines) <= 120, f"SKILL.md too many lines: {len(lines)}"
    assert "extend <run_key>" in text
    assert "set-handoff <run_key>" in text
    # Issue #9: critical safety & budget/timeout sizing rules retained verbatim
    assert "untracked_vm_burn_warnings" in text
    assert "1.5" in text
    assert "2 ×" in text

    # Every relative markdown link in SKILL.md and references/*.md must resolve to an existing file
    md_files = [skill_path, *sorted((REPO_ROOT / "references").glob("*.md"))]
    link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    for md in md_files:
        body = md.read_text(encoding="utf-8")
        for target in link_re.findall(body):
            if target.startswith(("http://", "https://", "#")):
                continue
            resolved = (md.parent / target.split("#", 1)[0]).resolve()
            assert resolved.is_file(), f"Broken link {target!r} in {md}"

    # Verify sibling gh-cli/SKILL.md doc sync (.tar instead of .tar.zst)
    gh_skill = REPO_ROOT.parent / "gh-cli" / "SKILL.md"
    if gh_skill.is_file():
        gh_text = gh_skill.read_text(encoding="utf-8")
        assert "code-<commit12>.tar`" in gh_text
        assert "code-<commit12>.tar.zst" not in gh_text


# ==============================================================================
# Dual-Architect Audit Fixes: Cross-Layer Timeouts, normcase, Unconditional Env,
# Single Canonical 23.3h Constant, and Host Env Isolation
# ==============================================================================


def test_operator_adapter_timeout_budget_alignment_and_account_lock_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """High #1: outer acquire overhead >= 780s (> 660s inner `new`), stop >= 240s, and --account-lock-timeout forwarding."""
    calls: list[tuple[list[str], float]] = []

    def _fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(argv), float(kwargs["timeout"])))
        payload = {"ok": True, "cmd": "op", "data": {"session": "mlr-t-a1", "gpu": "G4"}, "duration_s": 0.01}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    assert OPERATOR_NEW_SESSION_TIMEOUT_S == 660.0
    assert ACQUIRE_SUBPROCESS_OVERHEAD_S >= 780.0
    assert ACQUIRE_SUBPROCESS_OVERHEAD_S > OPERATOR_NEW_SESSION_TIMEOUT_S
    assert STOP_SUBPROCESS_TIMEOUT_S >= 240.0

    op = OperatorAdapter(project_dir=tmp_path / "colab-operator", runner=_fake_run)

    # 1. acquire() outer timeout MUST be >= max_wait_s + 780s (strictly > 660s even when max_wait=0s)
    op.acquire(session="mlr-t-a1", priority=["G4"], max_wait="0s", account_lock_timeout="690s")
    argv0, to0 = calls[-1]
    assert to0 >= 780.0
    assert to0 > OPERATOR_NEW_SESSION_TIMEOUT_S
    assert argv0[argv0.index("--account-lock-timeout") + 1] == "690s"

    op.acquire(session="mlr-t-a1", priority=["G4"], max_wait="30m", account_lock_timeout=720)
    argv1, to1 = calls[-1]
    assert to1 >= 1800.0 + 780.0
    assert argv1[argv1.index("--account-lock-timeout") + 1] == "720"

    op.acquire(session="mlr-t-a1", priority=["G4"], max_wait="4h")
    argv2, to2 = calls[-1]
    assert to2 >= 14400.0 + 780.0
    assert "--account-lock-timeout" not in argv2

    # 2. stop() outer timeout default >= 240s, supports COLAB_MLR_STOP_TIMEOUT_S, explicit timeout_s, retries scaling,
    #    and ALWAYS clamps low overrides to >= 240s + retry budget floor (never cuts off `stop --verify` prematurely)
    op.stop("mlr-t-a1", verify=True)
    _, stop_to_default = calls[-1]
    assert stop_to_default >= 240.0

    op.stop("mlr-t-a1", verify=True, retries=8)
    _, stop_to_retries = calls[-1]
    assert stop_to_retries >= 330.0

    # Small explicit timeout_s=1 MUST be clamped to >= 240s (and >= 330s when retries=8)
    op.stop("mlr-t-a1", verify=True, timeout_s=1)
    _, stop_to_clamped_explicit = calls[-1]
    assert stop_to_clamped_explicit == STOP_SUBPROCESS_TIMEOUT_S
    assert stop_to_clamped_explicit >= 240.0

    op.stop("mlr-t-a1", verify=True, retries=8, timeout_s=1)
    _, stop_to_clamped_explicit_retries = calls[-1]
    assert stop_to_clamped_explicit_retries == 330.0

    # Small COLAB_MLR_STOP_TIMEOUT_S=60 / 60s MUST be clamped to >= 240s (and >= 330s when retries=8)
    monkeypatch.setenv("COLAB_MLR_STOP_TIMEOUT_S", "60")
    op.stop("mlr-t-a1", verify=True)
    _, stop_to_clamped_env = calls[-1]
    assert stop_to_clamped_env == STOP_SUBPROCESS_TIMEOUT_S
    assert stop_to_clamped_env >= 240.0

    monkeypatch.setenv("COLAB_MLR_STOP_TIMEOUT_S", "60s")
    op.stop("mlr-t-a1", verify=True, retries=8)
    _, stop_to_clamped_env_retries = calls[-1]
    assert stop_to_clamped_env_retries == 330.0

    monkeypatch.setenv("COLAB_MLR_STOP_TIMEOUT_S", "5m")
    op.stop("mlr-t-a1", verify=True)
    _, stop_to_env = calls[-1]
    assert stop_to_env == 300.0

    op.stop("mlr-t-a1", verify=True, timeout_s=420.0)
    _, stop_to_explicit = calls[-1]
    assert stop_to_explicit == 420.0


def test_ledger_scope_path_normalization_preserves_case_on_case_sensitive_normcase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Medium #4a: ledger path normalization uses os.path.normcase (never unconditional .lower())."""
    state_root = tmp_path / "state"
    upper_cfg = str(tmp_path / "Track.json")
    lower_cfg = str(tmp_path / "track.json")

    def _seed(rk: str, cfg_path: str) -> None:
        rdir = state_root / "runs" / rk
        st = StateStore.create_initial(
            state_path=rdir / "run_state.json",
            run_key=rk,
            task=rk.split("-")[0],
            commit_sha="1" * 40,
            commit_short="111111111111",
            branch="exp/case",
            dirty=False,
            patch_sha256=None,
            plan_sha256="a" * 64,
            gpu_priority=["G4"],
            cu_budget=20.0,
            max_gpu_hours=2.0,
            step_ids=["train"],
            colab_config=cfg_path,
            account_id="acct_case",
        )
        st.data["state"] = RunState.RUNNING.value
        st.data["current"] = {"attempt": 1, "session": f"mlr-{rk}-a1", "gpu": "G4", "run_id": f"{rk}-r1"}
        st.save()

    _seed("sib-upper-111111111111", upper_cfg)
    _seed("sib-lower-222222222222", lower_cfg)

    # Simulate Linux case-sensitive filesystem: os.path.normcase is identity
    monkeypatch.setattr(os.path, "normcase", lambda p: p)
    assert _normalize_scope_path(upper_cfg) != _normalize_scope_path(lower_cfg)
    found_linux = discover_sibling_colab_configs(
        state_root,
        current_run_key="main-aabbccddeeff",
        colab_config=str(tmp_path / "other.json"),
        account_id="acct_case",
    )
    assert {Path(p).name for p in found_linux} == {"Track.json", "track.json"}

    # Even when own_cfg is Track.json on Linux, sibling track.json MUST NOT be dropped
    found_linux_own = discover_sibling_colab_configs(
        state_root,
        current_run_key="main-aabbccddeeff",
        colab_config=upper_cfg,
        account_id="acct_case",
    )
    assert [Path(p).name for p in found_linux_own] == ["track.json"]

    # Simulate Windows case-insensitive filesystem: os.path.normcase lowercases
    monkeypatch.setattr(os.path, "normcase", lambda p: str(p).lower())
    assert _normalize_scope_path(upper_cfg) == _normalize_scope_path(lower_cfg)
    found_win = discover_sibling_colab_configs(
        state_root,
        current_run_key="main-aabbccddeeff",
        colab_config=str(tmp_path / "other.json"),
        account_id="acct_case",
    )
    assert len(found_win) == 1


def test_build_acquire_sibling_kwargs_unconditionally_forwards_explicit_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Medium #4b: explicit COLAB_MLR_SIBLING_RECHECK / ACCOUNT_LOCK / ACCOUNT_LOCK_TIMEOUT forward even with 0 discovered siblings."""
    state_root = tmp_path / "state"
    custom_lock = str(tmp_path / "locks" / "explicit.lock")

    op = RichFakeOperator(gpu_sequence=["G4"])
    bridge = RichFakeBridge()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=state_root,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )

    # 1. With NO siblings discovered and ONLY recheck + lock_timeout set -> both forwarded unconditionally
    monkeypatch.setenv("COLAB_MLR_SIBLING_RECHECK", "7s")
    monkeypatch.setenv("COLAB_MLR_ACCOUNT_LOCK_TIMEOUT", "12m")
    st_probe = StateStore.create_initial(
        state_path=state_root / "runs" / "probe-111111111111" / "run_state.json",
        run_key="probe-111111111111",
        task="probe",
        commit_sha="1" * 40,
        commit_short="111111111111",
        branch="exp/probe",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["G4"],
        cu_budget=20.0,
        max_gpu_hours=2.0,
        step_ids=["train"],
    )
    kw_no_lock = orch._build_acquire_sibling_kwargs(st_probe)
    assert kw_no_lock == {"sibling_recheck": "7s", "account_lock_timeout": "12m"}
    assert "sibling_configs" not in kw_no_lock
    assert "account_lock" not in kw_no_lock

    # 2. Full orchestrator run with all three explicit overrides & zero siblings forwards them to operator.acquire()
    monkeypatch.setenv("COLAB_MLR_ACCOUNT_LOCK", custom_lock)
    plan = parse_plan_dict(
        {
            "task": "explicit-env",
            "gpu_priority": ["G4"],
            "cu_budget": 20.0,
            "max_gpu_hours": 2.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert len(op.acquire_calls) == 1
    acq_kw = op.acquire_calls[0]
    assert "sibling_configs" not in acq_kw
    assert acq_kw["sibling_recheck"] == "7s"
    assert acq_kw["account_lock"] == custom_lock
    assert acq_kw["account_lock_timeout"] == "12m"


def test_single_canonical_rotation_ceiling_constant_and_env_isolation(tmp_path: Path) -> None:
    """Medium #4c & #6: single canonical 23.3h constant across modules and autouse COLAB_MLR_* env isolation."""
    import colab_ml_runner.plan as plan_mod
    import colab_ml_runner.steps as steps_mod

    assert HARD_SESSION_ROTATION_CEILING_H == 23.3
    assert HARD_ROTATION_CEILING_HOURS == HARD_SESSION_ROTATION_CEILING_H
    assert steps_mod.HARD_SESSION_ROTATION_CEILING_H == HARD_SESSION_ROTATION_CEILING_H
    assert plan_mod.HARD_SESSION_ROTATION_CEILING_H == HARD_SESSION_ROTATION_CEILING_H

    # AST scan across src/colab_ml_runner/: numeric literal 23.3 MUST exist ONLY in handoff.py
    src_root = REPO_ROOT / "src" / "colab_ml_runner"
    files_with_23_3_literal: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, float) and abs(node.value - 23.3) < 1e-9:
                files_with_23_3_literal.append(py_file.relative_to(src_root).as_posix())
    assert files_with_23_3_literal == ["handoff.py"]

    # Autouse env isolation fixture guarantees no host COLAB_MLR_* vars leak into tests
    for env_var in _ISOLATED_MLR_ENV_VARS:
        assert env_var not in os.environ

    # With isolated env and empty state_root, _build_acquire_sibling_kwargs returns {}
    state_root = tmp_path / "iso_state"
    st = StateStore.create_initial(
        state_path=state_root / "runs" / "iso-111111111111" / "run_state.json",
        run_key="iso-111111111111",
        task="iso",
        commit_sha="1" * 40,
        commit_short="111111111111",
        branch="exp/iso",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["G4"],
        cu_budget=20.0,
        max_gpu_hours=2.0,
        step_ids=["train"],
    )
    orch = RunOrchestrator(
        operator=RichFakeOperator(gpu_sequence=["G4"]),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=state_root,
    )
    assert orch._build_acquire_sibling_kwargs(st) == {}
