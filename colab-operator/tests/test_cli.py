"""CLI integration tests (--json stdout purity, exit codes, error data, doctor auth, static guardrails)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from colab_operator import cli
from colab_operator.errors import ErrorClass, ExitCode, OperatorError
from colab_operator.usage import UsageInfo

runner = CliRunner()


def test_cli_usage_json_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli,
        "get_usage",
        lambda config=None, **kw: UsageInfo(
            balance=500.5, rate_per_hr=0.0, active_assignments=0, ts="2026-12-05T00:00:00Z"
        ),
    )
    result = runner.invoke(cli.app, ["usage", "--json"])
    assert result.exit_code == ExitCode.OK
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["ok"] is True
    assert payload["cmd"] == "usage"
    assert payload["data"]["balance"] == 500.5
    assert "duration_s" in payload


def test_cli_auth_error_json_exit_3(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_auth(config: Any = None, **kw: Any) -> Any:
        raise OperatorError(ErrorClass.AUTH, "401 Unauthorized", retryable=False, exit_code=ExitCode.AUTH)

    monkeypatch.setattr(cli, "get_usage", raise_auth)
    result = runner.invoke(cli.app, ["usage", "--json"])
    assert result.exit_code == ExitCode.AUTH
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is False
    assert payload["error"]["class"] == "AUTH"
    assert payload["error"]["retryable"] is False


def test_cli_error_includes_data_payload_for_missing_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Audit S3: job wait on missing job exits 1 and includes data.state == 'missing'."""

    def raise_missing(**kw: Any) -> Any:
        raise OperatorError(
            ErrorClass.UNKNOWN,
            "Job 'x' directory not found",
            exit_code=ExitCode.UNKNOWN,
            details={"state": "missing", "job": "x"},
        )

    monkeypatch.setattr(cli, "job_wait", raise_missing)
    result = runner.invoke(cli.app, ["job", "wait", "-s", "mlr-a1", "--job", "x", "--json"])
    assert result.exit_code == ExitCode.UNKNOWN
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is False
    assert payload["data"]["state"] == "missing"


def test_cli_acquire_invalid_gpu_json_exit_8() -> None:
    result = runner.invoke(
        cli.app,
        ["acquire", "-s", "mlr-bad", "--priority", "INVALID_GPU", "--json"],
    )
    assert result.exit_code == ExitCode.GUARDRAIL
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is False
    assert payload["error"]["class"] == "GUARDRAIL"


def test_cli_stop_orphans_missing_prefix_exit_8() -> None:
    result = runner.invoke(cli.app, ["stop", "--orphans", "--json"])
    assert result.exit_code == ExitCode.GUARDRAIL
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is False
    assert payload["error"]["class"] == "GUARDRAIL"


def test_cli_doctor_checks_auth_via_usage_not_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Audit O-3: `doctor` uses `colab usage` for auth verification because `colab sessions` swallows auth errors."""
    usage_called = False

    def fake_run_colab(args: list[str], **kw: Any) -> Any:
        return None

    def fake_get_usage(config: Any = None, **kw: Any) -> UsageInfo:
        nonlocal usage_called
        usage_called = True
        raise OperatorError(ErrorClass.AUTH, "invalid_grant", exit_code=ExitCode.AUTH)

    monkeypatch.setattr(cli, "run_colab", fake_run_colab)
    monkeypatch.setattr(cli, "get_usage", fake_get_usage)
    # Mock urllib opener so doctor test stays 100% offline.
    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))

    result = runner.invoke(cli.app, ["doctor", "--json"])
    assert result.exit_code == ExitCode.OK
    assert usage_called is True
    payload = json.loads(result.stdout.strip())
    assert payload["data"]["auth_usage"]["ok"] is False
    assert payload["data"]["auth_usage"]["error_class"] == "AUTH"
    assert payload["data"]["healthy"] is False


def test_static_no_drivemount_in_source() -> None:
    """Architecture spec §2 & §7: code must never call drivemount."""
    src_dir = Path(__file__).parent.parent / "src" / "colab_operator"
    for py_file in src_dir.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert "drivemount" not in content, f"Forbidden drivemount reference found in {py_file}"


def test_cli_job_launch_env_file_merges_with_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """P1-4: `job launch --env-file` merges with `--env` (--env overrides) and never prints secrets."""
    secret_val = "hf_CLI_ENV_FILE_SECRET_555"
    env_file = tmp_path / "secrets.env"
    env_file.write_text(
        f"# secrets\nexport HF_TOKEN={secret_val}\nOVERRIDE=from_file\n",
        encoding="utf-8",
    )

    captured: dict[str, Any] = {}

    def fake_launch_job(**kw: Any) -> dict[str, Any]:
        captured.update(kw)
        return {
            "job": kw["job"],
            "session": kw["session"],
            "pid": 1234,
            "pgid": 1234,
            "log": "/content/mlr/jobs/train/log",
            "job_dir": "/content/mlr/jobs/train",
        }

    monkeypatch.setattr(cli, "launch_job", fake_launch_job)
    result = runner.invoke(
        cli.app,
        [
            "job",
            "launch",
            "-s",
            "mlr-a1",
            "--job",
            "train",
            "--cmd",
            "python train.py",
            "--env-file",
            str(env_file),
            "--env",
            "OVERRIDE=from_cli",
            "--env",
            "EXTRA=yes",
            "--json",
        ],
    )
    assert result.exit_code == ExitCode.OK
    assert secret_val not in result.stdout
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is True
    assert captured["env_vars"] == {
        "HF_TOKEN": secret_val,
        "OVERRIDE": "from_cli",
        "EXTRA": "yes",
    }


def test_cli_job_launch_missing_env_file_exit_2(tmp_path: Path) -> None:
    """P1-4: Missing `--env-file` exits 2 (USAGE) with structured JSON error."""
    missing = tmp_path / "nope.env"
    result = runner.invoke(
        cli.app,
        [
            "job",
            "launch",
            "-s",
            "mlr-a1",
            "--job",
            "train",
            "--cmd",
            "python train.py",
            "--env-file",
            str(missing),
            "--json",
        ],
    )
    assert result.exit_code == ExitCode.USAGE
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is False
    assert payload["error"]["class"] == "USAGE"


def test_cli_acquire_passes_unlock_option_and_json_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stage 1: `colab-operator acquire --unlock A100=45m,L4=90m --json` forwards unlock cleanly."""
    captured: dict[str, Any] = {}

    def fake_acquire(**kw: Any) -> dict[str, Any]:
        captured.update(kw)
        return {
            "session": kw["session"],
            "gpu": "A100",
            "nvidia_smi_name": "NVIDIA A100-SXM4-40GB",
            "reused": False,
            "attempts": [],
            "waited_s": 12.5,
            "usage_before": None,
            "usage_after": None,
        }

    monkeypatch.setattr(cli, "acquire_session", fake_acquire)
    result = runner.invoke(
        cli.app,
        [
            "acquire",
            "-s",
            "mlr-unlock-cli",
            "--priority",
            "G4,A100,L4",
            "--unlock",
            "A100=45m,L4=90m",
            "--json",
        ],
    )
    assert result.exit_code == ExitCode.OK
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is True
    assert payload["data"]["gpu"] == "A100"
    assert captured["unlock"] == "A100=45m,L4=90m"


