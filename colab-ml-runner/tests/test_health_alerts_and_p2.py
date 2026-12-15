"""Tests for runtime step health monitoring (cpu_stall / gpu_idle_chatty / ram_high),
wait-event --until-alert, MLR_PROGRESS_FILE manifest isolation, tight_train_timeout warning,
and #484/#485 non-blocking P2 fixes.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from colab_ml_runner.cli import app
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.health import (
    ALERT_CPU_STALL,
    ALERT_GPU_IDLE_CHATTY,
    ALERT_RAM_HIGH,
    MAX_STATE_ALERTS,
    StepHealthMonitor,
    append_state_alert,
)
from colab_ml_runner.observability import RunObserver, observer_scope
from colab_ml_runner.plan import collect_plan_warnings, parse_plan_dict
from colab_ml_runner.stages import RunOrchestrator, _classify_bg_pull_failure
from colab_ml_runner.state import RunState, StateStore
from colab_ml_runner.wait_event import parse_until_alert, wait_for_state

from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator
from test_parallel_provision_pull import ParallelBgFakeBridge, _make_clock, _orch

cli_runner = CliRunner()
MLR_STEP_SCRIPT = Path(__file__).resolve().parents[1] / "src" / "colab_ml_runner" / "remote" / "mlr_step.py"


# ---------------------------------------------------------------- StepHealthMonitor unit tests


def test_differential_pg_cpu_catches_single_core_stall_after_multicore_prewarm() -> None:
    """#550 #1: Early 10-core ProcessPool prewarm MUST NOT mask a later 1-core stall via cumulative average."""
    mon = StepHealthMonitor(
        step_id="eval",
        step_kind="eval",
        gpu="A100",
        start_mono=0.0,
        stall_action="warn",
        stall_grace_min=2.0,
        stall_warn_min=5.0,
        stall_timeout_min=10.0,
        gpu_idle_warn_min=20.0,
    )
    # 0..120s: 10-core ProcessPool prewarm accumulates 1200 CPU-seconds (1000% CPU!)
    mon.observe({"gpu": {"util": 0.0}, "log_bytes": 100, "pg_cpu_s": 0.0, "sample_mono_s": 0.0}, now_mono=0.0)
    d_pre = mon.observe(
        {"gpu": {"util": 0.0}, "log_bytes": 500, "pg_cpu_s": 1200.0, "sample_mono_s": 120.0}, now_mono=120.0
    )
    assert d_pre.alerts == []
    assert d_pre.pg_cpu_pct == 1000.0

    # 120s..780s: stuck in 1-core Python loop (100% CPU = +30 cpu-s per 30s), log_bytes frozen at 500!
    # Cumulative avg would still be ~238% (>130%), but 30s differential is exactly 100% (<=130%)!
    warn_seen = False
    crit_seen = False
    cpu_s = 1200.0
    for t in range(150, 810, 30):
        cpu_s += 30.0
        dec = mon.observe(
            {"gpu": {"util": 0.0}, "log_bytes": 500, "pg_cpu_s": cpu_s, "sample_mono_s": float(t)},
            now_mono=float(t),
            log_tail="running spearman loop...",
        )
        assert dec.pg_cpu_pct == 100.0
        assert dec.trigger_action is None  # default stall_action="warn" NEVER kills
        for a in dec.alerts:
            if a["code"] == ALERT_CPU_STALL and a["severity"] == "warning":
                warn_seen = True
            if a["code"] == ALERT_CPU_STALL and a["severity"] == "critical":
                crit_seen = True

    assert warn_seen is True
    assert crit_seen is True

    # #555 P2: When stall_warn_min=0 and stall_action="warn", gpu_idle_chatty must NOT fire during cpu_stall cooldown
    mon_no_warn = StepHealthMonitor(
        step_id="eval",
        step_kind="eval",
        gpu="A100",
        start_mono=0.0,
        stall_action="warn",
        stall_grace_min=0.0,
        stall_warn_min=0.0,
        stall_timeout_min=5.0,
        gpu_idle_warn_min=6.0,
    )
    mon_no_warn.observe({"gpu": {"util": 0.0}, "log_bytes": 50, "pg_cpu_s": 0.0, "sample_mono_s": 0.0}, now_mono=0.0)
    c_nw = 0.0
    for t in range(60, 600, 60):
        c_nw += 60.0
        dec_nw = mon_no_warn.observe(
            {"gpu": {"util": 0.0}, "log_bytes": 50, "pg_cpu_s": c_nw, "sample_mono_s": float(t)},
            now_mono=float(t),
        )
        assert all(a["code"] != ALERT_GPU_IDLE_CHATTY for a in dec_nw.alerts)


