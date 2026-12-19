"""Tests for proxy env isolation, binary discovery, sessions parser, exec RC, and stop/orphans (O4, O5, S1, O-1, O-2)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from colab_operator.colab import (
    ColabResult,
    build_subprocess_env,
    exec_code_checked,
    parse_sessions_output,
    run_colab,
    stop_orphans,
    stop_session,
)
from colab_operator.config import OperatorConfig, load_config, parse_duration, resolve_colab_bin
from colab_operator.errors import ErrorClass, ExitCode, OperatorError

FIXTURES = Path(__file__).parent / "fixtures"


def test_proxy_env_isolated_and_no_proxy_has_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.setenv("VIRTUAL_ENV", r"D:\Projects\tools\skills\colab-operator\.venv")
    monkeypatch.setenv("NO_PROXY", "corp.internal")

    cfg = OperatorConfig(proxy="http://127.0.0.1:7897", colab_bin="colab")
    sub_env = build_subprocess_env(cfg)

    assert "HTTP_PROXY" not in os.environ
    assert "HTTPS_PROXY" not in os.environ

    assert sub_env["HTTP_PROXY"] == "http://127.0.0.1:7897"
    assert sub_env["HTTPS_PROXY"] == "http://127.0.0.1:7897"
    assert sub_env["PYTHONIOENCODING"] == "utf-8"
    assert sub_env["NO_COLOR"] == "1"
    assert "VIRTUAL_ENV" not in sub_env

    no_proxy_items = [x.strip().lower() for x in sub_env["NO_PROXY"].split(",")]
    assert "localhost" in no_proxy_items
    assert "127.0.0.1" in no_proxy_items
    assert "::1" in no_proxy_items
    assert "corp.internal" in no_proxy_items


def test_resolve_colab_bin_independent_of_venv_path(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    expected_bin = local_bin / "colab.exe"
    expected_bin.write_text("stub", encoding="utf-8")

    fake_venv = tmp_path / "project_venv"
    venv_scripts = fake_venv / "Scripts"
    venv_scripts.mkdir(parents=True)
    (venv_scripts / "colab.exe").write_text("decoy", encoding="utf-8")

    env = {"VIRTUAL_ENV": str(fake_venv), "PATH": str(venv_scripts)}
    resolved = resolve_colab_bin(None, env=env, home=fake_home)
    assert Path(resolved) == expected_bin

    env["COLAB_BIN"] = r"C:\custom\colab.exe"
    assert resolve_colab_bin(None, env=env, home=fake_home) == r"C:\custom\colab.exe"


def test_load_config_precedence(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        'proxy = "http://from-file:8080"\nauth = "adc"\ncolab_config = "C:/file/sessions.json"\n',
        encoding="utf-8",
    )

    c1 = load_config(config_path=cfg_file, env={}, home=tmp_path)
    assert c1.proxy == "http://from-file:8080"
    assert c1.auth == "adc"
    assert c1.colab_config == "C:/file/sessions.json"

    c2 = load_config(
        config_path=cfg_file,
        env={"COLAB_OP_PROXY": "http://from-env:7897", "COLAB_OP_AUTH": "oauth2"},
        home=tmp_path,
    )
    assert c2.proxy == "http://from-env:7897"
    assert c2.auth == "oauth2"

    c3 = load_config(
        proxy="http://from-cli:9000",
        auth="adc",
        config_path=cfg_file,
        env={"COLAB_OP_PROXY": "http://from-env:7897", "COLAB_OP_AUTH": "oauth2"},
        home=tmp_path,
    )
    assert c3.proxy == "http://from-cli:9000"
    assert c3.auth == "adc"


def test_run_colab_retries_transient_but_never_retries_auth() -> None:
    cfg = OperatorConfig(colab_bin="colab", proxy="http://127.0.0.1:7897")

    transient_calls = 0

    def fake_transient_runner(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal transient_calls
        transient_calls += 1
        assert kwargs["env"]["HTTPS_PROXY"] == "http://127.0.0.1:7897"
        assert "localhost" in kwargs["env"]["NO_PROXY"]
        if transient_calls < 3:
            return subprocess.CompletedProcess(args[0], 1, stdout="", stderr="HTTP 503 Service Unavailable")
        return subprocess.CompletedProcess(args[0], 0, stdout="OK\n", stderr="")

    res = run_colab(["sessions"], config=cfg, retries=2, sleep_fn=lambda _: None, runner=fake_transient_runner)
    assert res.returncode == 0
    assert res.attempts == 3
    assert transient_calls == 3

    auth_calls = 0

    def fake_auth_runner(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal auth_calls
        auth_calls += 1
        return subprocess.CompletedProcess(args[0], 1, stdout="", stderr="invalid_grant: expired")

    with pytest.raises(OperatorError) as exc_info:
        run_colab(["sessions"], config=cfg, retries=2, sleep_fn=lambda _: None, runner=fake_auth_runner)
    assert exc_info.value.error_class == ErrorClass.AUTH
    assert exc_info.value.exit_code == ExitCode.AUTH
    assert auth_calls == 1


def test_parse_sessions_real_colab_format() -> None:
    """Audit O-1: Parse real `[name] <endpoint> | Hardware: ... | Shape: ... | Variant: ...` lines."""
    table = (FIXTURES / "sessions_table.txt").read_text(encoding="utf-8")
    sessions = parse_sessions_output(table)
    names = [s["name"] for s in sessions]
    assert names == ["mlr-bench-a1", "mlr-stale-a0", "prep-bench", "?"]
    by_name = {s["name"]: s for s in sessions}
    assert by_name["mlr-bench-a1"]["gpu"] == "H100"
    assert by_name["mlr-bench-a1"]["endpoint"] == "m-s-abc123def"
    assert by_name["mlr-bench-a1"]["managed_prefix"] == "mlr-"
    assert by_name["mlr-bench-a1"]["orphan"] is False
    assert by_name["prep-bench"]["managed_prefix"] == "prep-"
    assert by_name["?"]["orphan"] is True
    assert by_name["?"]["managed_prefix"] is None


def test_stop_verify_idempotent() -> None:
    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "stop":
            raise OperatorError(ErrorClass.NOT_FOUND, "Session not found", exit_code=ExitCode.NOT_FOUND)
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(
                args,
                0,
                (FIXTURES / "usage_zero_rate.txt").read_text(encoding="utf-8"),
                "",
                0.1,
                1,
            )
        raise AssertionError(f"Unexpected call: {args}")

    res = stop_session("mlr-gone", verify=True, run_fn=fake_run, sleep_fn=lambda _: None)
    assert res["stopped"] is True
    assert res["already_gone"] is True
    assert res["verified"] is True
    assert res["active_assignments"] == 0


def test_stop_verify_fails_nonzero_when_session_persists() -> None:
    """Audit O-2: `stop --verify` must raise non-zero when session remains in `colab sessions`."""
    table = (FIXTURES / "sessions_table.txt").read_text(encoding="utf-8")

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "stop":
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        if args[0] == "sessions":
            return ColabResult(args, 0, table, "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, (FIXTURES / "usage_normal.txt").read_text(encoding="utf-8"), "", 0.1, 1)
        raise AssertionError(f"Unexpected call: {args}")

    with pytest.raises(OperatorError) as exc_info:
        stop_session("mlr-bench-a1", verify=True, retries=2, run_fn=fake_run, sleep_fn=lambda _: None)
    assert exc_info.value.exit_code != ExitCode.OK
    assert exc_info.value.details["verified"] is False


def test_stop_verify_fails_when_local_name_deleted_but_same_endpoint_survives_as_orphan() -> None:
    """Round-2 #4: `stop --verify` records endpoint pre-stop and fails if that endpoint survives as `[?]`."""
    stopped = False

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal stopped
        if args[0] == "stop":
            stopped = True
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        if args[0] == "sessions":
            if not stopped:
                return ColabResult(
                    args,
                    0,
                    "[mlr-local] m-s-ep-alive | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                    "",
                    0.1,
                    1,
                )
            return ColabResult(
                args,
                0,
                "[?] m-s-ep-alive | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, (FIXTURES / "usage_normal.txt").read_text(encoding="utf-8"), "", 0.1, 1)
        raise AssertionError(f"Unexpected call: {args}")

    with pytest.raises(OperatorError) as exc_info:
        stop_session("mlr-local", verify=True, retries=2, run_fn=fake_run, sleep_fn=lambda _: None)
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.details["verified"] is False
    assert exc_info.value.details["endpoint"] == "m-s-ep-alive"
    assert exc_info.value.details["surviving_endpoints"] == ["m-s-ep-alive"]


def test_stop_orphans_prefix_exclude_and_unstoppable_orphans() -> None:
    """Audit O-1 & O-2: Match prefix, respect --exclude, and report `[?]` in unstoppable_orphans."""
    table = (FIXTURES / "sessions_table.txt").read_text(encoding="utf-8")
    stopped_names: list[str] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            lines = [ln for ln in table.splitlines() if not any(f"[{n}]" in ln for n in stopped_names)]
            return ColabResult(args, 0, "\n".join(lines), "", 0.1, 1)
        if args[0] == "stop":
            stopped_names.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(
                args,
                0,
                (FIXTURES / "usage_zero_rate.txt").read_text(encoding="utf-8"),
                "",
                0.1,
                1,
            )
        raise AssertionError(f"Unexpected call: {args}")

    res = stop_orphans(
        prefix="mlr-",
        exclude=["mlr-bench-a1"],
        verify=True,
        run_fn=fake_run,
        sleep_fn=lambda _: None,
    )
    assert res["matched"] == ["mlr-stale-a0"]
    assert stopped_names == ["mlr-stale-a0"]
    assert res["failed"] == []
    assert len(res["unstoppable_orphans"]) == 1
    assert res["unstoppable_orphans"][0]["name"] == "?"


def test_stop_orphans_raises_nonzero_when_any_stop_fails() -> None:
    """Audit O-2: `--orphans` must exit non-zero when `failed` is non-empty."""
    table = (FIXTURES / "sessions_table.txt").read_text(encoding="utf-8")

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, table, "", 0.1, 1)
        if args[0] == "stop":
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, (FIXTURES / "usage_normal.txt").read_text(encoding="utf-8"), "", 0.1, 1)
        raise AssertionError(f"Unexpected call: {args}")

    with pytest.raises(OperatorError) as exc_info:
        stop_orphans(
            prefix="mlr-",
            exclude=["mlr-bench-a1"],
            verify=True,
            retries=1,
            run_fn=fake_run,
            sleep_fn=lambda _: None,
        )
    assert exc_info.value.exit_code != ExitCode.OK
    assert len(exc_info.value.details["failed"]) == 1


