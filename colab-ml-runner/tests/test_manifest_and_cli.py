"""R6 (manifest & 1-byte tamper exit 7) + Typer CLI JSON contract tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from colab_ml_runner.cli import app
from colab_ml_runner.errors import ExitCode, RunnerError
from colab_ml_runner.manifest import build_manifest, verify_output_dir
from colab_ml_runner.state import utc_now_iso

cli_runner = CliRunner()


def _create_sample_output_dir(out_dir: Path) -> Path:
    (out_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (out_dir / "logs").mkdir(parents=True, exist_ok=True)
    (out_dir / "results").mkdir(parents=True, exist_ok=True)
    (out_dir / "steps").mkdir(parents=True, exist_ok=True)

    (out_dir / "scripts" / "plan.toml").write_text('task = "demo"\n', encoding="utf-8")
    (out_dir / "scripts" / "commands.sh").write_text("#!/usr/bin/env bash\npython train.py\n", encoding="utf-8")
    (out_dir / "logs" / "train.attempt1.log").write_text("epoch 1 loss 0.42\n", encoding="utf-8")
    (out_dir / "results" / "metrics.json").write_text('{"acc": 0.95}\n', encoding="utf-8")
    (out_dir / "steps" / "train.json").write_text('{"step_id": "train", "status": "done"}\n', encoding="utf-8")

    build_manifest(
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
            "code_snapshot_sha256": "e" * 64,
        },
        gpu={
            "requested_priority": ["H100"],
            "acquired": "H100",
            "nvidia_smi_name": "NVIDIA H100",
            "driver": "550.54",
            "cuda": "12.4",
            "gpu_history": ["H100"],
        },
        env={"python": "3.12.3", "snapshot": None},
        inputs=[],
        steps=[{"id": "train", "status": "done", "attempts": 1, "io_policy": "overlap", "io_quiet_verified": False}],
        cu={
            "before": 1000.0,
            "after": 995.0,
            "consumed": 5.0,
            "wall_hours": 0.5,
            "official_rate_per_hr": 10.0,
            "actual_cu_per_hr": 10.0,
            "delta_pct": 0.0,
            "contaminated": False,
        },
    )
    return out_dir


def test_r6_manifest_verify_passes_and_1byte_tamper_exits_7(tmp_path: Path) -> None:
    out_dir = _create_sample_output_dir(tmp_path / "demo-H100-1234567890ab")
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    listed = {f["path"] for f in manifest["files"]}
    assert "scripts/plan.toml" in listed
    assert "scripts/commands.sh" in listed
    assert "logs/train.attempt1.log" in listed
    assert "results/metrics.json" in listed
    assert "manifest.json" not in listed

    # Verify passes
    ok = verify_output_dir(out_dir)
    assert ok["ok"] is True
    assert ok["verified_files"] == len(listed)

    # CLI verify passes with exit 0 and valid JSON
    res_ok = cli_runner.invoke(app, ["verify", str(out_dir), "--json"])
    assert res_ok.exit_code == 0
    payload_ok = json.loads(res_ok.stdout)
    assert payload_ok["ok"] is True

    # Tamper 1 byte in results/metrics.json -> verify exits 7 (INTEGRITY)
    metrics_path = out_dir / "results" / "metrics.json"
    raw = bytearray(metrics_path.read_bytes())
    raw[raw.index(ord("5"))] = ord("6")  # 0.95 -> 0.96 (1-byte tamper, same file size!)
    metrics_path.write_bytes(bytes(raw))

    with pytest.raises(RunnerError) as exc:
        verify_output_dir(out_dir)
    assert exc.value.exit_code == ExitCode.INTEGRITY

    res_bad = cli_runner.invoke(app, ["verify", str(out_dir), "--json"])
    assert res_bad.exit_code == int(ExitCode.INTEGRITY)
    payload_bad = json.loads(res_bad.stdout)
    assert payload_bad["ok"] is False
    assert payload_bad["error"]["class"] == "INTEGRITY"


def test_cli_init_and_validate_json(tmp_path: Path) -> None:
    plan_file = tmp_path / "plan.toml"
    r1 = cli_runner.invoke(app, ["init", "--task", "cli-smoke", "--out", str(plan_file), "--json"])
    assert r1.exit_code == 0
    p1 = json.loads(r1.stdout)
    assert p1["ok"] is True
    assert p1["data"]["task"] == "cli-smoke"

    r2 = cli_runner.invoke(app, ["validate", str(plan_file), "--json"])
    assert r2.exit_code == 0
    p2 = json.loads(r2.stdout)
    assert p2["ok"] is True
    assert p2["data"]["valid"] is True

    # Missing run status returns NOT_FOUND (exit 5)
    r3 = cli_runner.invoke(app, ["status", "nonexistent-run", "--state-dir", str(tmp_path), "--json"])
    assert r3.exit_code == int(ExitCode.NOT_FOUND)
    p3 = json.loads(r3.stdout)
    assert p3["ok"] is False
    assert p3["error"]["class"] == "NOT_FOUND"