def test_multicore_cpu_and_progress_file_prevent_false_cpu_stall_and_trigger_chatty_warn() -> None:
    """Multi-core ProcessPool/BLAS (>130%) or $MLR_PROGRESS_FILE updates do NOT trigger cpu_stall;
    sustained GPU=0% >= gpu_idle_warn_min triggers warn-only gpu_idle_chatty.
    """
    mon = StepHealthMonitor(
        step_id="eval",
        step_kind="eval",
        gpu="A100",
        start_mono=0.0,
        stall_action="kill",  # even with kill enabled, must NOT kill multi-core or active progress!
        stall_grace_min=0.0,
        stall_warn_min=5.0,
        stall_timeout_min=10.0,
        gpu_idle_warn_min=12.0,
    )
    # 1. Active progress.json updates reset cpu_stall even with 100% CPU & frozen log_bytes
    mon.observe(
        {
            "gpu": {"util": 0.0},
            "log_bytes": 100,
            "progress": {"phase": "p1", "done": 1},
            "progress_mtime_age_s": 0.0,
            "pg_cpu_s": 0.0,
            "sample_mono_s": 0.0,
        },
        now_mono=0.0,
    )
    chatty_alerts: list[dict[str, Any]] = []
    cpu_s = 0.0
    for step_idx, t in enumerate(range(60, 840, 60), start=2):
        cpu_s += 60.0  # 100% CPU
        dec = mon.observe(
            {
                "gpu": {"util": 0.0},
                "log_bytes": 100,
                "progress": {"phase": "p1", "done": step_idx},
                "progress_mtime_age_s": 0.0,
                "pg_cpu_s": cpu_s,
                "sample_mono_s": float(t),
            },
            now_mono=float(t),
        )
        assert dec.trigger_action is None
        assert all(a["code"] != ALERT_CPU_STALL for a in dec.alerts)
        chatty_alerts.extend(a for a in dec.alerts if a["code"] == ALERT_GPU_IDLE_CHATTY)

    assert len(chatty_alerts) >= 1
    assert chatty_alerts[0]["action"] == "warn"

    # 2. Multi-core BLAS/ProcessPool (400% CPU) with silent logs also avoids cpu_stall -> only gpu_idle_chatty
    mon2 = StepHealthMonitor(
        step_id="prewarm",
        step_kind="train",
        gpu="H100",
        start_mono=0.0,
        stall_action="kill",
        stall_grace_min=0.0,
        stall_warn_min=5.0,
        stall_timeout_min=10.0,
        gpu_idle_warn_min=12.0,
    )
    mon2.observe({"gpu": {"util": 0.0}, "log_bytes": 10, "pg_cpu_s": 0.0, "sample_mono_s": 0.0}, now_mono=0.0)
    c2 = 0.0
    chatty2 = False
    for t in range(60, 840, 60):
        c2 += 240.0  # 400% CPU (4 cores)
        dec2 = mon2.observe(
            {"gpu": {"util": 0.0}, "log_bytes": 10, "pg_cpu_s": c2, "sample_mono_s": float(t)},
            now_mono=float(t),
        )
        assert dec2.trigger_action is None
        assert all(a["code"] != ALERT_CPU_STALL for a in dec2.alerts)
        if any(a["code"] == ALERT_GPU_IDLE_CHATTY for a in dec2.alerts):
            chatty2 = True
    assert chatty2 is True


