"""Subprocess JSON contract tests for OperatorAdapter and BridgeAdapter."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from colab_ml_runner.adapters.bridge import BridgeAdapter
from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError


def _fake_ok(data: dict[str, Any]):
    captured: list[tuple[list[str], dict[str, str]]] = []

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((list(argv), dict(kwargs.get("env") or {})))
        payload = {"ok": True, "cmd": "test", "data": data, "duration_s": 0.01}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    return captured, _run


def test_operator_adapter_flags_and_env_propagation(tmp_path: Path) -> None:
    captured, runner = _fake_ok({"session": "prep-demo", "gpu": "CPU"})
    op_dir = tmp_path / "colab-operator"
    cfg_path = str(tmp_path / "colab.json")
    proxy_url = "http://127.0.0.1:18080"
    op = OperatorAdapter(
        project_dir=op_dir,
        proxy=proxy_url,
        auth="oauth2",
        colab_config=cfg_path,
        runner=runner,
    )
    res = op.acquire(session="prep-demo", priority=["CPU"])
    assert res["gpu"] == "CPU"
    argv, env = captured[0]
    assert "colab-operator" in argv
    assert "acquire" in argv
    assert "--priority" in argv and "CPU" in argv
    assert "--json" in argv
    assert "--proxy" in argv and proxy_url in argv
    assert "--auth" in argv and "oauth2" in argv
    assert "--colab-config" in argv and cfg_path in argv
    assert env["COLAB_OP_PROXY"] == proxy_url
    assert env["COLAB_OP_AUTH"] == "oauth2"
    assert env["COLAB_CLI_CONFIG"] == cfg_path
    assert "VIRTUAL_ENV" not in env
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["NO_COLOR"] == "1"


def test_bridge_adapter_hub_paths_and_guardrails(tmp_path: Path) -> None:
    captured, runner = _fake_ok({"ok": True})
    br = BridgeAdapter(
        project_dir=tmp_path / "colab-drive-bridge",
        hub_root="colab_hub",
        colab_config=str(tmp_path / "colab.json"),
        runner=runner,
    )
    br.push("mlr-demo-a1", src_vm="/content/mlr/out/demo-H100-1234567890ab", dest_drive_rel="outputs/demo-H100-1234567890ab")
    argv, _ = captured[0]
    assert "colab-drive-bridge" in argv
    assert "--colab-config" in argv
    assert "/colab_hub/outputs/demo-H100-1234567890ab" in argv
    assert "--json" in argv

    # Refuses /content/drive VM path
    with pytest.raises(RunnerError) as exc:
        br.pull("mlr-demo-a1", src_drive_rel="cache/hf/m", dest_vm="/content/drive/MyDrive/m")
    assert exc.value.exit_code == ExitCode.GUARDRAIL

    # Refuses Drive write outside allowed roots
    with pytest.raises(RunnerError) as exc2:
        br.push("mlr-demo-a1", src_vm="/content/mlr/out/x", dest_drive_rel="evil/path")
    assert exc2.value.exit_code == ExitCode.GUARDRAIL


def test_adapter_maps_error_json_exit_codes() -> None:
    def _run_fail(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload = {"ok": False, "cmd": "job.progress", "error": {"class": "NOT_FOUND", "message": "Session lost", "retryable": False}}
        return subprocess.CompletedProcess(argv, 5, stdout=json.dumps(payload), stderr="")

    op = OperatorAdapter(runner=_run_fail)
    with pytest.raises(RunnerError) as exc:
        op.job_progress(session="mlr-x-a1", job="train-a1")
    assert exc.value.error_class == ErrorClass.NOT_FOUND
    assert exc.value.exit_code == ExitCode.NOT_FOUND


def test_default_sibling_project_dirs_point_to_skills_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MLR_OPERATOR_PROJECT", raising=False)
    monkeypatch.delenv("MLR_BRIDGE_PROJECT", raising=False)
    op_dir = OperatorAdapter().project_dir
    br_dir = BridgeAdapter().project_dir
    runner_root = Path(__file__).resolve().parents[1]

    assert op_dir.name == "colab-operator"
    assert br_dir.name == "colab-drive-bridge"
    assert op_dir.parent == br_dir.parent
    assert op_dir.parent != runner_root
    assert runner_root not in op_dir.parents
    assert runner_root not in br_dir.parents
    assert (op_dir / "pyproject.toml").is_file()
    assert (br_dir / "pyproject.toml").is_file()
