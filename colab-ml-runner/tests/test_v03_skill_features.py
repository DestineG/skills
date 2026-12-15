"""Unit tests for Skill v0.3 features:
- COLAB_CLI_CONFIG local persistence, precedence, Drive sanitization & Windows close-before-upload
- VM-side 30s nvidia-smi GPU utilization sampling, env probes (MLR_SCRATCH_DIR/CPU_COUNT/SHM_FREE_MB), killpg cleanup
- Zero-extra-RPC gpu_metrics ingestion, live [WARN] low_gpu_util, diagnose single & --all alerts
- validate multi-step ckpt_watch_mode='mirror' warning & SKILL.md throughput checklist
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

from typer.testing import CliRunner

from colab_ml_runner.cli import app
from colab_ml_runner.ledger import CULedger
from colab_ml_runner.observability import (
    DIAGNOSE_SUMMARY_MAX_BYTES,
    RunObserver,
    diagnose_all,
    diagnose_run,
    evaluate_step_gpu_alert,
)
from colab_ml_runner.plan import parse_plan_dict, validate_against_schema
from colab_ml_runner.stages import RunOrchestrator
from colab_ml_runner.state import (
    RunState,
    StateStore,
    resolve_colab_config,
    sanitize_state_for_drive,
)
from colab_ml_runner.steps import build_mlr_step_cmd

from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator, _make_clock

REPO_ROOT = Path(__file__).resolve().parents[1]
REMOTE_STEP_PATH = REPO_ROOT / "src" / "colab_ml_runner" / "remote" / "mlr_step.py"
cli_runner = CliRunner()


def _load_mlr_step_module() -> Any:
    spec = importlib.util.spec_from_file_location("mlr_step_v03_test", REMOTE_STEP_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_v03_colab_config_persistence_precedence_and_cross_host_fallback(tmp_path: Path) -> None:
    cfg_a = tmp_path / "track_a_mlr.json"
    cfg_b = tmp_path / "track_b_mlr.json"
    cfg_override = tmp_path / "override.json"
    for p in (cfg_a, cfg_b, cfg_override):
        p.write_text('{"sessions": []}\n', encoding="utf-8")

    store = StateStore.create_initial(
        state_path=tmp_path / "run_state.json",
        run_key="demo-1234567890ab",
        task="demo",
        commit_sha="1234567890abcdef1234567890abcdef12345678",
        commit_short="1234567890ab",
        branch="exp/demo-20261211",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["A100", "L4"],
        cu_budget=50.0,
        max_gpu_hours=4.0,
        step_ids=["train"],
        colab_config=str(cfg_a),
    )
    validate_against_schema(store.data, "run_state.schema.json")
    assert store.data["config"]["colab_config"] == str(cfg_a.resolve())
    assert store.data["config"]["colab_config_name"] == "track_a_mlr.json"
    assert store.data["config"]["colab_config_host"]

    local_host = store.data["config"]["colab_config_host"]

    # 1. Same host, empty env -> auto-fills persisted Track A config
    res1, note1 = resolve_colab_config(None, store.data, env={}, current_host=local_host)
    assert res1 == str(cfg_a.resolve())
    assert note1 is None

    # 2. Same host, conflicting ambient COLAB_CLI_CONFIG (Track B) -> persisted Track A wins + info note
    res2, note2 = resolve_colab_config(
        None, store.data, env={"COLAB_CLI_CONFIG": str(cfg_b)}, current_host=local_host
    )
    assert res2 == str(cfg_a.resolve())
    assert note2 is not None and "--colab-config" in note2

    # 3. Explicit --colab-config overrides everything
    res3, note3 = resolve_colab_config(
        str(cfg_override), store.data, env={"COLAB_CLI_CONFIG": str(cfg_b)}, current_host=local_host
    )
    assert res3 == str(cfg_override.resolve())
    assert note3 is None

    # 4. Different host with ambient COLAB_CLI_CONFIG -> uses ambient env
    res4, note4 = resolve_colab_config(
        None, store.data, env={"COLAB_CLI_CONFIG": str(cfg_b)}, current_host="OTHER-HOST"
    )
    assert res4 == str(cfg_b.resolve())
    assert note4 is None

    # 5. Different host, no ambient env -> portable ~/.config/colab-cli/<colab_config_name> lookup
    fake_home = tmp_path / "home"
    portable_cfg = fake_home / ".config" / "colab-cli" / "track_a_mlr.json"
    portable_cfg.parent.mkdir(parents=True, exist_ok=True)
    portable_cfg.write_text('{"sessions": []}\n', encoding="utf-8")
    res5, note5 = resolve_colab_config(
        None, store.data, env={}, current_host="OTHER-HOST", home_dir=fake_home
    )
    assert res5 == str(portable_cfg.resolve())
    assert note5 is None

    # 6. Path traversal in colab_config_name is strictly rejected
    bad_state = sanitize_state_for_drive(store.data)
    bad_state["config"]["colab_config_name"] = "../escape.json"
    (fake_home / ".config" / "escape.json").write_text("{}", encoding="utf-8")
    res6, note6 = resolve_colab_config(
        None, bad_state, env={}, current_host="OTHER-HOST", home_dir=fake_home
    )
    assert res6 is None
    assert note6 is not None and "WARNING" in note6


def test_v03_mirror_state_strips_local_colab_config_and_closes_handle_before_upload(tmp_path: Path) -> None:
    cfg_a = tmp_path / "track_a_mlr.json"
    cfg_a.write_text('{"sessions": []}\n', encoding="utf-8")

    run_dir = tmp_path / "state" / "runs" / "mirror-1234567890ab"
    store = StateStore.create_initial(
        state_path=run_dir / "run_state.json",
        run_key="mirror-1234567890ab",
        task="mirror",
        commit_sha="1234567890abcdef1234567890abcdef12345678",
        commit_short="1234567890ab",
        branch="exp/mirror-20261211",
        dirty=False,
        patch_sha256=None,
        plan_sha256="b" * 64,
        gpu_priority=["L4"],
        cu_budget=20.0,
        max_gpu_hours=2.0,
        step_ids=["train"],
        colab_config=str(cfg_a),
    )
    ledger = CULedger(run_dir / "cu_ledger.jsonl", store.run_key)

    uploaded_payloads: dict[str, dict[str, Any]] = {}
    uploaded_paths: list[Path] = []

    class _InspectUploadBridge(RichFakeBridge):
        def drive_upload(self, local_path: Path | str, remote_drive_rel: str) -> dict[str, Any]:
            p = Path(local_path)
            uploaded_paths.append(p)
            if remote_drive_rel.endswith("/run_state.json"):
                # Windows close-before-upload check: exclusive rename-and-back succeeds only if closed!
                probe = p.with_name(p.name + ".lockcheck")
                os.replace(p, probe)
                os.replace(probe, p)
                uploaded_payloads[remote_drive_rel] = json.loads(p.read_text(encoding="utf-8"))
            return super().drive_upload(local_path, remote_drive_rel)

    bridge = _InspectUploadBridge()
    orch = RunOrchestrator(
        operator=RichFakeOperator(),
        bridge=bridge,
        git=MockGit(),
        state_root=tmp_path / "state",
        poll_interval_s=0.0,
    )
    orch._mirror_state(store, ledger)

    drive_rel = f"runs/{store.run_key}/run_state.json"
    assert drive_rel in uploaded_payloads
    drive_cfg = uploaded_payloads[drive_rel]["config"]
    assert "colab_config" not in drive_cfg
    assert "colab_config_host" not in drive_cfg
    assert drive_cfg.get("colab_config_name") == "track_a_mlr.json"
    validate_against_schema(uploaded_payloads[drive_rel], "run_state.schema.json")

    # Local state still retains full host-local path, and temp upload file was cleaned up
    local_data = json.loads((run_dir / "run_state.json").read_text(encoding="utf-8"))
    assert local_data["config"]["colab_config"] == str(cfg_a.resolve())
    assert not any(p.name.startswith("run_state.drive.") and p.exists() for p in run_dir.iterdir())


def test_v03_cli_persists_and_autofills_colab_config_across_subcommands(tmp_path: Path, monkeypatch: Any) -> None:
    cfg_a = tmp_path / "track_a_mlr.json"
    cfg_override = tmp_path / "override_mlr.json"
    cfg_a.write_text('{"sessions": []}\n', encoding="utf-8")
    cfg_override.write_text('{"sessions": []}\n', encoding="utf-8")
    monkeypatch.delenv("COLAB_CLI_CONFIG", raising=False)

    state_root = tmp_path / "state"
    run_key = "cli-cfg-1234567890ab"
    run_dir = state_root / "runs" / run_key
    store = StateStore.create_initial(
        state_path=run_dir / "run_state.json",
        run_key=run_key,
        task="cli-cfg",
        commit_sha="1234567890abcdef1234567890abcdef12345678",
        commit_short="1234567890ab",
        branch="exp/cli-cfg-20261211",
        dirty=False,
        patch_sha256=None,
        plan_sha256="c" * 64,
        gpu_priority=["L4"],
        cu_budget=20.0,
        max_gpu_hours=2.0,
        step_ids=["train"],
        colab_config=str(cfg_a),
    )
    store.data["state"] = RunState.RUNNING.value
    store.data["current"] = {
        "attempt": 1,
        "session": "mlr-cli-cfg-a1",
        "gpu": "L4",
        "run_id": run_key,
        "active_job": "step-train-a1",
        "active_step": "train",
    }
    store.release_lock(save=True)

    seen_op_cfgs: list[str | None] = []
    seen_bridge_cfgs: list[str | None] = []

    class _FakeOp:
        def __init__(self, *, colab_config: str | None = None, **_: Any) -> None:
            self.colab_config = colab_config
            seen_op_cfgs.append(colab_config)

        def job_progress(self, *, session: str, job: str, **_: Any) -> dict[str, Any]:
            return {"session": session, "job": job, "state": "running"}

        def stop(self, session: str, **_: Any) -> dict[str, Any]:
            return {"stopped": True, "verified": True, "usage_after": {"balance": 100.0, "rate_per_hr": 0.0}}

        def job_kill(self, **_: Any) -> dict[str, Any]:
            return {"killed": True}

        def stop_orphans(self, **_: Any) -> dict[str, Any]:
            return {"stopped": [], "unstoppable_orphans": []}

    class _FakeBridge:
        def __init__(self, *, colab_config: str | None = None, **_: Any) -> None:
            self.colab_config = colab_config
            seen_bridge_cfgs.append(colab_config)

    # 1. status --remote in clean shell auto-fills persisted cfg_a (pure JSON stdout)
    with patch("colab_ml_runner.cli.OperatorAdapter", _FakeOp):
        r_st = cli_runner.invoke(
            app, ["status", run_key, "--remote", "--state-dir", str(state_root), "--json"]
        )
    assert r_st.exit_code == 0, r_st.stdout
    p_st = json.loads(r_st.stdout)
    assert p_st["ok"] is True
    assert p_st["data"]["colab_config"] == str(cfg_a.resolve())
    assert p_st["data"]["colab_config_name"] == "track_a_mlr.json"
    assert seen_op_cfgs[-1] == str(cfg_a.resolve())

    # 2. status --remote --colab-config override wins over persisted
    with patch("colab_ml_runner.cli.OperatorAdapter", _FakeOp):
        r_ov = cli_runner.invoke(
            app,
            [
                "status",
                run_key,
                "--remote",
                "--colab-config",
                str(cfg_override),
                "--state-dir",
                str(state_root),
                "--json",
            ],
        )
    assert r_ov.exit_code == 0
    assert seen_op_cfgs[-1] == str(cfg_override.resolve())

    # 3. teardown auto-fills persisted cfg_a
    with patch("colab_ml_runner.cli.OperatorAdapter", _FakeOp):
        r_td = cli_runner.invoke(app, ["teardown", run_key, "--state-dir", str(state_root), "--json"])
    assert r_td.exit_code == 0
    assert seen_op_cfgs[-1] == str(cfg_a.resolve())

    # 4. sweep accepts --colab-config
    with patch("colab_ml_runner.cli.OperatorAdapter", _FakeOp):
        r_sw = cli_runner.invoke(
            app, ["sweep", "--colab-config", str(cfg_override), "--state-dir", str(state_root), "--json"]
        )
    assert r_sw.exit_code == 0
    assert seen_op_cfgs[-1] == str(cfg_override.resolve())

    # 5. resume forwards persisted colab_config to BOTH OperatorAdapter and BridgeAdapter
    plan_file = run_dir / "plan.toml"
    plan_file.write_text(
        'task = "cli-cfg"\ngpu_priority = ["L4"]\ncu_budget = 20\nmax_gpu_hours = 2\n'
        '[[steps]]\nid = "train"\nkind = "train"\nio = "overlap"\ncmd = "echo ok"\n',
        encoding="utf-8",
    )

    class _DummyOrch:
        def __init__(self, *, operator: Any, bridge: Any, **_: Any) -> None:
            self.operator = operator
            self.bridge = bridge

        def run(self, *_: Any, **__: Any) -> dict[str, Any]:
            return {"run_key": run_key, "state": "DONE"}

    with (
        patch("colab_ml_runner.cli.OperatorAdapter", _FakeOp),
        patch("colab_ml_runner.cli.BridgeAdapter", _FakeBridge),
        patch("colab_ml_runner.cli.RunOrchestrator", _DummyOrch),
    ):
        r_res = cli_runner.invoke(app, ["resume", run_key, "--state-dir", str(state_root), "--json"])
    assert r_res.exit_code == 0
    assert seen_op_cfgs[-1] == str(cfg_a.resolve())
    assert seen_bridge_cfgs[-1] == str(cfg_a.resolve())


def test_v03_mlr_step_env_probes_gpu_sampler_na_tolerance_and_exit75(tmp_path: Path) -> None:
    mlr_step = _load_mlr_step_module()

    # 1. Sampler unit test with [N/A] power.draw and multi-sample percentile accuracy
    smi_outputs = iter(
        [
            "30, 12, 1800, 97887, [N/A]\n",
            "36, 14, 1975, 97887, [N/A]\n",
            "42, 16, 1900, 97887, [N/A]\n",
        ]
    )

    def _fake_smi_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        out = next(smi_outputs, "36, 14, 1975, 97887, [N/A]\n")
        return subprocess.CompletedProcess(args=["nvidia-smi"], returncode=0, stdout=out, stderr="")

    with (
        patch.object(mlr_step.shutil, "which", return_value="/usr/bin/nvidia-smi"),
        patch.object(mlr_step.subprocess, "run", side_effect=_fake_smi_run),
    ):
        sampler = mlr_step._GpuSampler(gpu="G4", interval_s=30.0)
        sampler._smi_bin = "/usr/bin/nvidia-smi"
        sampler._sample_once()
        sampler._sample_once()
        sampler._sample_once()
        summary = sampler.stop_and_summarize()

    assert summary is not None
    assert summary["samples"] == 3
    assert summary["gpu_util_p50"] == 36.0
    assert summary["gpu_util_p90"] == 40.8
    assert summary["gpu_util_max"] == 42.0
    assert summary["vram_peak_mb"] == 1975.0
    assert summary["vram_total_mb"] == 97887.0
    assert summary["vram_peak_pct"] == 2.02
    assert summary["power_mean_w"] is None  # [N/A] tolerated without dropping GPU util / VRAM

    # 2. CPU step skips sampler completely
    cpu_sampler = mlr_step._GpuSampler(gpu="CPU", interval_s=0.05)
    cpu_sampler.start()
    assert cpu_sampler._thread is None
    assert cpu_sampler.stop_and_summarize() is None

    # 3. Subprocess invocation: verifies MLR_SCRATCH_DIR/CPU_COUNT/SHM_FREE_MB + Exit 75 still writes gpu_metrics
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    scratch_dir = tmp_path / "scratch"
    code_dir = tmp_path / "code"
    code_dir.mkdir()

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    if os.name == "nt":
        smi_stub = fake_bin / "nvidia-smi.cmd"
        smi_stub.write_text("@echo 36, 14, 1975, 97887, [N/A]\r\n", encoding="utf-8")
    else:
        smi_stub = fake_bin / "nvidia-smi"
        smi_stub.write_text("#!/bin/sh\necho '36, 14, 1975, 97887, [N/A]'\n", encoding="utf-8")
        os.chmod(smi_stub, 0o755)

    child_script = code_dir / "probe_and_stop75.py"
    child_script.write_text(
        "import json, os, pathlib, time\n"
        "time.sleep(0.25)\n"
        "info = {\n"
        "    'scratch': os.environ['MLR_SCRATCH_DIR'],\n"
        "    'cpu_count': int(os.environ['MLR_CPU_COUNT']),\n"
        "    'shm_free_mb': int(os.environ['MLR_SHM_FREE_MB']),\n"
        "}\n"
        "assert pathlib.Path(info['scratch']).is_dir()\n"
        "assert info['cpu_count'] >= 1\n"
        "assert info['shm_free_mb'] >= 0\n"
        "pathlib.Path(os.environ['MLR_OUT'], 'results', 'probes.json').write_text(json.dumps(info))\n"
        "raise SystemExit(75)\n",
        encoding="utf-8",
    )

    step_env = dict(os.environ)
    step_env["PATH"] = str(fake_bin) + os.pathsep + step_env.get("PATH", "")

    proc = subprocess.run(
        [
            sys.executable,
            str(REMOTE_STEP_PATH),
            "--step-id",
            "train_seed42",
            "--cmd",
            f'"{sys.executable}" "{child_script}"',
            "--cwd",
            str(code_dir),
            "--out-dir",
            str(out_dir),
            "--ckpt-dir",
            str(ckpt_dir),
            "--scratch-dir",
            str(scratch_dir),
            "--gpu-sample-interval",
            "0.05",
            "--stop-file",
            str(tmp_path / "STOP"),
            "--run-id",
            "demo-G4-1234567890ab",
            "--attempt",
            "1",
            "--gpu",
            "G4",
            "--session",
            "mlr-demo-a1",
            "--io-policy",
            "overlap",
        ],
        env=step_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 75, proc.stderr
    marker = json.loads((out_dir / "steps" / "train_seed42.json").read_text(encoding="utf-8"))
    validate_against_schema(marker, "step_marker.schema.json")
    assert marker["status"] == "stopped"
    assert marker["env"]["MLR_SCRATCH_DIR"] == str(scratch_dir)
    assert int(marker["env"]["MLR_CPU_COUNT"]) >= 1
    assert int(marker["env"]["MLR_SHM_FREE_MB"]) >= 0
    assert marker["gpu_metrics"] is not None
    assert marker["gpu_metrics"]["samples"] >= 1
    assert marker["gpu_metrics"]["gpu_util_p50"] == 36.0
    assert marker["gpu_metrics"]["vram_peak_mb"] == 1975.0
    assert marker["gpu_metrics"]["power_mean_w"] is None
    assert "gpu_util_p50=36.0%" in proc.stdout

    # Also verify build_mlr_step_cmd passes --scratch-dir
    plan = parse_plan_dict(
        {
            "task": "cmd-check",
            "gpu_priority": ["L4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    rendered = build_mlr_step_cmd(
        step=plan.steps[0],
        job_name="step-s1-a1",
        run_id="cmd-check-aabbccddeeff",
        attempt=1,
        gpu="L4",
        session="mlr-cmd-a1",
        io_quiet_verified=False,
        inputs_map={},
        venv_path=None,
    )
    assert "--scratch-dir /content/mlr/scratch" in rendered


def test_v03_mlr_step_process_group_cleanup_posix_contract() -> None:
    mlr_step = _load_mlr_step_module()
    killpg_calls: list[tuple[int, int]] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, sig))
        if sig == 0:
            raise ProcessLookupError()

    class _FakeProc:
        pid = 43210

        def poll(self) -> int:
            return 0

    with (
        patch.object(mlr_step.os, "name", "posix"),
        patch.object(mlr_step.os, "killpg", _fake_killpg, create=True),
    ):
        mlr_step._cleanup_process_group(_FakeProc(), used_new_session=True)

    assert killpg_calls[0] == (43210, signal.SIGTERM)
    assert any(sig == 0 for _, sig in killpg_calls)


def test_v03_step_metrics_ingestion_live_warn_and_diagnose_alerts(tmp_path: Path) -> None:
    # 1. Direct alert threshold & false-positive checks
    low_g4 = {
        "sample_interval_s": 30.0,
        "samples": 47,
        "gpu_util_mean": 36.4,
        "gpu_util_p50": 36.0,
        "gpu_util_p90": 41.0,
        "gpu_util_max": 48.0,
        "vram_peak_mb": 1975.0,
        "vram_total_mb": 97887.0,
        "vram_peak_pct": 2.02,
    }
    alert_low = evaluate_step_gpu_alert(
        step_id="unimodal_sat_half", kind="train", gpu="G4", duration_s=1420.0, gpu_metrics=low_g4
    )
    assert alert_low is not None
    assert alert_low["code"] == "low_gpu_util"
    assert alert_low["severity"] == "high"
    assert alert_low["likely_cause"] == "cpu_dataloader_or_io_bottleneck_and_gpu_overprovisioned"
    assert "L4" in alert_low["suggestion"]
    assert "[WARN] low_gpu_util" in alert_low["suggestion"]

    # Short step (<180s) -> suppressed!
    assert (
        evaluate_step_gpu_alert(
            step_id="quick_smoke", kind="train", gpu="G4", duration_s=120.0, gpu_metrics=low_g4
        )
        is None
    )
    # CPU step -> suppressed!
    assert (
        evaluate_step_gpu_alert(
            step_id="cpu_step", kind="train", gpu="CPU", duration_s=500.0, gpu_metrics=low_g4
        )
        is None
    )
    # Healthy GPU step -> suppressed!
    healthy = {**low_g4, "gpu_util_p50": 86.0, "gpu_util_p90": 93.0}
    assert (
        evaluate_step_gpu_alert(
            step_id="fast_train", kind="train", gpu="L4", duration_s=1200.0, gpu_metrics=healthy
        )
        is None
    )
    # CPU-only step on GPU VM -> distinct gpu_unused_on_gpu_vm alert!
    unused = {**low_g4, "gpu_util_p50": 0.0, "gpu_util_p90": 0.0, "vram_peak_mb": 0.0, "vram_peak_pct": 0.0}
    alert_unused = evaluate_step_gpu_alert(
        step_id="lgbm_ships", kind="train", gpu="G4", duration_s=240.0, gpu_metrics=unused
    )
    assert alert_unused is not None
    assert alert_unused["code"] == "gpu_unused_on_gpu_vm"

    # 2. Full orchestrator flow ingests marker gpu_metrics (0 extra RPCs) + emits live [WARN] + diagnose alerts
    plan = parse_plan_dict(
        {
            "task": "gpu-obs",
            "gpu_priority": ["G4"],
            "cu_budget": 40.0,
            "max_gpu_hours": 4.0,
            "ckpt_watch_mode": "copy",
            "steps": [
                {"id": "train_main", "kind": "train", "io": "overlap", "cmd": "python train.py"},
            ],
        }
    )

    class _MarkerGpuBridge(RichFakeBridge):
        def drive_exists(self, remote_drive_rel: str) -> dict[str, Any]:
            if remote_drive_rel.endswith("/steps/train_main.json"):
                return {"exists": True, "size": 512}
            return super().drive_exists(remote_drive_rel)

        def drive_cat(self, remote_drive_rel: str) -> dict[str, Any]:
            if remote_drive_rel.endswith("/steps/train_main.json"):
                marker = {
                    "schema_version": 1,
                    "step_id": "train_main",
                    "status": "done",
                    "attempt": 1,
                    "gpu": "G4",
                    "session": "mlr-gpu-obs-a1",
                    "started_at": "2026-12-11T00:00:00Z",
                    "ended_at": "2026-12-11T00:25:00Z",
                    "exit_code": 0,
                    "duration_s": 1500.0,
                    "io_policy": "overlap",
                    "io_quiet_verified": False,
                    "resumed_from_ckpt": None,
                    "env": {},
                    "outputs": [],
                    "log": "logs/train_main.attempt1.log",
                    "gpu_metrics": low_g4,
                }
                return {"content": json.dumps(marker)}
            return super().drive_cat(remote_drive_rel)

    status_msgs: list[str] = []
    state_root = tmp_path / "state"
    marker_bridge = _MarkerGpuBridge()
    clock_fn, sleep_fn = _make_clock()
    orch = RunOrchestrator(
        operator=RichFakeOperator(gpu_sequence=["G4"]),
        bridge=marker_bridge,
        git=MockGit(),
        state_root=state_root,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=sleep_fn,
        clock_fn=clock_fn,
        status_callback=status_msgs.append,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    run_key = res["run_key"]
    run_dir = state_root / "runs" / run_key

    # Live warning fired immediately at step end
    assert any("[WARN] low_gpu_util" in m and "train_main" in m for m in status_msgs)

    # Local run_state.json holds gpu_metrics and validates against schema
    st_data = json.loads((run_dir / "run_state.json").read_text(encoding="utf-8"))
    validate_against_schema(st_data, "run_state.schema.json")
    assert st_data["steps"]["train_main"]["gpu_metrics"]["gpu_util_p50"] == 36.0
    assert st_data["steps"]["train_main"]["duration_s"] == 1500.0

    # Resume reconciliation backfills gpu_metrics from Drive marker
    reconciled_store = StateStore.load(run_dir / "run_state.json")
    reconciled_store.data["steps"]["train_main"].pop("gpu_metrics", None)
    reconciled_store.data["steps"]["train_main"]["status"] = "running"
    orch._reconcile_steps_from_drive(plan, reconciled_store)
    assert reconciled_store.data["steps"]["train_main"]["status"] == "done"
    assert reconciled_store.data["steps"]["train_main"]["gpu_metrics"]["gpu_util_p50"] == 36.0

    # diagnose single + --all surface alerts & stay strictly < 20 KB
    diag = diagnose_run(run_dir, max_summary_bytes=DIAGNOSE_SUMMARY_MAX_BYTES)
    assert len(json.dumps(diag, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= DIAGNOSE_SUMMARY_MAX_BYTES
    assert len(diag["gpu_utilization"]["steps"]) == 1
    assert diag["gpu_utilization"]["steps"][0]["gpu_util_p50"] == 36.0
    assert len(diag["gpu_utilization"]["alerts"]) == 1
    assert diag["gpu_utilization"]["alerts"][0]["code"] == "low_gpu_util"
    assert "L4" in diag["gpu_utilization"]["alerts"][0]["suggestion"]

    diag_all = diagnose_all(state_root, last=5)
    assert len(diag_all["gpu_utilization_alerts"]) == 1
    assert any(p["category"] == "gpu_utilization" for p in diag_all["optimization_priorities"])
    assert diag_all["runs"][0]["low_gpu_util_alerts"] == 1


def test_v03_validate_warns_multi_step_mirror_and_skill_doc_has_checklist(tmp_path: Path) -> None:
    # 1. Multi-step plan with default ckpt_watch_mode='mirror' + G4 without min_vram_gb -> both warnings
    p_mirror = tmp_path / "mirror.toml"
    p_mirror.write_text(
        'task = "multi-mirror"\n'
        'gpu_priority = ["G4", "A100"]\n'
        "cu_budget = 40\n"
        "max_gpu_hours = 4\n"
        '[[steps]]\nid = "s1"\nkind = "train"\nio = "overlap"\ncmd = "echo 1"\n'
        '[[steps]]\nid = "s2"\nkind = "eval"\nio = "overlap"\ncmd = "echo 2"\n',
        encoding="utf-8",
    )
    r1 = cli_runner.invoke(app, ["validate", str(p_mirror), "--json"])
    assert r1.exit_code == 0, r1.stdout
    d1 = json.loads(r1.stdout)["data"]
    assert d1["valid"] is True
    codes1 = {w["code"] for w in d1["warnings"]}
    assert "multi_step_mirror_ckpt" in codes1
    assert "large_gpu_without_min_vram" in codes1
    mirror_msg = next(w["message"] for w in d1["warnings"] if w["code"] == "multi_step_mirror_ckpt")
    assert "copy" in mirror_msg

    # 2. Multi-step plan with ckpt_watch_mode='copy' and L4/A100 -> zero warnings
    p_copy = tmp_path / "copy.toml"
    p_copy.write_text(
        'task = "multi-copy"\n'
        'gpu_priority = ["A100", "L4"]\n'
        'ckpt_watch_mode = "copy"\n'
        "cu_budget = 40\n"
        "max_gpu_hours = 4\n"
        '[[steps]]\nid = "s1"\nkind = "train"\nio = "overlap"\ncmd = "echo 1"\n'
        '[[steps]]\nid = "s2"\nkind = "eval"\nio = "overlap"\ncmd = "echo 2"\n',
        encoding="utf-8",
    )
    r2 = cli_runner.invoke(app, ["validate", str(p_copy), "--json"])
    assert r2.exit_code == 0, r2.stdout
    d2 = json.loads(r2.stdout)["data"]
    assert d2["valid"] is True
    assert d2["warnings"] == []

    # 3. SKILL.md documents GPU throughput checklist & v0.3 env probes
    skill_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
    for required_token in (
        "Pre-Flight Throughput & IO Audit",
        "MLR_SCRATCH_DIR",
        "MLR_CPU_COUNT",
        "MLR_SHM_FREE_MB",
        'ckpt_watch_mode = "copy"',
        "low_gpu_util",
    ):
        assert required_token in skill_text


def test_v03_watch_start_and_provisioning_not_found_trigger_bounded_preemption_retry(tmp_path: Path) -> None:
    """#333: NOT_FOUND (404/401) during PROVISIONING or RUNNING watch.start transitions PREEMPTED->ACQUIRING,
    bounded by max_preemptions; missing Drive artifacts on a live VM still fail fast without retrying."""
    from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError

    plan = parse_plan_dict(
        {
            "task": "preempt-boot",
            "gpu_priority": ["L4"],
            "cu_budget": 20.0,
            "max_gpu_hours": 2.0,
            "ckpt_watch_mode": "copy",
            "steps": [
                {"id": "s1", "kind": "train", "io": "overlap", "cmd": "python run.py", "resumable": True},
            ],
        }
    )

    # 1. PROVISIONING hits 404/401 on a1, watch.start hits 404/401 on a2 -> a3 succeeds (DONE)!
    class _FlakyBootBridge(RichFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.bootstrap_n = 0
            self.watch_n = 0

        def bootstrap(self, session: str, **kwargs: Any) -> dict[str, Any]:
            self.bootstrap_n += 1
            if self.bootstrap_n == 1:
                raise RunnerError(
                    ErrorClass.NOT_FOUND,
                    f"[colab] Session '{session}' appears to be lost (404/401). Cleaning up.",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                )
            return super().bootstrap(session, **kwargs)

        def watch_start(self, session: str, **kwargs: Any) -> dict[str, Any]:
            self.watch_n += 1
            if self.watch_n == 1:
                raise RunnerError(
                    ErrorClass.NOT_FOUND,
                    f"[colab] Session '{session}' appears to be lost (404/401). Cleaning up.",
                    exit_code=ExitCode.NOT_FOUND,
                    retryable=False,
                )
            return super().watch_start(session, **kwargs)

    op1 = RichFakeOperator(gpu_sequence=["L4", "L4", "L4"])
    clock1, sleep1 = _make_clock()
    root1 = tmp_path / "case1"
    orch1 = RunOrchestrator(
        operator=op1,
        bridge=_FlakyBootBridge(),
        git=MockGit(),
        state_root=root1,
        max_preemptions=3,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=sleep1,
        clock_fn=clock1,
    )
    res1 = orch1.run(plan)
    assert res1["state"] == "DONE"
    assert len(op1.acquire_calls) == 3
    st1 = json.loads((root1 / "runs" / res1["run_key"] / "run_state.json").read_text(encoding="utf-8"))
    hist_states = [h["state"] for h in st1["state_history"]]
    assert hist_states.count("PREEMPTED") == 2

    # 2. Repeated 404/401 during watch.start respects max_preemptions cap (no infinite loop!)
    class _AlwaysDropWatchBridge(RichFakeBridge):
        def watch_start(self, session: str, **kwargs: Any) -> dict[str, Any]:
            raise RunnerError(
                ErrorClass.NOT_FOUND,
                f"[colab] Session '{session}' appears to be lost (404/401). Cleaning up.",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
            )

    op2 = RichFakeOperator(gpu_sequence=["L4", "L4", "L4", "L4"])
    clock2, sleep2 = _make_clock()
    root2 = tmp_path / "case2"
    orch2 = RunOrchestrator(
        operator=op2,
        bridge=_AlwaysDropWatchBridge(),
        git=MockGit(),
        state_root=root2,
        max_preemptions=1,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=sleep2,
        clock_fn=clock2,
    )
    res2 = orch2.run(plan)
    assert res2["state"] == "FAILED"
    assert len(op2.acquire_calls) == 2  # a1 preempted (count=1 <= 1), a2 preempted (count=2 > 1 -> FAILED)

    # 3. Missing Drive snapshot NOT_FOUND while VM session is still alive fails fast (0 wasted retries!)
    plan_env = parse_plan_dict(
        {
            "task": "missing-snap",
            "gpu_priority": ["L4"],
            "cu_budget": 20.0,
            "max_gpu_hours": 2.0,
            "env_snapshot": "nonexistent-env",
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python run.py"}],
        }
    )

    class _MissingSnapBridge(RichFakeBridge):
        def unpack(self, session: str, **kwargs: Any) -> dict[str, Any]:
            raise RunnerError(
                ErrorClass.NOT_FOUND,
                "Snapshot 'nonexistent-env' not found on Drive.",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
            )

    op3 = RichFakeOperator(
        gpu_sequence=["L4", "L4"],
        live_sessions=[{"name": "mlr-missing-snap-a1", "gpu": "L4"}],
    )
    clock3, sleep3 = _make_clock()
    root3 = tmp_path / "case3"
    orch3 = RunOrchestrator(
        operator=op3,
        bridge=_MissingSnapBridge(),
        git=MockGit(),
        state_root=root3,
        max_preemptions=3,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        settle_min_stable_s=0.0,
        sleep_fn=sleep3,
        clock_fn=clock3,
    )
    try:
        orch3.run(plan_env)
        raise AssertionError("Expected NOT_FOUND for missing Drive snapshot")
    except RunnerError as exc:
        assert exc.exit_code == ExitCode.NOT_FOUND
    assert len(op3.acquire_calls) == 1

