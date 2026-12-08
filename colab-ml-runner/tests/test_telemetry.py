"""Comprehensive unit tests for persistent sliding-window telemetry (telemetry.jsonl)."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from colab_ml_runner.cli import app
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.ledger import CULedger
from colab_ml_runner.plan import parse_plan_dict
from colab_ml_runner.stages import RunOrchestrator
from colab_ml_runner.state import RunState, StateStore
from colab_ml_runner.telemetry import (
    backfill_telemetry,
    read_telemetry_records,
    safe_upsert_telemetry,
    summarize_telemetry,
    telemetry_path,
    upsert_telemetry,
    upsert_telemetry_batch,
)

from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator, _make_clock


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# 1. Atomic write, idempotent upsert, corrupt line tolerance, safe_upsert error isolation, CPU exclusion
def test_telemetry_atomic_upsert_corrupt_lines_cpu_exclusion_and_best_effort(tmp_path: Path) -> None:
    tpath = telemetry_path(tmp_path)
    tpath.write_text('not-valid-json\n{"gpu": "CPU", "run_key": "r0", "attempt": 1}\n', encoding="utf-8")

    # CPU is excluded
    assert upsert_telemetry(tmp_path, {"run_key": "prep-1", "attempt": 0, "gpu": "CPU", "outcome": "done"}) is False

    # Initial acquired record
    now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
    assert (
        upsert_telemetry(
            tmp_path,
            {
                "ts": _iso(now),
                "run_key": "exp-1",
                "attempt": 1,
                "gpu": "A100",
                "nvidia_smi": "NVIDIA A100-SXM4-40GB",
                "queue_wait_s": 300.0,
                "official_rate_per_hr": 9.59,
                "settled": False,
                "outcome": "acquired",
            },
            now=now,
        )
        is True
    )
    # Upsert same (run_key, attempt, gpu) with settled billing info
    assert (
        upsert_telemetry(
            tmp_path,
            {
                "ts": _iso(now + timedelta(hours=2)),
                "run_key": "exp-1",
                "attempt": 1,
                "gpu": "A100",
                "gpu_hours": 2.0,
                "cu_burned": 19.18,
                "cu_per_hr": 9.59,
                "settled": True,
                "outcome": "done",
            },
            now=now,
        )
        is True
    )
    # Re-upserting settled=False must NOT roll back settled=True
    upsert_telemetry(
        tmp_path,
        {"ts": _iso(now), "run_key": "exp-1", "attempt": 1, "gpu": "A100", "settled": False, "outcome": "acquired"},
        now=now,
    )

    recs = read_telemetry_records(tpath)
    assert len(recs) == 1
    r = recs[0]
    assert r["gpu_variant"] == "A100-40G"
    assert r["queue_wait_s"] == 300.0
    assert r["settled"] is True
    assert r["outcome"] == "done"
    assert r["cu_per_hr"] == 9.59

    # safe_upsert_telemetry must NEVER raise even on disk failure
    with patch("colab_ml_runner.telemetry.upsert_telemetry", side_effect=OSError("disk full")):
        assert safe_upsert_telemetry(tmp_path, {"run_key": "x", "attempt": 1, "gpu": "G4"}) is False


# 2. Tiered --unlock deduction (48m total - 45m unlock = 3m effective queue wait) + censored timeout hook
def test_telemetry_unlock_deduction_and_censored_timeout_hooks(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "unlock-tel",
            "cu_budget": 100.0,
            "max_gpu_hours": 10.0,
            "gpu": {
                "profiles": {
                    "train": {
                        "tiers": [
                            {"gpus": ["G4"], "from_min": 0},
                            {"gpus": ["A100"], "from_min": 45},
                        ],
                        "max_wait_min": 60,
                        "on_exhausted": "ask",
                    }
                }
            },
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi", "gpu_profile": "train"}],
        }
    )

    # Case A: Acquire A100 at 48m -> effective queue_wait_s = 3m (180s), unlock_s = 2700s
    clk = [0.0]

    class _UnlockAcqOp(RichFakeOperator):
        def acquire(self, **kwargs: Any) -> dict[str, Any]:
            clk[0] += 48.0 * 60.0
            res = super().acquire(**kwargs)
            res["nvidia_smi_name"] = "NVIDIA A100-SXM4-40GB"
            return res

    orch = RunOrchestrator(
        operator=_UnlockAcqOp(gpu_sequence=["A100"]),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "acq",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=lambda _: None,
        clock_fn=lambda: clk[0],
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    recs = read_telemetry_records(telemetry_path(tmp_path / "acq"))
    assert len(recs) == 1
    assert recs[0]["gpu"] == "A100"
    assert recs[0]["unlock_s"] == 2700.0
    assert recs[0]["queue_wait_s"] == 180.0
    assert recs[0]["censored"] is False

    # Case B: WAIT_TIMEOUT at 45.5m -> G4 waited 45.5m (>=60s -> recorded), A100 waited 0.5m (<60s -> skipped)
    clk2 = [0.0]

    class _TimeoutOp(RichFakeOperator):
        def acquire(self, **kwargs: Any) -> dict[str, Any]:
            clk2[0] += 45.5 * 60.0
            raise RunnerError(ErrorClass.WAIT_TIMEOUT, "timed out", exit_code=ExitCode.WAIT_TIMEOUT, retryable=True)

    orch2 = RunOrchestrator(
        operator=_TimeoutOp(gpu_sequence=["G4"]),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "to",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=lambda _: None,
        clock_fn=lambda: clk2[0],
    )
    with pytest.raises(RunnerError) as exc:
        orch2.run(plan)
    assert exc.value.exit_code == ExitCode.WAIT_TIMEOUT
    to_recs = read_telemetry_records(telemetry_path(tmp_path / "to"))
    assert len(to_recs) == 1
    assert to_recs[0]["gpu"] == "G4"
    assert to_recs[0]["censored"] is True
    assert to_recs[0]["outcome"] == "timeout"
    assert to_recs[0]["queue_wait_s"] == 2730.0


# 3. Contaminated exclusion, official_rate fallback, and rapid median convergence on price change
def test_telemetry_rate_contamination_official_fallback_and_price_change(tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
    records = [
        # Contaminated A100 sample (2x inflated!) -> MUST be excluded
        {
            "ts": _iso(now - timedelta(hours=1)),
            "run_key": "r-contam",
            "attempt": 1,
            "gpu": "A100",
            "gpu_hours": 1.0,
            "cu_burned": 25.0,
            "cu_per_hr": 25.0,
            "official_rate_per_hr": 9.59,
            "settled": True,
            "contaminated": True,
            "outcome": "done",
        },
        # Unsettled G4 sample with only official_rate_per_hr -> secondary fallback
        {
            "ts": _iso(now - timedelta(hours=2)),
            "run_key": "r-off",
            "attempt": 1,
            "gpu": "G4",
            "gpu_hours": 1.0,
            "official_rate_per_hr": 12.35,
            "settled": False,
            "contaminated": False,
            "outcome": "preempted",
        },
    ]
    # H100: 3 old runs at 15.0, then 6 new runs after Colab price hike to 18.0 -> median converges to 18.0
    for i in range(3):
        records.append(
            {
                "ts": _iso(now - timedelta(days=10 - i)),
                "run_key": f"h-old-{i}",
                "attempt": 1,
                "gpu": "H100",
                "gpu_hours": 1.0,
                "cu_burned": 15.0,
                "cu_per_hr": 15.0,
                "settled": True,
                "contaminated": False,
                "outcome": "done",
            }
        )
    for i in range(6):
        records.append(
            {
                "ts": _iso(now - timedelta(days=3) + timedelta(hours=i)),
                "run_key": f"h-new-{i}",
                "attempt": 1,
                "gpu": "H100",
                "gpu_hours": 1.0,
                "cu_burned": 18.0,
                "cu_per_hr": 18.0,
                "settled": True,
                "contaminated": False,
                "outcome": "done",
            }
        )

    upsert_telemetry_batch(tmp_path, records, now=now)
    summary = summarize_telemetry(tmp_path, now=now)

    # A100 contaminated sample excluded -> falls back to static_prior
    assert summary["per_gpu"]["A100"]["rate_source"] == "static_prior"
    assert summary["per_gpu"]["A100"]["rate_cu_per_hr"] == 9.59
    # G4 uses official_rate fallback (n=1 sufficient for rate!)
    assert summary["per_gpu"]["G4"]["rate_source"] == "window_official(n=1)"
    assert summary["per_gpu"]["G4"]["rate_cu_per_hr"] == 12.35
    # H100 median converged to 18.0 (6 of 9 samples are 18.0)
    assert summary["per_gpu"]["H100"]["rate_source"] == "window(n=9)"
    assert summary["per_gpu"]["H100"]["rate_cu_per_hr"] == 18.0


# 4. Pruning: 30d window, 50 non-censored cap, cold GPU floor of 3 (window_stale), 50 timeouts don't evict billing
def test_telemetry_pruning_quotas_stale_floor_and_timeout_storm_protection(tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
    records: list[dict[str, Any]] = []

    # A100: 60 recent non-censored -> capped at 50
    for i in range(60):
        records.append(
            {
                "ts": _iso(now - timedelta(hours=i + 1)),
                "run_key": f"a100-{i}",
                "attempt": 1,
                "gpu": "A100",
                "queue_wait_s": 600.0,
                "gpu_hours": 1.0,
                "cu_burned": 9.59,
                "cu_per_hr": 9.59,
                "settled": True,
                "outcome": "done",
            }
        )

    # H100: 5 stale (>40d) clean billing records + 50 recent timeout storm records
    for i in range(5):
        records.append(
            {
                "ts": _iso(now - timedelta(days=45 - i)),
                "run_key": f"h-stale-{i}",
                "attempt": 1,
                "gpu": "H100",
                "queue_wait_s": 1800.0,
                "gpu_hours": 2.0,
                "cu_burned": 33.0,
                "cu_per_hr": 16.5,
                "settled": True,
                "contaminated": False,
                "outcome": "done",
            }
        )
    for i in range(50):
        records.append(
            {
                "ts": _iso(now - timedelta(hours=i + 1)),
                "run_key": f"h-to-{i}",
                "attempt": 1,
                "gpu": "H100",
                "queue_wait_s": 2700.0,
                "censored": True,
                "outcome": "timeout",
            }
        )

    upsert_telemetry_batch(tmp_path, records, now=now)
    kept = read_telemetry_records(telemetry_path(tmp_path))

    a100_kept = [r for r in kept if r["gpu"] == "A100"]
    h100_nc = [r for r in kept if r["gpu"] == "H100" and not r["censored"]]
    h100_c = [r for r in kept if r["gpu"] == "H100" and r["censored"]]

    assert len(a100_kept) == 50
    assert len(h100_c) == 25  # censored capped at 25
    assert len(h100_nc) == 5  # 5 clean billing records protected despite 50 timeouts & >30d age!

    summary = summarize_telemetry(tmp_path, now=now)
    assert summary["per_gpu"]["H100"]["rate_source"] == "window_stale(n=5)"
    assert summary["per_gpu"]["H100"]["queue_source"] == "window_stale(n=5)"


# 5. Time-of-day buckets (day/night n>=8 vs all-day fallback) + timeout_rate >= 0.2 P90 survivor-bias floor
def test_telemetry_buckets_and_survivor_bias_p90_floor(tmp_path: Path) -> None:
    local_tz = datetime.now().astimezone().tzinfo
    now_day = datetime(2026, 12, 8, 14, 0, 0, tzinfo=local_tz)  # local 14:00 -> day bucket
    records: list[dict[str, Any]] = []

    # G4: 9 day samples (10m wait) and 2 night samples (120m wait)
    for i in range(9):
        dt = datetime(2026, 12, 7, 10 + (i % 8), i, 0, tzinfo=local_tz)
        records.append(
            {"ts": _iso(dt), "run_key": f"g4-day-{i}", "attempt": 1, "gpu": "G4", "queue_wait_s": 600.0, "outcome": "done"}
        )
    for i in range(2):
        dt = datetime(2026, 12, 7, 22, i, 0, tzinfo=local_tz)
        records.append(
            {"ts": _iso(dt), "run_key": f"g4-night-{i}", "attempt": 1, "gpu": "G4", "queue_wait_s": 7200.0, "outcome": "done"}
        )

    # H100: 3 fast successes (5m) + 3 timeouts (60m) -> timeout_rate=0.5 >= 0.2 -> P90 floored at 60.0m!
    for i in range(3):
        records.append(
            {"ts": _iso(now_day - timedelta(hours=i + 1)), "run_key": f"h-ok-{i}", "attempt": 1, "gpu": "H100", "queue_wait_s": 300.0, "outcome": "done"}
        )
    for i in range(3):
        records.append(
            {"ts": _iso(now_day - timedelta(hours=i + 5)), "run_key": f"h-to-{i}", "attempt": 1, "gpu": "H100", "queue_wait_s": 3600.0, "censored": True, "outcome": "timeout"}
        )

    upsert_telemetry_batch(tmp_path, records, now=now_day)

    day_summary = summarize_telemetry(tmp_path, now=now_day, bucket="day")
    assert day_summary["per_gpu"]["G4"]["queue_source"] == "window_day(n=9)"
    assert day_summary["per_gpu"]["G4"]["queue_p50_min"] == 10.0

    # Night bucket only has 2 samples (<8) -> falls back to all-day window(n=11)
    night_summary = summarize_telemetry(tmp_path, now=now_day, bucket="night")
    assert night_summary["per_gpu"]["G4"]["queue_source"] == "window(n=11)"

    # Survivor-bias P90 floor on H100
    assert day_summary["per_gpu"]["H100"]["timeout_rate"] == 0.5
    assert day_summary["per_gpu"]["H100"]["queue_p50_min"] == 5.0
    assert day_summary["per_gpu"]["H100"]["queue_p90_min"] == 60.0


# 6. telemetry backfill (multi-attempt, archived, CPU, preempted, idempotent), telemetry show, and advise after deleting runs/
def test_telemetry_backfill_show_and_advise_survives_runs_cleanup(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"

    # Run 1 (active dir): 2 attempts (attempt 1 preempted on A100, attempt 2 done on G4) + Stage 0 CPU event
    r1_dir = runs_dir / "exp1-aabbccddeeff"
    st1 = StateStore.create_initial(
        state_path=r1_dir / "run_state.json",
        run_key="exp1-aabbccddeeff",
        task="exp1",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/t1",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["G4", "A100"],
        cu_budget=200.0,
        max_gpu_hours=20.0,
        step_ids=["train"],
    )
    st1.data["state"] = RunState.DONE.value
    st1.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-exp1-a1",
            "gpu": "A100",
            "nvidia_smi_name": "NVIDIA A100-SXM4-40GB",
            "acquired_at": "2026-12-07T01:20:00Z",
            "released_at": "2026-12-07T02:20:00Z",
            "end_reason": "preempted",
            "cu_before": 500.0,
            "cu_after": None,
            "official_rate_per_hr": 9.59,
        },
        {
            "attempt": 2,
            "session": "mlr-exp1-a2",
            "gpu": "G4",
            "nvidia_smi_name": "NVIDIA RTX PRO 6000 Blackwell",
            "acquired_at": "2026-12-07T03:30:00Z",
            "released_at": "2026-12-07T05:30:00Z",
            "end_reason": "done",
            "cu_before": 490.0,
            "cu_after": 465.3,
            "official_rate_per_hr": 12.35,
        },
    ]
    st1.save()
    lg1 = CULedger(r1_dir / "cu_ledger.jsonl", "exp1-aabbccddeeff")
    lg1.append("stage0_start", attempt=0, session="prep-exp1", gpu="CPU", ts="2026-12-07T00:55:00Z")
    lg1.append("acquire_start", attempt=1, session="mlr-exp1-a1", balance=500.0, ts="2026-12-07T01:00:00Z")
    lg1.append("acquired", attempt=1, session="mlr-exp1-a1", gpu="A100", balance=500.0, rate_per_hr=9.59, ts="2026-12-07T01:20:00Z")
    lg1.append("acquire_start", attempt=2, session="mlr-exp1-a2", balance=490.0, ts="2026-12-07T03:00:00Z")
    lg1.append("acquired", attempt=2, session="mlr-exp1-a2", gpu="G4", balance=490.0, rate_per_hr=12.35, ts="2026-12-07T03:30:00Z")
    lg1.append("stopped", attempt=2, session="mlr-exp1-a2", gpu="G4", balance=465.3, rate_per_hr=0.0, ts="2026-12-07T05:30:00Z")
    lg1.append("settled", attempt=2, session="mlr-exp1-a2", gpu="G4", balance=465.3, rate_per_hr=0.0, ts="2026-12-07T05:31:00Z")

    # Run 2 (archived dir): 1 attempt on A100
    r2_dir = runs_dir / "exp2-112233445566.archived-20261206T000000Z"
    lg2 = CULedger(r2_dir / "cu_ledger.jsonl", "exp2-112233445566")
    lg2.append("acquire_start", attempt=1, session="mlr-exp2-a1", balance=600.0, ts="2026-12-06T00:00:00Z")
    lg2.append("acquired", attempt=1, session="mlr-exp2-a1", gpu="A100", balance=600.0, rate_per_hr=9.59, ts="2026-12-06T00:10:00Z")
    lg2.append("stopped", attempt=1, session="mlr-exp2-a1", gpu="A100", balance=590.41, rate_per_hr=0.0, ts="2026-12-06T01:10:00Z")
    lg2.append("settled", attempt=1, session="mlr-exp2-a1", gpu="A100", balance=590.41, rate_per_hr=0.0, ts="2026-12-06T01:11:00Z")

    plan_toml = tmp_path / "plan.toml"
    plan_toml.write_text(
        'task = "adv-tel"\n'
        'gpu_priority = ["G4", "A100"]\n'
        "cu_budget = 300\n"
        "max_gpu_hours = 24\n"
        '[[steps]]\nid = "train"\nkind = "train"\nio = "overlap"\ntimeout_min = 600\ncmd = "python train.py"\n',
        encoding="utf-8",
    )

    runner = CliRunner()

    # Before backfill: advise falls back read-only to runs/ without creating telemetry.jsonl
    adv_before = runner.invoke(app, ["advise", str(plan_toml), "--state-dir", str(tmp_path), "--json"])
    assert adv_before.exit_code == 0, adv_before.stdout
    assert json.loads(adv_before.stdout)["data"]["historical_stats"]["source"] == "runs_fallback"
    assert not telemetry_path(tmp_path).exists()

    # Run backfill twice -> idempotent!
    bf1 = runner.invoke(app, ["telemetry", "backfill", "--state-dir", str(tmp_path), "--json"])
    assert bf1.exit_code == 0, bf1.stdout
    bf1_data = json.loads(bf1.stdout)["data"]
    assert bf1_data["runs_scanned"] == 2
    assert bf1_data["records_total"] == 3  # 2 A100 + 1 G4 (CPU excluded!)
    assert bf1_data["per_gpu_counts"] == {"A100": 2, "G4": 1}

    bf2 = runner.invoke(app, ["telemetry", "backfill", "--state-dir", str(tmp_path), "--json"])
    assert bf2.exit_code == 0
    assert json.loads(bf2.stdout)["data"]["records_total"] == 3  # no duplicates!

    # Delete runs/ completely -> telemetry show & advise STILL have full billing/queue memory!
    shutil.rmtree(runs_dir)
    assert not runs_dir.exists()

    show_res = runner.invoke(app, ["telemetry", "show", "--state-dir", str(tmp_path), "--json"])
    assert show_res.exit_code == 0, show_res.stdout
    show_data = json.loads(show_res.stdout)["data"]
    assert show_data["records_total"] == 3
    assert show_data["per_gpu"]["G4"]["rate_cu_per_hr"] == 12.35
    assert show_data["per_gpu"]["G4"]["rate_source"] == "window(n=1)"
    assert show_data["per_gpu"]["A100"]["rate_cu_per_hr"] == 9.59
    assert show_data["per_gpu"]["A100"]["rate_source"] == "window(n=1)"

    adv_after = runner.invoke(app, ["advise", str(plan_toml), "--state-dir", str(tmp_path), "--json"])
    assert adv_after.exit_code == 0, adv_after.stdout
    adv_hist = json.loads(adv_after.stdout)["data"]["historical_stats"]
    assert adv_hist["source"] == "telemetry_jsonl"
    assert adv_hist["rates_cu_per_hr"]["G4"] == 12.35
    assert adv_hist["rates_cu_per_hr"]["A100"] == 9.59
