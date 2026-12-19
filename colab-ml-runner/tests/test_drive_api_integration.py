"""Integration unit tests for drive-api backend, quiet-IO detection, batched PROVISIONING, and teardown OAuth cleanup."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from colab_ml_runner.adapters.bridge import BridgeAdapter
from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.errors import ExitCode, RunnerError
from colab_ml_runner.observability import infer_tool_and_op
from colab_ml_runner.plan import parse_plan_dict
from colab_ml_runner.stages import RunOrchestrator
from colab_ml_runner.steps import check_rclone_idle

from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator, _make_clock


def _fake_ok_runner() -> tuple[list[tuple[list[str], dict[str, str]]], Any]:
    captured: list[tuple[list[str], dict[str, str]]] = []

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((list(argv), dict(kwargs.get("env") or {})))
        payload = {"ok": True, "cmd": "test", "data": {"ok": True}, "duration_s": 0.01}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    return captured, _run


def test_bridge_adapter_defaults_to_drive_api_and_respects_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COLAB_BRIDGE_BACKEND", raising=False)
    captured, runner = _fake_ok_runner()
    br = BridgeAdapter(colab_config=str(tmp_path / "colab.json"), runner=runner)
    assert br.backend == "drive-api"
    br.bootstrap("mlr-demo-a1")
    argv, env = captured[0]
    assert "--backend" in argv
    assert argv[argv.index("--backend") + 1] == "drive-api"
    assert env["COLAB_BRIDGE_BACKEND"] == "drive-api"
    assert infer_tool_and_op(argv) == ("colab-drive-bridge", "bootstrap")

    # Explicit rclone override (manual fallback switch)
    captured2, runner2 = _fake_ok_runner()
    br_rclone = BridgeAdapter(backend="rclone", runner=runner2)
    br_rclone.drive_upload("a.txt", "runs/x/a.txt")
    argv2, env2 = captured2[0]
    assert argv2[argv2.index("--backend") + 1] == "rclone"
    assert env2["COLAB_BRIDGE_BACKEND"] == "rclone"
    assert infer_tool_and_op(argv2) == ("colab-drive-bridge", "drive.upload")

    # Env override COLAB_BRIDGE_BACKEND=rclone
    monkeypatch.setenv("COLAB_BRIDGE_BACKEND", "rclone")
    assert BridgeAdapter(runner=runner2).backend == "rclone"

    # Invalid backend -> USAGE (exit 2)
    with pytest.raises(RunnerError) as exc_bad:
        BridgeAdapter(backend="invalid-backend", runner=runner2)
    assert exc_bad.value.exit_code == ExitCode.USAGE


def test_check_rclone_idle_monitors_both_rclone_and_drive_api_and_is_fail_closed() -> None:
    seen_code: list[str] = []

    class _CaptureOp:
        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

        def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
            seen_code.append(code)
            return {"stdout": self.stdout, "returncode": 0}

    assert check_rclone_idle(_CaptureOp("RCLONE_PIDS=\n"), "s1") is True  # type: ignore[arg-type]
    assert "pgrep', '-x', 'rclone'" in seen_code[-1]
    assert "pgrep', '-f', '/tmp/cdb/drive_api.py'" in seen_code[-1]
    assert "b'RCLONE_PIDS='" in seen_code[-1]  # immune to self-matching via pgrep -f

    # Active drive_api.py or rclone process -> busy (False)
    assert check_rclone_idle(_CaptureOp("RCLONE_PIDS=9999:S\n"), "s1") is False  # type: ignore[arg-type]
    # Stopped (SIGSTOP) or zombie -> idle (True)
    assert check_rclone_idle(_CaptureOp("RCLONE_PIDS=9999:T 8888:Z\n"), "s1") is True  # type: ignore[arg-type]
    # Missing sentinel -> fail-closed (False)
    assert check_rclone_idle(_CaptureOp("unexpected output\n"), "s1") is False  # type: ignore[arg-type]


def test_operator_upload_text_files_batches_into_single_exec_file() -> None:
    seen_scripts: list[str] = []

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert "-f" in argv
        script_path = Path(argv[argv.index("-f") + 1])
        assert script_path.is_file()
        seen_scripts.append(script_path.read_text(encoding="utf-8"))
        payload = {"ok": True, "cmd": "exec", "data": {"stdout": "UPLOAD_BATCH_OK count=3\n"}, "duration_s": 0.01}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    op = OperatorAdapter(runner=_run)
    res = op.upload_text_files(
        "s1",
        [
            ("/content/mlr/mlr_step.py", "print(1)\n", 0o755),
            ("/content/mlr/out/r1/scripts/plan.toml", "task = 'x'\n", 0o644),
            ("/content/mlr/out/r1/scripts/commands.sh", "echo hi\n", 0o755),
        ],
    )
    assert len(seen_scripts) == 1
    assert "/content/mlr/mlr_step.py" in seen_scripts[0]
    assert "/content/mlr/out/r1/scripts/plan.toml" in seen_scripts[0]
    assert "/content/mlr/out/r1/scripts/commands.sh" in seen_scripts[0]
    assert "UPLOAD_BATCH_OK" in res["stdout"]


def test_orchestrator_batches_provision_uploads_verifies_ckpt_checksum_and_cleans_oauth_on_teardown(
    tmp_path: Path,
) -> None:
    plan = parse_plan_dict(
        {
            "task": "drvapi",
            "gpu_priority": ["L4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "transfer_backend": "drive-api",
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    assert plan.transfer_backend == "drive-api"

    batch_uploads: list[list[str]] = []
    single_uploads: list[str] = []
    teardown_execs: list[str] = []

    class _BatchOp(RichFakeOperator):
        def upload_text_files(self, session: str, files: Any) -> dict[str, Any]:
            batch_uploads.append([p for p, _, _ in files])
            return {"stdout": f"UPLOAD_BATCH_OK count={len(files)}\n", "returncode": 0}

        def upload_text_file(self, session: str, remote_path: str, content: str, **kwargs: Any) -> dict[str, Any]:
            single_uploads.append(remote_path)
            return super().upload_text_file(session, remote_path, content, **kwargs)

        def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
            if "/tmp/cdb/drive_oauth.json" in code:
                teardown_execs.append(code)
                # Even if cleanup raises (e.g. session lost), teardown MUST still stop cleanly!
                raise RuntimeError("simulated dead session during cleanup")
            return super().exec_code(session, code, **kwargs)

    class _CkptBridge(RichFakeBridge):
        backend = "drive-api"

        def drive_exists(self, remote_drive_rel: str) -> dict[str, Any]:
            if remote_drive_rel.startswith("ckpt/"):
                return {"exists": True, "size": 1024}
            return super().drive_exists(remote_drive_rel)

    op = _BatchOp(gpu_sequence=["L4"])
    bridge = _CkptBridge()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "state",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"

    # PROVISIONING batched mlr_step.py + plan.toml + commands.sh into 1 upload_text_files call!
    assert len(batch_uploads) == 1
    assert "/content/mlr/mlr_step.py" in batch_uploads[0]
    assert any(p.endswith("/scripts/plan.toml") for p in batch_uploads[0])
    assert any(p.endswith("/scripts/commands.sh") for p in batch_uploads[0])
    assert "/content/mlr/mlr_step.py" not in single_uploads

    # Teardown attempted to scrub /tmp/cdb/drive_oauth.json + drive_token.json and still stopped VM!
    assert len(teardown_execs) == 1
    assert "/tmp/cdb/drive_token.json" in teardown_execs[0]
    assert len(op.stopped_sessions) == 1

    # transfer_backend persisted in run_state.json
    st_file = tmp_path / "state" / "runs" / "drvapi-aabbccddeeff" / "run_state.json"
    st_data = json.loads(st_file.read_text(encoding="utf-8"))
    assert st_data["config"]["transfer_backend"] == "drive-api"

    # Verify ckpt pull on attempt > 1 forces checksum=True!
    bridge.calls.clear()
    orch._provision_vm(plan, state=type("S", (), {"run_key": "drvapi-aabbccddeeff", "data": st_data})(), session="s2", gpu="L4", run_id="drvapi-aabbccddeeff", active_attempt=2)  # type: ignore[arg-type]
    ckpt_pulls = [kw for name, kw in bridge.calls if name == "pull" and str(kw.get("src_drive_rel", "")).startswith("ckpt/")]
    assert len(ckpt_pulls) == 1
    assert ckpt_pulls[0].get("checksum") is True