def test_stop_orphans_rejects_empty_prefix() -> None:
    with pytest.raises(OperatorError) as exc_info:
        stop_orphans(prefix="")
    assert exc_info.value.error_class == ErrorClass.GUARDRAIL
    assert exc_info.value.exit_code == ExitCode.GUARDRAIL


def test_exec_code_checked_propagates_remote_error_and_missing_marker() -> None:
    """Audit S1: `exec` detects remote non-zero RC or missing RC marker even when colab exits 0."""

    def fake_ok(args: list[str], **kwargs: Any) -> ColabResult:
        return ColabResult(args, 0, "hello\n__COLAB_OP_RC__=0\n", "", 0.1, 1)

    ok_res = exec_code_checked("s1", "print('hello')", run_fn=fake_ok)
    assert ok_res.stdout == "hello\n"

    def fake_remote_fail(args: list[str], **kwargs: Any) -> ColabResult:
        return ColabResult(args, 0, "Traceback...\nValueError: boom\n__COLAB_OP_RC__=1\n", "", 0.1, 1)

    with pytest.raises(OperatorError) as exc_fail:
        exec_code_checked("s1", "raise ValueError('boom')", run_fn=fake_remote_fail)
    assert exc_fail.value.exit_code != ExitCode.OK
    assert exc_fail.value.details["remote_returncode"] == 1

    def fake_no_marker(args: list[str], **kwargs: Any) -> ColabResult:
        return ColabResult(args, 0, "partial output without marker\n", "", 0.1, 1)

    with pytest.raises(OperatorError) as exc_missing:
        exec_code_checked("s1", "print(1)", run_fn=fake_no_marker)
    assert exc_missing.value.exit_code != ExitCode.OK


def test_parse_duration() -> None:
    assert parse_duration("4h") == 14400.0
    assert parse_duration("120s") == 120.0
    assert parse_duration("10m") == 600.0
    assert parse_duration("1h30m") == 5400.0
    assert parse_duration("90") == 90.0