def test_cli_job_wait_forwards_keepalive_and_disconnect_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    """`job wait --keepalive --disconnect-threshold --json` forwards parsed values cleanly."""
    captured: dict[str, Any] = {}

    def fake_job_wait(**kw: Any) -> dict[str, Any]:
        captured.update(kw)
        return {
            "job": kw["job"],
            "session": kw["session"],
            "state": "exited",
            "exit_code": 0,
            "waited_s": 12.0,
            "keepalive_pings": 2,
        }

    monkeypatch.setattr(cli, "job_wait", fake_job_wait)
    result = runner.invoke(
        cli.app,
        [
            "job",
            "wait",
            "-s",
            "mlr-a1",
            "--job",
            "train",
            "--poll",
            "300s",
            "--keepalive",
            "45s",
            "--disconnect-threshold",
            "2",
            "--json",
        ],
    )
    assert result.exit_code == ExitCode.OK
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is True
    assert captured["poll_s"] == 300.0
    assert captured["keepalive_s"] == 45.0
    assert captured["disconnect_threshold"] == 2


def test_skill_docs_enforce_long_task_runner_rule() -> None:
    """Both colab-operator and colab-ml-runner SKILL.md document the >10min colab-ml-runner rule."""
    op_skill = (Path(__file__).parent.parent / "SKILL.md").read_text(encoding="utf-8")
    assert "超过 10 分钟" in op_skill
    assert "colab-ml-runner" in op_skill
    assert "--keepalive" in op_skill
    assert "--disconnect-threshold" in op_skill
    assert "--sibling-config" in op_skill
    assert "--sibling-config-dir" in op_skill
    assert "--sibling-recheck" in op_skill
    assert "--account-lock" in op_skill
    assert "COLAB_OPERATOR_SIBLING_CONFIGS" in op_skill


def test_cli_acquire_forwards_sibling_and_account_lock_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CLI `acquire` forwards repeatable --sibling-config, --sibling-config-dir, --sibling-recheck, and --account-lock."""
    captured: dict[str, Any] = {}
    sib1 = tmp_path / "track_b.json"
    sib2 = tmp_path / "track_c.json"
    sib_dir = tmp_path / "configs"
    lock_path = tmp_path / "account.lock"

    def fake_acquire(**kw: Any) -> dict[str, Any]:
        captured.update(kw)
        return {
            "session": kw["session"],
            "gpu": "H100",
            "nvidia_smi_name": "NVIDIA H100 80GB HBM3",
            "reused": False,
            "attempts": [],
            "waited_s": 0.5,
            "usage_before": None,
            "usage_after": None,
        }

    monkeypatch.setattr(cli, "acquire_session", fake_acquire)
    result = runner.invoke(
        cli.app,
        [
            "acquire",
            "-s",
            "mlr-sib-cli",
            "--priority",
            "H100,A100",
            "--sibling-config",
            str(sib1),
            "--sibling-config",
            str(sib2),
            "--sibling-config-dir",
            str(sib_dir),
            "--sibling-recheck",
            "5s",
            "--account-lock",
            str(lock_path),
            "--json",
        ],
    )
    assert result.exit_code == ExitCode.OK
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["ok"] is True
    assert captured["sibling_configs"] == [sib1, sib2]
    assert captured["sibling_config_dir"] == sib_dir
    assert captured["sibling_recheck_s"] == 5.0
    assert captured["account_lock"] == lock_path


def test_static_no_reverse_dependency_on_colab_ml_runner() -> None:
    """colab-operator Python source must have ZERO reverse imports/dependencies on colab_ml_runner."""
    src_dir = Path(__file__).parent.parent / "src" / "colab_operator"
    for py_file in src_dir.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert "colab_ml_runner" not in content, f"Forbidden reverse reference in {py_file}"
        tree = ast.parse(content, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("colab_ml_runner"), f"Forbidden import in {py_file}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("colab_ml_runner"), f"Forbidden import-from in {py_file}"