def test_negative_cpu_delta_skipped_and_preprocess_skips_gpu_stall_but_alerts_ram_high() -> None:
    """Negative dcpu (child exit) skips CPU judgment; preprocess skips gpu_idle checks; ram_high needs 2 polls."""
    mon_gpu = StepHealthMonitor(
        step_id="train", step_kind="train", gpu="A100", start_mono=0.0, stall_grace_min=0.0, stall_timeout_min=1.0
    )
    mon_gpu.observe({"gpu": {"util": 0.0}, "log_bytes": 10, "pg_cpu_s": 500.0, "sample_mono_s": 0.0}, now_mono=0.0)
    # Child exited -> pg_cpu_s dropped from 500 -> 100 -> must skip cleanly (no stall trigger)
    dec_neg = mon_gpu.observe(
        {"gpu": {"util": 0.0}, "log_bytes": 10, "pg_cpu_s": 100.0, "sample_mono_s": 120.0}, now_mono=120.0
    )
    assert dec_neg.alerts == []
    assert dec_neg.trigger_action is None

    # Preprocess step skips GPU stall, still catches 2 consecutive high-RAM polls with pg_rss_mb & shm_used_mb
    mon_cpu = StepHealthMonitor(
        step_id="prep", step_kind="preprocess", gpu="A100", start_mono=0.0, stall_grace_min=0.0, ram_warn_pct=85.0
    )
    d1 = mon_cpu.observe(
        {
            "gpu": {"util": 0.0},
            "log_bytes": 10,
            "host_ram": {"total_mb": 85000.0, "avail_mb": 9000.0, "used_pct": 89.4, "shm_used_mb": 32000.0},
            "pg_rss_mb": 42000.0,
        },
        now_mono=600.0,
    )
    assert d1.alerts == []  # 1st poll alone does not fire

    d2 = mon_cpu.observe(
        {
            "gpu": {"util": 0.0},
            "log_bytes": 10,
            "host_ram": {"total_mb": 85000.0, "avail_mb": 8000.0, "used_pct": 90.6, "shm_used_mb": 32000.0},
            "pg_rss_mb": 43500.0,
        },
        now_mono=630.0,
    )
    assert len(d2.alerts) == 1
    al = d2.alerts[0]
    assert al["code"] == ALERT_RAM_HIGH
    assert al["action"] == "warn"
    assert al["telemetry"]["shm_used_mb"] == 32000.0
    assert al["telemetry"]["pg_rss_mb"] == 43500.0
    assert "shm=32000.0MB" in al["message"]


def test_append_state_alert_caps_at_50_entries_with_monotonic_seq() -> None:
    state_data: dict[str, Any] = {"current": {"attempt": 1, "session": "s1", "gpu": "A100", "run_id": "r1"}}
    for i in range(65):
        entry = append_state_alert(state_data, {"code": ALERT_RAM_HIGH, "message": f"m{i}"})
        assert entry["seq"] == i + 1
    assert state_data["current"]["alert_seq"] == 65
    alerts = state_data["current"]["alerts"]
    assert len(alerts) == MAX_STATE_ALERTS == 50
    assert alerts[0]["seq"] == 16
    assert alerts[-1]["seq"] == 65


# ---------------------------------------------------------------- wait-event --until-alert tests


