"""Tests for concurrency-aware dual-track CU attribution, sibling sharing, global guardrails, and resume continuity."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from colab_ml_runner import cli as mlr_cli
from colab_ml_runner.cli import app
from colab_ml_runner.ledger import (
    CULedger,
    discover_live_sibling_runs,
    evaluate_budget,
    resolve_clean_acquire_rate,
    resolve_effective_vm_rate,
    resolve_min_account_balance,
    resolve_prior_gpu_rate,
)
from colab_ml_runner.observability import diagnose_run
from colab_ml_runner.plan import parse_plan_dict
from colab_ml_runner.stages import RunOrchestrator
from colab_ml_runner.state import RunState, StateStore
from colab_ml_runner.telemetry import safe_upsert_telemetry

from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator, _make_clock

cli_runner = CliRunner()


def test_h100_joining_mid_run_does_not_false_kill_solo_5h_l4(tmp_path: Path) -> None:
    """5h solo L4 (13.65 CU) + 1h concurrent H100 (account rate jumps to 19.23 CU/hr) must NOT trip 20 CU L4 budget."""
    plan = parse_plan_dict(
        {
            "task": "l4-safe",
            "gpu_priority": ["L4"],
            "cu_budget": 20.0,
            "max_gpu_hours": 10.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py", "timeout_min": 600}],
        }
    )
    t = [0.0]

    def clk() -> float:
        return t[0]

    def slp(s: float) -> None:
        t[0] += 3600.0  # 1 hour per poll

    class _L4ThenH100Op(RichFakeOperator):
        def acquire(self, **kwargs: Any) -> dict[str, Any]:
            res = super().acquire(**kwargs)
            res["usage_before"] = {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0}
            res["usage_after"] = {"balance": 1000.0, "rate_per_hr": 2.73, "active_assignments": 1}
            return res

    op = _L4ThenH100Op(
        gpu_sequence=["L4"],
        progress_script=[
            {"state": "running"},  # t=0h
            {"state": "running"},  # t=1h
            {"state": "running"},  # t=2h
            {"state": "running"},  # t=3h
            {"state": "running"},  # t=4h
            {"state": "running"},  # t=5h
            {"state": "running"},  # t=6h (H100 joined!)
            {"state": "exited", "exit_code": 0},
        ],
        usage_script=[
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
            {"balance": 1000.0, "rate_per_hr": 2.73, "active_assignments": 1},  # poll 1 (0h)
            {"balance": 997.27, "rate_per_hr": 2.73, "active_assignments": 1},  # poll 2 (1h)
            {"balance": 994.54, "rate_per_hr": 2.73, "active_assignments": 1},  # poll 3 (2h)
            {"balance": 991.81, "rate_per_hr": 2.73, "active_assignments": 1},  # poll 4 (3h)
            {"balance": 989.08, "rate_per_hr": 2.73, "active_assignments": 1},  # poll 5 (4h)
            {"balance": 986.35, "rate_per_hr": 2.73, "active_assignments": 1},  # poll 6 (5h -> 13.65 CU)
            # Hour 6: external H100 (16.50 CU/hr) joins! Account drops 19.23 CU in 1h!
            {"balance": 967.12, "rate_per_hr": 19.23, "active_assignments": 2},  # poll 7 (6h -> own 16.38 < 20!)
            {"balance": 967.12, "rate_per_hr": 16.50, "active_assignments": 1},  # settle
        ],
    )
    warnings: list[str] = []
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=3600.0,
        settle_poll_s=0.0,
        sleep_fn=slp,
        clock_fn=clk,
        status_callback=warnings.append,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    st = StateStore.load(tmp_path / "runs" / "l4-safe-aabbccddeeff" / "run_state.json")
    # Own attributed CU is ~6h * 2.73 = 16.38 CU (NOT 19.23 * 6h = 115.38 CU or 32.88 account_delta!)
    assert st.data["cu"]["consumed_own_est"] == pytest.approx(16.38, abs=0.05)
    assert st.data["cu"]["account_delta_total"] == pytest.approx(32.88, abs=0.05)
    assert st.data["cu"]["tripped"] is False
    # Clean official_rate_per_hr was NOT polluted by 19.23
    assert st.data["attempts"][0]["official_rate_per_hr"] == pytest.approx(2.73, abs=0.01)
    # Untracked external H100 triggered warning!
    assert st.data["cu"]["untracked_vm_burn_warnings"] >= 1
    assert any("untracked_vm_burn_warning" in w for w in warnings)

    # status --json and diagnose --json expose both cu_own_est and account_delta side-by-side
    st_cli = cli_runner.invoke(app, ["status", "l4-safe-aabbccddeeff", "--state-dir", str(tmp_path), "--json"])
    assert st_cli.exit_code == 0, st_cli.stdout
    st_payload = json.loads(st_cli.stdout)["data"]
    assert st_payload["cu"]["cu_own_est"] == pytest.approx(16.38, abs=0.05)
    assert st_payload["cu"]["account_delta"] == pytest.approx(32.88, abs=0.05)
    assert st_payload["cu"]["untracked_vm_burn_warnings"] >= 1

    diag = diagnose_run(tmp_path / "runs" / "l4-safe-aabbccddeeff")
    assert diag["cu"]["cu_own_est"] == pytest.approx(16.38, abs=0.05)
    assert diag["cu"]["account_delta"] == pytest.approx(32.88, abs=0.05)
    assert diag["cu"]["mode"] == "per_vm"
    assert diag["cu"]["untracked_vm_burn_warnings"] >= 1


def test_queue_wait_sibling_burn_is_excluded_from_cu_before(tmp_path: Path) -> None:
    """cu_before must be recorded at `acquired` moment (usage_after), not `acquire_start` (usage_before)."""
    plan = parse_plan_dict(
        {
            "task": "qwait",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 4.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )

    class _QueueBurnOp(RichFakeOperator):
        def acquire(self, **kwargs: Any) -> dict[str, Any]:
            res = super().acquire(**kwargs)
            # Sibling burned 15 CU during queue wait (1000.0 -> 985.0); sibling finished right before we got card
            res["usage_before"] = {"balance": 1000.0, "rate_per_hr": 2.73, "active_assignments": 1}
            res["usage_after"] = {"balance": 985.0, "rate_per_hr": 1.32, "active_assignments": 1}
            return res

        def stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
            self.stopped_sessions.append(session)
            return {
                "session": session,
                "stopped": True,
                "verified": True,
                "usage_after": {"balance": 983.0, "rate_per_hr": 0.0, "active_assignments": 0},
            }

    op = _QueueBurnOp(
        gpu_sequence=["T4"],
        progress_script=[{"state": "exited", "exit_code": 0}],
        usage_script=[
            {"balance": 1000.0, "rate_per_hr": 2.73, "active_assignments": 1},  # preflight
            {"balance": 1000.0, "rate_per_hr": 2.73, "active_assignments": 1},  # acquire_start
            {"balance": 983.0, "rate_per_hr": 0.0, "active_assignments": 0},  # settle 1
            {"balance": 983.0, "rate_per_hr": 0.0, "active_assignments": 0},  # settle 2
        ],
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    st = StateStore.load(tmp_path / "runs" / "qwait-aabbccddeeff" / "run_state.json")
    assert st.data["attempts"][0]["cu_before"] == 985.0
    ledger = CULedger(tmp_path / "runs" / "qwait-aabbccddeeff" / "cu_ledger.jsonl", "qwait-aabbccddeeff")
    att_sum = ledger.summarize_attempts()[0]
    assert att_sum["before"] == 985.0
    assert att_sum["after"] == 983.0
    assert att_sum["consumed"] == 2.0


def test_stepped_colab_billing_lag_does_not_double_count(tmp_path: Path) -> None:
    """9 polls of 0 balance drop + 10th poll dropping full 2.73 CU must total 2.73 CU, never ~5.2 CU."""
    plan = parse_plan_dict(
        {
            "task": "stepped",
            "gpu_priority": ["L4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 4.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    t = [0.0]

    def clk() -> float:
        return t[0]

    def slp(s: float) -> None:
        t[0] += 360.0  # 0.1h per poll

    class _SteppedOp(RichFakeOperator):
        def acquire(self, **kwargs: Any) -> dict[str, Any]:
            res = super().acquire(**kwargs)
            res["usage_before"] = {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0}
            res["usage_after"] = {"balance": 1000.0, "rate_per_hr": 2.73, "active_assignments": 1}
            return res

    # 11 polls (0.0h .. 1.0h): balance stays 1000.0 for polls 1..10, then jumps -2.73 on poll 11!
    usage_seq = [
        {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
        {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
    ]
    for _ in range(10):
        usage_seq.append({"balance": 1000.0, "rate_per_hr": 2.73, "active_assignments": 1})
    usage_seq.append({"balance": 997.27, "rate_per_hr": 2.73, "active_assignments": 1})
    usage_seq.extend(
        [
            {"balance": 997.27, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 997.27, "rate_per_hr": 0.0, "active_assignments": 0},
        ]
    )
    op = _SteppedOp(
        gpu_sequence=["L4"],
        progress_script=[{"state": "running"}] * 11 + [{"state": "exited", "exit_code": 0}],
        usage_script=usage_seq,
    )
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=360.0,
        settle_poll_s=0.0,
        sleep_fn=slp,
        clock_fn=clk,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    st = StateStore.load(tmp_path / "runs" / "stepped-aabbccddeeff" / "run_state.json")
    assert st.data["cu"]["consumed_own_est"] == pytest.approx(2.73, abs=0.02)
    assert st.data["cu"]["consumed_total"] == pytest.approx(2.73, abs=0.02)


def test_same_account_sibling_dynamic_pricing_conservation_and_cross_account_isolation(tmp_path: Path) -> None:
    """track_a_mlr.json & track_b_mlr.json share same default account scope for Tier 2 conservation; explicit account_id isolates distinct Google accounts; telemetry per_gpu median is live; rate_anomaly degrades Tier 2 to Tier 3."""
    track_a = tmp_path / "track_a_mlr.json"
    track_b = tmp_path / "track_b_mlr.json"
    track_other = tmp_path / "acct_b.json"
    for p in (track_a, track_b, track_other):
        p.write_text("{}", encoding="utf-8")

    # P1 #3: Write a clean settled T4 telemetry record (1.32 CU/hr) and verify resolve_prior_gpu_rate hits `per_gpu`!
    safe_upsert_telemetry(
        tmp_path,
        {
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "run_key": "hist-t4-000000000000",
            "attempt": 1,
            "gpu": "T4",
            "gpu_hours": 1.0,
            "cu_burned": 1.32,
            "cu_per_hr": 1.32,
            "official_rate_per_hr": 1.32,
            "settled": True,
            "contaminated": False,
            "outcome": "done",
        },
    )
    t4_prior, t4_prior_src = resolve_prior_gpu_rate("T4", state_root=tmp_path)
    assert t4_prior == pytest.approx(1.32, abs=0.01)
    assert t4_prior_src.startswith("telemetry:")

    # Seed active sibling on track_b_mlr.json (same default Google account as track_a_mlr.json!)
    sib_same_acct = StateStore.create_initial(
        state_path=tmp_path / "runs" / "sib-t4-111111111111" / "run_state.json",
        run_key="sib-t4-111111111111",
        task="sib-t4",
        commit_sha="1" * 40,
        commit_short="1" * 12,
        branch="exp/sib",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["T4"],
        cu_budget=20.0,
        max_gpu_hours=4.0,
        step_ids=["s1"],
        colab_config=str(track_b),
    )
    sib_same_acct.data["state"] = RunState.RUNNING.value
    sib_same_acct.data["current"] = {
        "attempt": 1,
        "session": "mlr-sib-t4-a1",
        "gpu": "T4",
        "run_id": "sib-t4-111111111111",
    }
    sib_same_acct.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-sib-t4-a1",
            "gpu": "T4",
            "acquired_at": "2026-12-13T00:00:00Z",
            "released_at": None,
            "end_reason": None,
            "cu_before": 1000.0,
            "cu_after": None,
            "official_rate_per_hr": 1.32,
        }
    ]
    sib_same_acct.save()

    # Seed active run on DIFFERENT explicit Google account_id="acct_alt" -> MUST be isolated!
    sib_other_acct = StateStore.create_initial(
        state_path=tmp_path / "runs" / "other-h100-222222222222" / "run_state.json",
        run_key="other-h100-222222222222",
        task="other-h100",
        commit_sha="2" * 40,
        commit_short="2" * 12,
        branch="exp/other",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["H100"],
        cu_budget=50.0,
        max_gpu_hours=4.0,
        step_ids=["s1"],
        colab_config=str(track_other),
        account_id="acct_alt",
    )
    sib_other_acct.data["state"] = RunState.RUNNING.value
    sib_other_acct.data["current"] = {
        "attempt": 1,
        "session": "mlr-other-a1",
        "gpu": "H100",
        "run_id": "other-h100-222222222222",
    }
    sib_other_acct.save()

    # 1. P0 #2: track_a_mlr.json & track_b_mlr.json auto-discover each other, while acct_alt is strictly excluded!
    found = discover_live_sibling_runs(tmp_path, current_run_key="me-l4", colab_config=str(track_a))
    assert [s["run_key"] for s in found] == ["sib-t4-111111111111"]
    found_alt = discover_live_sibling_runs(
        tmp_path, current_run_key="me-alt", colab_config=str(track_a), account_id="acct_alt"
    )
    assert [s["run_key"] for s in found_alt] == ["other-h100-222222222222"]

    # 2. Dynamic pricing +25%: L4(2.73) + T4(1.32) = 4.05 -> Google raises +25% to 5.0625 (<= 1.35x -> Tier 2!)
    rate_l4, src_l4, meta_l4 = resolve_effective_vm_rate(
        gpu="L4",
        account_rate=5.0625,
        active_assignments=2,
        attempt_measured_rate=2.73,
        state_root=tmp_path,
        current_run_key="me-l4",
        colab_config=str(track_a),
    )
    assert src_l4 == "sibling_share(n=2)"
    assert rate_l4 == pytest.approx(5.0625 * (2.73 / 4.05), abs=0.001)
    assert meta_l4["untracked_warning"] is None

    # 3. Clean acquire Δrate gating: accepts +1.32 for T4 (within 0.5x..2.5x of 1.17), rejects +18.0 (simultaneous H100!)
    ok_delta, ok_src = resolve_clean_acquire_rate(
        "T4",
        usage_before={"rate_per_hr": 2.73, "active_assignments": 1},
        usage_after={"rate_per_hr": 4.05, "active_assignments": 2},
    )
    assert ok_delta == pytest.approx(1.32, abs=0.001)
    assert ok_src == "acquire_delta"

    bad_delta, bad_src = resolve_clean_acquire_rate(
        "T4",
        usage_before={"rate_per_hr": 2.73, "active_assignments": 1},
        usage_after={"rate_per_hr": 20.73, "active_assignments": 2},
    )
    assert bad_delta is None
    assert bad_src == "untrusted_concurrent"

    # 4. P1 #4: Rate anomaly (account_rate=12.0 > 4.05*1.35+1.0) MUST degrade Tier 2 -> Tier 3 (keep L4=2.73, NOT inflate!)
    anom_rate, anom_src, meta_anom = resolve_effective_vm_rate(
        gpu="L4",
        account_rate=12.0,
        active_assignments=2,
        attempt_measured_rate=2.73,
        state_root=tmp_path,
        current_run_key="me-l4",
        colab_config=str(track_a),
    )
    assert anom_rate == pytest.approx(2.73, abs=0.001)
    assert anom_src == "attempt_measured"
    assert meta_anom["untracked_warning"] is not None
    assert meta_anom["untracked_warning"]["reason"] == "rate_exceeds_known_sum"


def test_min_account_balance_and_account_delta_cap_soft_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Global account safety floor (min_account_balance) and optional account_delta_cap trigger soft_stop."""
    monkeypatch.setenv("COLAB_MLR_MIN_BALANCE", "60.0")
    assert resolve_min_account_balance(None) == 60.0
    assert resolve_min_account_balance(25.0) == 25.0
    assert resolve_min_account_balance(0.0) == 0.0

    # Unit check: account_delta_cap trips soft_stop even when cu_own_est is tiny
    dec_cap = evaluate_budget(
        cu_budget=50.0,
        balance_start=1000.0,
        balance_now=970.0,
        rate_per_hr=2.73,
        elapsed_hours=0.5,
        integrated_cu=1.365,
        attempt_contaminated=True,
        cu_budget_mode="per_vm",
        min_account_balance=50.0,
        account_delta_cap=25.0,
    )
    assert dec_cap.action == "soft_stop"
    assert dec_cap.reason == "account_delta_cap"
    assert dec_cap.consumed_own_est == pytest.approx(1.365, abs=0.01)
    assert dec_cap.account_delta == pytest.approx(30.0, abs=0.01)

    # End-to-end orchestrator check: balance hits 48.0 <= 50.0 default floor -> soft_stop & ABORTED
    monkeypatch.delenv("COLAB_MLR_MIN_BALANCE", raising=False)
    plan = parse_plan_dict(
        {
            "task": "floor-stop",
            "gpu_priority": ["L4"],
            "cu_budget": 30.0,
            "max_gpu_hours": 4.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )

    class _LowBalOp(RichFakeOperator):
        def acquire(self, **kwargs: Any) -> dict[str, Any]:
            res = super().acquire(**kwargs)
            res["usage_before"] = {"balance": 55.0, "rate_per_hr": 0.0, "active_assignments": 0}
            res["usage_after"] = {"balance": 55.0, "rate_per_hr": 2.73, "active_assignments": 1}
            return res

    op = _LowBalOp(
        gpu_sequence=["L4"],
        progress_script=[{"state": "running"}],
        usage_script=[
            {"balance": 55.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
            {"balance": 55.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
            {"balance": 48.0, "rate_per_hr": 19.23, "active_assignments": 2},  # hits <= 50.0 floor!
            {"balance": 48.0, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 48.0, "rate_per_hr": 0.0, "active_assignments": 0},
        ],
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "ABORTED"
    assert len(op.killed_jobs) == 1
    st = StateStore.load(tmp_path / "runs" / "floor-stop-aabbccddeeff" / "run_state.json")
    assert st.data["cu"]["tripped"] is True
    assert st.data["cu"]["trip_reason"] == "min_account_balance"


def test_resume_continues_integrated_cu_seamlessly_across_process_restart(tmp_path: Path) -> None:
    """Resuming a live VM continues integrating from persisted `current_attempt_integrated_cu` + `last_check_ts`."""
    plan = parse_plan_dict(
        {
            "task": "rescu",
            "gpu_priority": ["L4"],
            "cu_budget": 30.0,
            "max_gpu_hours": 10.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py", "resumable": True}],
        }
    )
    run_key = "rescu-aabbccddeeff"
    st = StateStore.create_initial(
        state_path=tmp_path / "runs" / run_key / "run_state.json",
        run_key=run_key,
        task="rescu",
        commit_sha="aabbccddeeff00112233445566778899aabbccdd",
        commit_short="aabbccddeeff",
        branch="exp/rescu",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["L4"],
        cu_budget=30.0,
        max_gpu_hours=10.0,
        step_ids=["s1"],
    )
    now_utc = datetime.now(timezone.utc)
    acquired_iso = (now_utc - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    last_chk_iso = (now_utc - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    st.data["state"] = RunState.RUNNING.value
    st.data["stage0"]["status"] = "done"
    st.data["current"] = {
        "attempt": 1,
        "session": "mlr-rescu-a1",
        "gpu": "L4",
        "run_id": run_key,
        "active_job": "step-s1-a1",
        "active_step": "s1",
    }
    st.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-rescu-a1",
            "gpu": "L4",
            "acquired_at": acquired_iso,
            "released_at": None,
            "end_reason": None,
            "cu_before": 1000.0,
            "cu_after": None,
            "official_rate_per_hr": 2.73,
        }
    ]
    # Persisted prior 2h of concurrent L4 = 5.46 CU, last check was 1h ago
    st.data["cu"].update(
        {
            "current_attempt_num": 1,
            "current_attempt_integrated_cu": 5.46,
            "current_attempt_contaminated": True,
            "last_check_ts": last_chk_iso,
            "consumed_own_est": 5.46,
            "consumed_total": 5.46,
        }
    )
    st.release_lock(save=True)

    op = RichFakeOperator(
        gpu_sequence=["L4"],
        live_sessions=[{"name": "mlr-rescu-a1"}],
        progress_script=[{"state": "running"}, {"state": "exited", "exit_code": 0}],
        usage_script=[
            # Reattached poll: 1h elapsed since last_check_ts while concurrent H100 ran!
            {"balance": 950.0, "rate_per_hr": 19.23, "active_assignments": 2},
            {"balance": 950.0, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 950.0, "rate_per_hr": 0.0, "active_assignments": 0},
        ],
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan, resume_state=st)
    assert res["state"] == "DONE"
    st_after = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    # 5.46 (persisted before restart) + 1.0h * 2.73 = 8.19 CU (continuous, no reset, no double-count!)
    assert st_after.data["cu"]["consumed_own_est"] == pytest.approx(8.19, abs=0.05)
    assert st_after.data["cu"]["account_delta_total"] == pytest.approx(50.0, abs=0.05)


def test_untracked_vm_burn_warning_is_cooldown_throttled_and_manual_abort_preserves_own_est(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #5: Repeated 30s polls with same external VM emit 1 warning per cooldown window; P2 #6: manual abort under concurrent per_vm preserves cu_own_est."""
    plan = parse_plan_dict(
        {
            "task": "throttle",
            "gpu_priority": ["L4"],
            "cu_budget": 30.0,
            "max_gpu_hours": 4.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    t = [0.0]

    def clk() -> float:
        return t[0]

    def slp(s: float) -> None:
        t[0] += 30.0

    class _ExtVmOp(RichFakeOperator):
        def acquire(self, **kwargs: Any) -> dict[str, Any]:
            res = super().acquire(**kwargs)
            res["usage_before"] = {"balance": 1000.0, "rate_per_hr": 16.50, "active_assignments": 1}
            res["usage_after"] = {"balance": 1000.0, "rate_per_hr": 19.23, "active_assignments": 2}
            return res

    # 5 consecutive 30s polls (0s, 30s, 60s, 90s, 120s) with cooldown report_every_s=900 -> MUST emit only 1 warning!
    op = _ExtVmOp(
        gpu_sequence=["L4"],
        progress_script=[{"state": "running"}] * 5 + [{"state": "exited", "exit_code": 0}],
        usage_script=[
            {"balance": 1000.0, "rate_per_hr": 16.50, "active_assignments": 1},  # preflight
            {"balance": 1000.0, "rate_per_hr": 16.50, "active_assignments": 1},  # acquire_start
            *[{"balance": 999.0, "rate_per_hr": 19.23, "active_assignments": 2}] * 5,
            {"balance": 999.0, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 999.0, "rate_per_hr": 0.0, "active_assignments": 0},
        ],
    )
    warnings: list[str] = []
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=30.0,
        report_every_s=900.0,
        settle_poll_s=0.0,
        sleep_fn=slp,
        clock_fn=clk,
        status_callback=warnings.append,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    st = StateStore.load(tmp_path / "runs" / "throttle-aabbccddeeff" / "run_state.json")
    assert st.data["cu"]["untracked_vm_burn_warnings"] == 1
    assert st.data["cu"]["untracked_vm_burn_active"] is True
    assert sum(1 for w in warnings if "untracked_vm_burn_warning" in w) == 1
    lg = CULedger(tmp_path / "runs" / "throttle-aabbccddeeff" / "cu_ledger.jsonl", "throttle-aabbccddeeff")
    assert sum(1 for e in lg.read_events() if e.get("event") == "untracked_vm_burn_warning") == 1

    # P2 #6: Manual `abort --force` on a concurrent per_vm run must preserve cu_own_est (5.46) instead of overwriting with raw account_delta (25.0)!
    abort_key = "abconc-aabbccddeeff"
    ab_st = StateStore.create_initial(
        state_path=tmp_path / "runs" / abort_key / "run_state.json",
        run_key=abort_key,
        task="abconc",
        commit_sha="aabbccddeeff00112233445566778899aabbccdd",
        commit_short="aabbccddeeff",
        branch="exp/abconc",
        dirty=False,
        patch_sha256=None,
        plan_sha256="c" * 64,
        gpu_priority=["L4"],
        cu_budget=30.0,
        max_gpu_hours=4.0,
        step_ids=["s1"],
        cu_budget_mode="per_vm",
    )
    ab_st.data["state"] = RunState.RUNNING.value
    ab_st.data["current"] = {"attempt": 1, "session": "mlr-abconc-a1", "gpu": "L4", "run_id": abort_key, "active_job": "step-s1-a1"}
    ab_st.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-abconc-a1",
            "gpu": "L4",
            "acquired_at": "2026-12-13T00:00:00Z",
            "released_at": None,
            "end_reason": None,
            "cu_before": 1000.0,
            "cu_after": None,
            "official_rate_per_hr": 2.73,
        }
    ]
    ab_st.data["cu"].update(
        {
            "mode": "per_vm",
            "consumed_own_est": 5.46,
            "consumed_total": 5.46,
            "contaminated": True,
            "current_attempt_contaminated": True,
        }
    )
    ab_st.release_lock(save=True)
    ab_lg = CULedger(tmp_path / "runs" / abort_key / "cu_ledger.jsonl", abort_key)
    ab_lg.append("acquired", attempt=1, session="mlr-abconc-a1", gpu="L4", balance=1000.0, rate_per_hr=19.23, active_assignments=2, own_sessions=1)

    class _AbortOp:
        def __init__(self, **_: Any) -> None:
            pass

        def job_kill(self, **_: Any) -> dict[str, Any]:
            return {"killed": True}

        def stop(self, session: str, **_: Any) -> dict[str, Any]:
            return {
                "stopped": True,
                "verified": True,
                "usage_after": {"balance": 975.0, "rate_per_hr": 0.0, "active_assignments": 0},
            }

        def usage(self) -> dict[str, Any]:
            return {"balance": 975.0, "rate_per_hr": 0.0, "active_assignments": 0}

    monkeypatch.setattr(mlr_cli, "OperatorAdapter", _AbortOp)
    ab_res = cli_runner.invoke(app, ["abort", abort_key, "--force", "--state-dir", str(tmp_path), "--json"])
    assert ab_res.exit_code == 0, ab_res.stdout
    reloaded = StateStore.load(tmp_path / "runs" / abort_key / "run_state.json")
    assert reloaded.data["cu"]["consumed_own_est"] == pytest.approx(5.46, abs=0.01)
    assert reloaded.data["cu"]["consumed_total"] == pytest.approx(5.46, abs=0.01)
    assert reloaded.data["cu"]["consumed_prior_attempts"] == pytest.approx(5.46, abs=0.01)
    assert reloaded.data["cu"]["account_delta_total"] == pytest.approx(25.0, abs=0.01)
