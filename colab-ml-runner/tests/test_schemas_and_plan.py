"""R1: Validate all 5 JSON Schemas exist and validate plan, run_state, step_marker, manifest, and cu_ledger."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from colab_ml_runner.errors import ExitCode, RunnerError
from colab_ml_runner.ledger import CULedger
from colab_ml_runner.manifest import build_manifest
from colab_ml_runner.plan import SCHEMAS_DIR, load_plan, render_default_plan_toml, validate_against_schema
from colab_ml_runner.state import StateStore, utc_now_iso

REPO_ROOT = Path(__file__).resolve().parents[1]
REMOTE_STEP = REPO_ROOT / "src" / "colab_ml_runner" / "remote" / "mlr_step.py"


def test_all_five_schemas_exist() -> None:
    expected = [
        "plan.schema.json",
        "run_state.schema.json",
        "step_marker.schema.json",
        "manifest.schema.json",
        "cu_ledger.schema.json",
    ]
    for name in expected:
        p = SCHEMAS_DIR / name
        assert p.is_file(), f"Missing schema: {name}"
        parsed = json.loads(p.read_text(encoding="utf-8"))
        assert "$schema" in parsed


def test_example_and_generated_plan_validate_against_schema(tmp_path: Path) -> None:
    example_plan = load_plan(REPO_ROOT / "templates" / "plan.example.toml")
    assert example_plan.task == "llm-bench"
    assert len(example_plan.steps) == 2
    validate_against_schema(example_plan.to_dict(), "plan.schema.json")

    gen_path = tmp_path / "plan.toml"
    gen_path.write_text(render_default_plan_toml("my-task"), encoding="utf-8")
    gen_plan = load_plan(gen_path)
    validate_against_schema(gen_plan.to_dict(), "plan.schema.json")


def test_plan_rejects_invalid_gpu_and_content_drive_venv(tmp_path: Path) -> None:
    bad_gpu = tmp_path / "bad_gpu.toml"
    bad_gpu.write_text(
        'task="t"\ngpu_priority=["V100"]\ncu_budget=10\nmax_gpu_hours=1\n'
        '[[steps]]\nid="s1"\nkind="train"\nio="overlap"\ncmd="echo hi"\n',
        encoding="utf-8",
    )
    with pytest.raises(RunnerError) as exc:
        load_plan(bad_gpu)
    assert exc.value.exit_code in (ExitCode.USAGE, ExitCode.GUARDRAIL)

    bad_venv = tmp_path / "bad_venv.toml"
    bad_venv.write_text(
        'task="t"\ngpu_priority=["T4"]\ncu_budget=10\nmax_gpu_hours=1\nvenv_path="/content/drive/MyDrive/venv"\n'
        '[[steps]]\nid="s1"\nkind="train"\nio="overlap"\ncmd="echo hi"\n',
        encoding="utf-8",
    )
    with pytest.raises(RunnerError) as exc2:
        load_plan(bad_venv)
    assert exc2.value.exit_code == ExitCode.GUARDRAIL


def test_run_state_ledger_marker_and_manifest_validate_against_schemas(tmp_path: Path) -> None:
    # 1. run_state.schema.json
    store = StateStore.create_initial(
        state_path=tmp_path / "run_state.json",
        run_key="demo-1234567890ab",
        task="demo",
        commit_sha="1234567890abcdef1234567890abcdef12345678",
        commit_short="1234567890ab",
        branch="exp/demo-20261205",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["H100", "A100"],
        cu_budget=50.0,
        max_gpu_hours=4.0,
        step_ids=["train"],
    )
    validate_against_schema(store.data, "run_state.schema.json")

    # 2. cu_ledger.schema.json
    ledger = CULedger(tmp_path / "cu_ledger.jsonl", "demo-1234567890ab")
    ev = ledger.append(
        "preflight",
        attempt=0,
        session=None,
        gpu=None,
        balance=1000.0,
        rate_per_hr=0.0,
        active_assignments=0,
        own_sessions=0,
    )
    validate_against_schema(ev, "cu_ledger.schema.json")

    # 3. step_marker.schema.json (executed via actual remote/mlr_step.py!)
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    import os

    step_env = dict(os.environ)
    step_env["HF_TOKEN"] = "super-secret-token"
    proc = subprocess.run(
        [
            sys.executable,
            str(REMOTE_STEP),
            "--step-id",
            "train",
            "--cmd",
            f'{sys.executable} -c "import os, pathlib; assert os.environ[\'HF_HUB_OFFLINE\']==\'1\'; pathlib.Path(os.environ[\'MLR_OUT\'], \'results\', \'m.json\').write_text(\'{{}}\')"',
            "--cwd",
            str(code_dir),
            "--out-dir",
            str(out_dir),
            "--ckpt-dir",
            str(ckpt_dir),
            "--stop-file",
            str(tmp_path / "STOP"),
            "--run-id",
            "demo-H100-1234567890ab",
            "--attempt",
            "1",
            "--gpu",
            "H100",
            "--session",
            "mlr-demo-a1",
            "--io-policy",
            "overlap",
            "--env-keys",
            "HF_TOKEN",
        ],
        env=step_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    marker = json.loads((out_dir / "steps" / "train.json").read_text(encoding="utf-8"))
    validate_against_schema(marker, "step_marker.schema.json")
    assert marker["env"]["HF_HUB_OFFLINE"] == "1"
    assert marker["env"]["HF_TOKEN"] == "***"

    # 4. manifest.schema.json
    (out_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (out_dir / "scripts" / "plan.toml").write_text("task='demo'\n", encoding="utf-8")
    (out_dir / "scripts" / "commands.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    manifest = build_manifest(
        output_dir=out_dir,
        run_id="demo-H100-1234567890ab",
        run_key="demo-1234567890ab",
        task="demo",
        status="done",
        created_at=utc_now_iso(),
        finished_at=utc_now_iso(),
        commit={
            "sha": "1234567890abcdef1234567890abcdef12345678",
            "branch": "exp/demo-20261205",
            "dirty": False,
            "patch_sha256": None,
            "code_snapshot_sha256": "b" * 64,
        },
        gpu={
            "requested_priority": ["H100"],
            "acquired": "H100",
            "nvidia_smi_name": "NVIDIA H100 80GB",
            "driver": "550.54",
            "cuda": "12.4",
            "gpu_history": ["H100"],
        },
        env={"python": "3.12.3", "snapshot": None},
        inputs=[],
        steps=[{"id": "train", "status": "done", "attempts": 1, "io_policy": "overlap", "io_quiet_verified": False}],
        cu=ledger.summarize_total(),
    )
    validate_against_schema(manifest, "manifest.schema.json")