def test_wait_event_until_alert_wakes_without_stopping_gpu_and_respects_after_seq(tmp_path: Path) -> None:
    assert parse_until_alert("all") == tuple(sorted((ALERT_CPU_STALL, ALERT_GPU_IDLE_CHATTY, ALERT_RAM_HIGH)))
    assert parse_until_alert("cpu_stall,ram_high") == (ALERT_CPU_STALL, ALERT_RAM_HIGH)
    with pytest.raises(RunnerError) as bad_exc:
        parse_until_alert("bogus_alert")
    assert bad_exc.value.exit_code == ExitCode.USAGE

    run_key = "alert-demo-aabbccddeeff"
    state_path = tmp_path / "runs" / run_key / "run_state.json"
    state_path.parent.mkdir(parents=True)
    base_state = {
        "state": "RUNNING",
        "current": {
            "attempt": 1,
            "session": "mlr-alert-a1",
            "gpu": "A100",
            "run_id": run_key,
            "active_step": "eval",
            "alert_seq": 1,
            "alerts": [{"seq": 1, "code": ALERT_RAM_HIGH, "message": "ram 88%", "ts": "2026-12-14T00:00:00Z"}],
        },
    }
    state_path.write_text(json.dumps(base_state), encoding="utf-8")

    # 1. Wakes immediately on existing seq=1 when after_alert_seq=0
    clock, sleep = _make_clock()
    res1 = wait_for_state(
        state_path,
        run_key=run_key,
        state_root=tmp_path,
        until=("HOLDING", "DONE", "FAILED", "ABORTED"),
        until_alert=("cpu_stall", "ram_high"),
        after_alert_seq=0,
        timeout_s=10.0,
        poll_s=0.2,
        clock_fn=clock,
        sleep_fn=sleep,
    )
    assert res1["matched"] is True
    assert res1["matched_by"] == "alert"
    assert res1["state"] == "RUNNING"
    assert res1["alert_seq"] == 1
    assert res1["alert"]["code"] == ALERT_RAM_HIGH

    # 2. Re-waiting with after_alert_seq=1 ignores seq=1 and wakes only when seq=2 arrives
    ticks = [0]

    def sleep_and_emit(dt: float) -> None:
        sleep(dt)
        ticks[0] += 1
        if ticks[0] == 2:
            base_state["current"]["alert_seq"] = 2
            base_state["current"]["alerts"].append(
                {"seq": 2, "code": ALERT_CPU_STALL, "message": "stalled 15m", "ts": "2026-12-14T00:15:00Z"}
            )
            state_path.write_text(json.dumps(base_state), encoding="utf-8")

    res2 = wait_for_state(
        state_path,
        run_key=run_key,
        state_root=tmp_path,
        until=("HOLDING", "DONE", "FAILED", "ABORTED"),
        until_alert=("cpu_stall", "ram_high"),
        after_alert_seq=1,
        timeout_s=30.0,
        poll_s=1.0,
        clock_fn=clock,
        sleep_fn=sleep_and_emit,
    )
    assert res2["matched_by"] == "alert"
    assert res2["alert_seq"] == 2
    assert res2["alert"]["code"] == ALERT_CPU_STALL

    # 3. CLI wait-event --until-alert works cleanly with --json
    cli_res = cli_runner.invoke(
        app,
        [
            "wait-event",
            run_key,
            "--until-alert",
            "all",
            "--after-alert-seq",
            "1",
            "--state-dir",
            str(tmp_path),
            "--json",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.stdout
    cli_data = json.loads(cli_res.stdout)["data"]
    assert cli_data["matched_by"] == "alert"
    assert cli_data["alert_seq"] == 2


# ---------------------------------------------------------------- mlr_step MLR_PROGRESS_FILE isolation


def test_mlr_step_exports_progress_file_outside_mlr_out_and_excludes_from_manifest(tmp_path: Path) -> None:
    """MLR_PROGRESS_FILE lives under job_dir (NOT $MLR_OUT), cleans stale file, and never pollutes manifest.json."""
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    job_dir = tmp_path / "jobs" / "eval-a1"
    job_dir.mkdir(parents=True)
    prog_file = job_dir / "progress.json"
    prog_file.write_text('{"stale": true}', encoding="utf-8")

    user_cmd = (
        f'"{sys.executable}" -c '
        '"import json, os, pathlib; '
        'p = pathlib.Path(os.environ[\'MLR_PROGRESS_FILE\']); '
        'assert not p.exists(), \'stale progress not cleaned\'; '
        'p.write_text(json.dumps({\'phase\': \'done\', \'done\': 10})); '
        'pathlib.Path(os.environ[\'MLR_OUT\'], \'results\', \'r.json\').write_text(\'{\\"ok\\":true}\')"'
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(MLR_STEP_SCRIPT),
            "--step-id",
            "eval",
            "--cmd",
            user_cmd,
            "--cwd",
            str(tmp_path),
            "--out-dir",
            str(out_dir),
            "--ckpt-dir",
            str(ckpt_dir),
            "--stop-file",
            str(job_dir / "STOP"),
            "--progress-file",
            str(prog_file),
            "--run-id",
            "demo-r1",
            "--attempt",
            "1",
            "--gpu",
            "CPU",
            "--session",
            "s1",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(prog_file.read_text(encoding="utf-8")) == {"phase": "done", "done": 10}

    meta_file = tmp_path / "meta.json"
    meta_file.write_text('{"schema_version": 1}', encoding="utf-8")
    proc_m = subprocess.run(
        [sys.executable, str(MLR_STEP_SCRIPT), "--build-manifest", "--out-dir", str(out_dir), "--meta-json", str(meta_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_m.returncode == 0, proc_m.stderr
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest_paths = [f["path"] for f in manifest["files"]]
    assert "results/r.json" in manifest_paths
    assert not any("progress.json" in p for p in manifest_paths)


# ---------------------------------------------------------------- End-to-end stall_action integration


def test_orchestrator_stall_warn_kill_and_hold_modes(tmp_path: Path) -> None:
    def _stall_script(n_running: int, *, exit_after: bool = True) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for i in range(n_running):
            t = float(i * 60)
            rows.append(
                {
                    "state": "running",
                    "log_bytes": 100,
                    "gpu": {"util": 0.0, "mem_used": 1000.0},
                    "pg_cpu_s": float(i * 60),  # 100% single-core CPU
                    "pg_rss_mb": 4096.0,
                    "sample_mono_s": t,
                    "log_tail": "stuck in python loop",
                }
            )
        if exit_after:
            rows.append({"state": "exited", "exit_code": 0})
        return rows

    def _make_plan(stall_action: str, max_retries: int = 0) -> Any:
        return parse_plan_dict(
            {
                "task": f"stall-{stall_action}",
                "gpu_priority": ["A100"],
                "cu_budget": 50.0,
                "max_gpu_hours": 4.0,
                "stall_action": stall_action,
                "stall_grace_min": 0.0,
                "stall_warn_min": 2.0,
                "stall_timeout_min": 3.0,
                "steps": [
                    {
                        "id": "eval",
                        "kind": "eval",
                        "io": "overlap",
                        "max_retries": max_retries,
                        "cmd": "python eval.py",
                    }
                ],
            }
        )

    # 1. Default warn mode: emits alerts to run_state + events.jsonl and NEVER kills the job
    op_warn = RichFakeOperator(gpu_sequence=["A100"], progress_script=_stall_script(6, exit_after=True))
    obs_warn = RunObserver(run_key="stall-warn-aabbccddeeff")
    orch_warn = _orch(
        tmp_path / "warn",
        op_warn,
        RichFakeBridge(),
        poll_interval_s=60.0,
        observer=obs_warn,
    )
    with observer_scope(obs_warn):
        res_warn = orch_warn.run(_make_plan("warn"))
    assert res_warn["state"] == RunState.DONE.value
    assert op_warn.killed_jobs == []
    st_warn = StateStore.load(tmp_path / "warn" / "runs" / res_warn["run_key"] / "run_state.json")
    assert st_warn.data["current"]["alert_seq"] >= 1
    assert any(a["code"] == ALERT_CPU_STALL for a in st_warn.data["current"]["alerts"])
    ev_lines = (tmp_path / "warn" / "runs" / res_warn["run_key"] / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert any(json.loads(ln).get("type") == "step_alert" for ln in ev_lines if ln.strip())

    # 2. stall_action="kill": kills hung job with rc=124
    op_kill = RichFakeOperator(gpu_sequence=["A100"], progress_script=_stall_script(10, exit_after=False))
    orch_kill = _orch(tmp_path / "kill", op_kill, RichFakeBridge(), poll_interval_s=60.0)
    res_kill = orch_kill.run(_make_plan("kill", max_retries=0))
    assert res_kill["state"] == RunState.FAILED.value
    assert len(op_kill.killed_jobs) == 1
    st_kill = StateStore.load(tmp_path / "kill" / "runs" / res_kill["run_key"] / "run_state.json")
    assert "CPU stall" in str(st_kill.data["steps"]["eval"]["last_error"])

    # 3. stall_action="hold": kills hung step and enters HOLDING (even with default on_step_fail='teardown'),
    #    then releases cleanly via RELEASE_REQUEST.json
    hold_root = tmp_path / "hold"
    run_key_hold = "stall-hold-aabbccddeeff"
    op_hold = RichFakeOperator(gpu_sequence=["A100"], progress_script=_stall_script(10, exit_after=False))
    saw_holding = [False]

    def _on_status(msg: str) -> None:
        if "HOLDING" in msg:
            saw_holding[0] = True
            req = hold_root / "runs" / run_key_hold / "RELEASE_REQUEST.json"
            req.write_text(json.dumps({"reason": "test release"}), encoding="utf-8")

    orch_hold = _orch(
        hold_root,
        op_hold,
        RichFakeBridge(),
        poll_interval_s=60.0,
        hold_poll_interval_s=0.0,
        listener_check=lambda _root, _key: True,
        status_callback=_on_status,
    )
    res_hold = orch_hold.run(_make_plan("hold", max_retries=2))
    assert res_hold["state"] == RunState.FAILED.value
    assert saw_holding[0] is True
    assert len(op_hold.killed_jobs) == 1
    st_hold = StateStore.load(hold_root / "runs" / run_key_hold / "run_state.json")
    assert any(h["state"] == RunState.HOLDING.value for h in st_hold.data["state_history"])
    assert st_hold.data["steps"]["eval"]["status"] == "failed"
    assert "CPU stall" in str(st_hold.data["steps"]["eval"]["last_error"])

    # 4. #555 P1: stall_action="hold" when hold is INELIGIBLE (no wait-event listener) still persists
    #    step status="failed", last_error, step_end ledger entry, and accurate cpu_stall terminal note.
    inelig_root = tmp_path / "hold_inelig"
    op_inelig = RichFakeOperator(gpu_sequence=["A100"], progress_script=_stall_script(10, exit_after=False))
    orch_inelig = _orch(
        inelig_root,
        op_inelig,
        RichFakeBridge(),
        poll_interval_s=60.0,
        listener_check=lambda _root, _key: False,
    )
    res_inelig = orch_inelig.run(_make_plan("hold", max_retries=2))
    assert res_inelig["state"] == RunState.FAILED.value
    st_inelig = StateStore.load(inelig_root / "runs" / res_inelig["run_key"] / "run_state.json")
    assert st_inelig.data["steps"]["eval"]["status"] == "failed"
    assert "CPU stall" in str(st_inelig.data["steps"]["eval"]["last_error"])
    failed_hist = [h for h in st_inelig.data["state_history"] if h["state"] == RunState.FAILED.value]
    assert failed_hist and "hit cpu_stall" in failed_hist[-1]["note"]
    ledger_lines = (inelig_root / "runs" / res_inelig["run_key"] / "cu_ledger.jsonl").read_text(encoding="utf-8").splitlines()
    assert any(
        json.loads(ln).get("event") == "step_end" and "status=stall_hold" in str(json.loads(ln).get("note"))
        for ln in ledger_lines
        if ln.strip()
    )


# ---------------------------------------------------------------- #482/#483 validate warning & #484/#485 P2s


def test_validate_tight_train_timeout_info_warning() -> None:
    plan_tight = parse_plan_dict(
        {
            "task": "tight-demo",
            "gpu_priority": ["A100"],
            "cu_budget": 40.0,
            "max_gpu_hours": 4.0,
            "steps": [
                {
                    "id": "train",
                    "kind": "train",
                    "io": "overlap",
                    "resumable": True,
                    "timeout_min": 60.0,
                    "cmd": "python train.py",
                }
            ],
        }
    )
    warns = collect_plan_warnings(plan_tight)
    assert any(w["code"] == "tight_train_timeout" and w["severity"] == "info" for w in warns)

    plan_wide = parse_plan_dict(
        {
            "task": "wide-demo",
            "gpu_priority": ["A100"],
            "cu_budget": 40.0,
            "max_gpu_hours": 4.0,
            "steps": [
                {
                    "id": "train",
                    "kind": "train",
                    "io": "overlap",
                    "resumable": True,
                    "timeout_min": 180.0,
                    "cmd": "python train.py",
                }
            ],
        }
    )
    assert collect_plan_warnings(plan_wide) == []


def test_p2_fixes_duplicate_parent_negative_bytes_scaled_timeout_size_check_and_resume_abort(tmp_path: Path) -> None:
    # 1. #485 P2 #1: DUPLICATE_PARENT fails fast as non-retryable GUARDRAIL
    dup_err = _classify_bg_pull_failure("ds", "prov-ds", "failed", 1, "DriveApiError: DUPLICATE_PARENT on folder")
    assert dup_err.error_class == ErrorClass.GUARDRAIL
    assert dup_err.retryable is False

    # 2. #485 P2 #2: bytes=-1 (rclone folder size) clamped to 0 in LPT sort -> preserves plan.toml order
    inputs = [
        {"alias": "first_dir", "kind": "dataset", "id": "d/1", "drive_path": "cache/datasets/d1"},
        {"alias": "second_dir", "kind": "dataset", "id": "d/2", "drive_path": "cache/datasets/d2"},
        {"alias": "third_dir", "kind": "dataset", "id": "d/3", "drive_path": "cache/datasets/d3"},
    ]
    bridge_neg = ParallelBgFakeBridge(
        existing_files={i["drive_path"]: "x" for i in inputs},
        sizes_by_path={"cache/datasets/d1": -1, "cache/datasets/d2": 0, "cache/datasets/d3": -1},
        polls_needed_by_alias={"first_dir": 1, "second_dir": 1, "third_dir": 1},
    )
    orch_neg = _orch(tmp_path / "neg", RichFakeOperator(), bridge_neg)
    plan_neg = parse_plan_dict(
        {
            "task": "neg-lpt",
            "gpu_priority": ["H100"],
            "cu_budget": 50.0,
            "max_gpu_hours": 4.0,
            "max_parallel_inputs": 2,
            "inputs": inputs,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python t.py"}],
        }
    )
    assert orch_neg.run(plan_neg)["state"] == RunState.DONE.value
    assert bridge_neg.launch_order == ["first_dir", "second_dir", "third_dir"]

    # 3. #484 P2 #1: 28 GB input scales pull timeout beyond 1800s (survives 2000s without spurious timeout!)
    big_inputs = [
        {"alias": "wp_core", "kind": "dataset", "id": "d/wp", "drive_path": "cache/datasets/wp"},
        {"alias": "small", "kind": "dataset", "id": "d/s", "drive_path": "cache/datasets/s"},
    ]
    # poll_interval_s=200 (clamped to 5s first 60s, then 10s -> 200 polls = ~2000s > 1800s!)
    bridge_big = ParallelBgFakeBridge(
        existing_files={"cache/datasets/wp": "x", "cache/datasets/s": "y"},
        sizes_by_path={"cache/datasets/wp": 28 * 1024**3, "cache/datasets/s": 1000},
        polls_needed_by_alias={"wp_core": 210, "small": 1},
    )
    orch_big = _orch(
        tmp_path / "big",
        RichFakeOperator(),
        bridge_big,
        poll_interval_s=30.0,
        pull_input_timeout_s=1800.0,
    )
    plan_big = parse_plan_dict(
        {
            "task": "big-to",
            "gpu_priority": ["H100"],
            "cu_budget": 50.0,
            "max_gpu_hours": 4.0,
            "max_parallel_inputs": 2,
            "inputs": big_inputs,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python t.py"}],
        }
    )
    assert orch_big.run(plan_big)["state"] == RunState.DONE.value
    assert bridge_big.stopped_tags == []  # did NOT prematurely time out at 1800s

    # 4. #484 P2 #2: Post-pull size check catches truncated input as non-retryable INTEGRITY
    class _TruncatedOp(RichFakeOperator):
        def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
            if "MLR_PULL_BYTES=" in code:
                return {"stdout": "MLR_PULL_BYTES=500\n", "returncode": 0}
            return super().exec_code(session, code, **kwargs)

    bridge_trunc = ParallelBgFakeBridge(
        existing_files={"cache/datasets/a": "x", "cache/datasets/b": "y"},
        sizes_by_path={"cache/datasets/a": 10_000, "cache/datasets/b": 10_000},
        polls_needed_by_alias={"a": 1, "b": 1},
    )
    orch_trunc = _orch(tmp_path / "trunc", _TruncatedOp(), bridge_trunc)
    plan_trunc = parse_plan_dict(
        {
            "task": "trunc-chk",
            "gpu_priority": ["H100"],
            "cu_budget": 50.0,
            "max_gpu_hours": 4.0,
            "max_parallel_inputs": 2,
            "inputs": [
                {"alias": "a", "kind": "dataset", "id": "d/a", "drive_path": "cache/datasets/a"},
                {"alias": "b", "kind": "dataset", "id": "d/b", "drive_path": "cache/datasets/b"},
            ],
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python t.py"}],
        }
    )
    with pytest.raises(RunnerError) as exc_int:
        orch_trunc.run(plan_trunc)
    assert exc_int.value.error_class == ErrorClass.INTEGRITY
    assert exc_int.value.retryable is False


def test_plan_stall_fields_schema_bounds_and_to_dict_invariance() -> None:
    base = {
        "task": "stall-cfg",
        "gpu_priority": ["A100"],
        "cu_budget": 30.0,
        "max_gpu_hours": 2.0,
        "steps": [{"id": "eval", "kind": "eval", "io": "overlap", "cmd": "python eval.py"}],
    }
    p_def = parse_plan_dict(base)
    d_def = p_def.to_dict()
    for k in ("stall_action", "stall_timeout_min", "stall_warn_min", "gpu_idle_warn_min", "stall_grace_min", "ram_warn_pct"):
        assert k not in d_def
        assert k not in d_def["steps"][0]

    custom = {
        **base,
        "stall_action": "hold",
        "stall_timeout_min": 20.0,
        "stall_warn_min": 12.0,
        "gpu_idle_warn_min": 25.0,
        "stall_grace_min": 5.0,
        "ram_warn_pct": 88.0,
        "steps": [
            {
                "id": "eval",
                "kind": "eval",
                "io": "overlap",
                "cmd": "python eval.py",
                "stall_action": "kill",
                "stall_timeout_min": 10.0,
            }
        ],
    }
    p_cus = parse_plan_dict(custom)
    d_cus = p_cus.to_dict()
    assert d_cus["stall_action"] == "hold" and d_cus["stall_timeout_min"] == 20.0
    assert d_cus["steps"][0]["stall_action"] == "kill" and d_cus["steps"][0]["stall_timeout_min"] == 10.0

    for bad_patch in (
        {"stall_action": "reboot"},
        {"stall_timeout_min": 0},
        {"ram_warn_pct": 40},
    ):
        with pytest.raises(RunnerError) as exc:
            parse_plan_dict({**base, **bad_patch})
        assert exc.value.exit_code == ExitCode.USAGE


def test_resume_provisioning_abort_marks_aborted_not_failed(tmp_path: Path) -> None:
    """#485 P2 #3: ABORT sentinel during resume-from-PROVISIONING transitions cleanly to ABORTED."""
    inputs = [
        {"alias": "a", "kind": "dataset", "id": "d/a", "drive_path": "cache/datasets/a"},
        {"alias": "b", "kind": "dataset", "id": "d/b", "drive_path": "cache/datasets/b"},
    ]
    plan = parse_plan_dict(
        {
            "task": "res-abort",
            "gpu_priority": ["H100"],
            "cu_budget": 50.0,
            "max_gpu_hours": 4.0,
            "max_parallel_inputs": 2,
            "inputs": inputs,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python t.py"}],
        }
    )
    run_key = "res-abort-aabbccddeeff"
    run_dir = tmp_path / "runs" / run_key
    run_dir.mkdir(parents=True)
    # Seed a state stuck in PROVISIONING on a live session so resume() takes the resume-PROVISIONING branch
    st = StateStore.create_initial(
        state_path=run_dir / "run_state.json",
        run_key=run_key,
        task=plan.task,
        commit_sha="aabbccddeeff0011223344556677889900112233",
        commit_short="aabbccddeeff",
        branch="exp/test",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["H100"],
        cu_budget=50.0,
        max_gpu_hours=4.0,
        step_ids=["s1"],
    )
    st.transition(RunState.PREFLIGHT, note="init")
    st.transition(RunState.STAGE0, note="stage0")
    st.data["stage0"]["status"] = "done"
    st.data["stage0"]["inputs"] = {
        "a": {"id": "d/a", "revision_sha": "r1", "drive_path": "cache/datasets/a", "bytes": 100},
        "b": {"id": "d/b", "revision_sha": "r1", "drive_path": "cache/datasets/b", "bytes": 100},
    }
    st.transition(RunState.ACQUIRING, note="acq")
    st.data["attempts"].append(
        {
            "attempt": 1,
            "session": "mlr-res-abort-a1",
            "gpu": "H100",
            "acquired_at": "2026-12-14T00:00:00Z",
            "released_at": None,
            "end_reason": None,
            "cu_before": 1000.0,
            "cu_after": None,
            "official_rate_per_hr": 10.0,
        }
    )
    st.data["current"] = {
        "attempt": 1,
        "session": "mlr-res-abort-a1",
        "gpu": "H100",
        "run_id": run_key,
        "active_job": None,
        "active_step": None,
    }
    st.transition(RunState.PROVISIONING, note="prov")
    st.save()

    def _abort_on_poll(call_idx: int, br: ParallelBgFakeBridge) -> None:
        if call_idx == 1:
            (run_dir / "ABORT").write_text("abort during resume-prov\n", encoding="utf-8")

    bridge = ParallelBgFakeBridge(
        existing_files={"cache/datasets/a": "x", "cache/datasets/b": "y"},
        outcomes_by_alias={
            "a": [{"state": "running", "never_finish": True, "polls": 99}],
            "b": [{"state": "running", "never_finish": True, "polls": 99}],
        },
        on_jobs_list=_abort_on_poll,
    )
    op = RichFakeOperator(live_sessions=[{"name": "mlr-res-abort-a1", "gpu": "H100", "orphan": False}])
    orch = _orch(tmp_path, op, bridge)
    with pytest.raises(RunnerError) as exc:
        orch.run(plan, resume_state=st)
    assert exc.value.details and exc.value.details.get("aborted") is True
    final_st = StateStore.load(run_dir / "run_state.json")
    assert final_st.state == RunState.ABORTED

