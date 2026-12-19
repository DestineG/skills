"""Tests for proxy env isolation, binary discovery, sessions parser, exec RC, and stop/orphans (O4, O5, S1, O-1, O-2)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from colab_operator.colab import (
    POST_STOP_USAGE_RETRIES,
    POST_STOP_USAGE_TIMEOUT_S,
    PRE_STOP_LIST_RETRIES,
    PRE_STOP_LIST_TIMEOUT_S,
    STOP_COMMAND_RETRIES,
    STOP_COMMAND_TIMEOUT_S,
    VERIFY_STOP_LIST_RETRIES,
    VERIFY_STOP_LIST_TIMEOUT_S,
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


@pytest.fixture(autouse=True)
def _isolate_colab_cli_home(tmp_path: Path) -> Any:
    """Prevent host ~/.config/colab-cli/sessions.json from leaking into stop_session tests."""
    isolated_home = tmp_path / "_isolated_home"
    isolated_home.mkdir(exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(isolated_home))
        mp.setenv("USERPROFILE", str(isolated_home))
        yield


def test_proxy_env_isolated_and_no_proxy_has_localhost(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / ".venv"))
    monkeypatch.setenv("NO_PROXY", "corp.internal")

    cfg = OperatorConfig(proxy="http://127.0.0.1:8123", colab_bin="colab")
    sub_env = build_subprocess_env(cfg)

    assert "HTTP_PROXY" not in os.environ
    assert "HTTPS_PROXY" not in os.environ

    assert sub_env["HTTP_PROXY"] == "http://127.0.0.1:8123"
    assert sub_env["HTTPS_PROXY"] == "http://127.0.0.1:8123"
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
        env={"COLAB_OP_PROXY": "http://from-env:8123", "COLAB_OP_AUTH": "oauth2"},
        home=tmp_path,
    )
    assert c2.proxy == "http://from-env:8123"
    assert c2.auth == "oauth2"

    c3 = load_config(
        proxy="http://from-cli:9000",
        auth="adc",
        config_path=cfg_file,
        env={"COLAB_OP_PROXY": "http://from-env:8123", "COLAB_OP_AUTH": "oauth2"},
        home=tmp_path,
    )
    assert c3.proxy == "http://from-cli:9000"
    assert c3.auth == "adc"


def test_run_colab_retries_transient_but_never_retries_auth() -> None:
    cfg = OperatorConfig(colab_bin="colab", proxy="http://127.0.0.1:8123")

    transient_calls = 0

    def fake_transient_runner(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal transient_calls
        transient_calls += 1
        assert kwargs["env"]["HTTPS_PROXY"] == "http://127.0.0.1:8123"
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


def test_parse_sessions_reordered_omitted_extra_columns_and_colon_header() -> None:
    """High #3: Parser handles reordered/omitted/extra pipe columns and `name: endpoint` lines."""
    output = "\n".join(
        [
            "[colab] Checking active sessions...",
            "Active sessions (4):",
            "Warning: experimental output column enabled",
            "[mlr-reordered] m-s-r1 | Variant: GPU | Region: us-central1 | Shape: High-RAM | Hardware: H100 | Status: Running",
            "[mlr-minimal] m-s-m2 | GPU: L4",
            "[prep-bare] m-s-b3",
            "mlr-colon: m-s-c4 | Runtime: GPU | Accelerator: A100 | Extra: foo:bar",
            "?: m-s-q5 | Variant: GPU | Hardware: T4",
            "mlr-colon-bare: m-s-c6",
        ]
    )
    sessions = parse_sessions_output(output)
    assert [s["name"] for s in sessions] == [
        "mlr-reordered",
        "mlr-minimal",
        "prep-bare",
        "mlr-colon",
        "?",
        "mlr-colon-bare",
    ]
    by_name = {s["name"]: s for s in sessions}
    assert by_name["mlr-reordered"]["endpoint"] == "m-s-r1"
    assert by_name["mlr-reordered"]["gpu"] == "H100"
    assert by_name["mlr-reordered"]["shape"] == "High-RAM"
    assert by_name["mlr-reordered"]["variant"] == "GPU"
    assert by_name["mlr-reordered"]["status"] == "Running"
    assert by_name["mlr-reordered"]["extra"] == {"region": "us-central1", "status": "Running"}

    assert by_name["mlr-minimal"]["gpu"] == "L4"
    assert by_name["mlr-minimal"]["shape"] == ""
    assert by_name["mlr-minimal"]["variant"] == ""

    assert by_name["prep-bare"]["managed_prefix"] == "prep-"
    assert by_name["prep-bare"]["gpu"] == ""

    assert by_name["mlr-colon"]["endpoint"] == "m-s-c4"
    assert by_name["mlr-colon"]["gpu"] == "A100"
    assert by_name["mlr-colon"]["variant"] == "GPU"
    assert by_name["mlr-colon"]["extra"] == {"extra": "foo:bar"}

    assert by_name["?"]["orphan"] is True
    assert by_name["?"]["gpu"] == "T4"
    assert by_name["mlr-colon-bare"]["endpoint"] == "m-s-c6"

    # Empty notice paired with banner lines still returns [].
    assert parse_sessions_output("[colab] Checking active sessions...\nNo active sessions found.\n") == []
    assert parse_sessions_output("[colab] No active sessions.\n") == []
    assert parse_sessions_output("   \n") == []


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "NAME          ENDPOINT      GPU   SHAPE\nmlr-a1        m-s-123       H100  Standard\n",
        "<html>502 Bad Gateway</html>\n",
        "[colab] Warning: failed to fetch active sessions: HTTP 503\n",
        "Active sessions:\n",
        "[mlr-ok] m-s-ok1 | Hardware: H100\nmlr-broken m-s-bad2 H100 Standard GPU\n",
        "[mlr-bad-meta] m-s-bad3 | column-without-colon\n",
        "Error: unexpected upstream payload\n",
        "No session data available: HTTP 503\n",
        "[colab] No session data available: HTTP 503\n",
        "No sessions: HTTP 503 Service Unavailable\n",
        "No active sessions (error: gateway timeout)\n",
        "Session: mlr-live | Hardware: H100\n",
        "Endpoint: m-s-billing | Hardware: H100\n",
        "Instance: mlr-live | Hardware: H100\n",
        "[colab] [mlr-live] m-s-billing | broken-no-colon\n",
        "[mlr-other] m-s-other | Hardware: T4\n[colab] No session data available: HTTP 503\n",
        "[mlr-other] m-s-other | Hardware: T4\n[colab] Warning: failed to fetch active sessions: HTTP 503\n",
    ],
)
def test_parse_sessions_fails_closed_on_unparseable_output(bad_stdout: str) -> None:
    """High #3: Non-empty unparseable `colab sessions` output MUST raise non-retryable UNKNOWN."""
    with pytest.raises(OperatorError) as exc_info:
        parse_sessions_output(bad_stdout)
    assert exc_info.value.error_class == ErrorClass.UNKNOWN
    assert exc_info.value.exit_code == ExitCode.UNKNOWN
    assert exc_info.value.retryable is False


def test_stop_session_verify_fails_closed_on_unparseable_sessions_output() -> None:
    """High #3: `stop --verify` must NEVER report stopped when `colab sessions` format drifts."""
    stop_called = False

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal stop_called
        if args[0] == "stop":
            stop_called = True
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        if args[0] == "sessions":
            return ColabResult(
                args,
                0,
                "NEW_FORMAT_V2 mlr-live m-s-billing H100 ACTIVE\n",
                "",
                0.1,
                1,
            )
        raise AssertionError(f"Unexpected call: {args}")

    with pytest.raises(OperatorError) as exc_info:
        stop_session("mlr-live", verify=True, retries=3, run_fn=fake_run, sleep_fn=lambda _: None)
    assert stop_called is True  # Pre-stop parse failure must NOT block `colab stop`!
    assert exc_info.value.error_class == ErrorClass.UNKNOWN
    assert exc_info.value.exit_code == ExitCode.UNKNOWN
    assert exc_info.value.retryable is False


def test_stop_session_uses_local_config_first_and_bounds_timeouts(tmp_path: Path) -> None:
    """High #1: Pre-stop lookup reads local `--colab-config` first (0 RPC); fallback and verify are tightly bounded."""
    cfg_path = tmp_path / "sessions.json"
    cfg_path.write_text(
        json.dumps({"mlr-cfg": {"name": "mlr-cfg", "endpoint": "m-s-from-cfg"}}),
        encoding="utf-8",
    )
    cfg = OperatorConfig(colab_config=str(cfg_path))
    calls_with_kw: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run_cfg_hit(args: list[str], **kwargs: Any) -> ColabResult:
        calls_with_kw.append((list(args), dict(kwargs)))
        if args[0] == "stop":
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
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

    res = stop_session("mlr-cfg", config=cfg, verify=True, run_fn=fake_run_cfg_hit, sleep_fn=lambda _: None)
    assert res["verified"] is True
    # First RPC MUST be `stop` (local config satisfied pre-stop endpoint lookup without calling `sessions`!).
    assert [c[0][0] for c in calls_with_kw] == ["stop", "sessions", "usage"]
    stop_kw = calls_with_kw[0][1]
    verify_kw = calls_with_kw[1][1]
    usage_kw = calls_with_kw[2][1]
    assert stop_kw["timeout_s"] == STOP_COMMAND_TIMEOUT_S
    assert stop_kw["retries"] == STOP_COMMAND_RETRIES
    assert verify_kw["timeout_s"] == VERIFY_STOP_LIST_TIMEOUT_S
    assert verify_kw["retries"] == VERIFY_STOP_LIST_RETRIES
    assert usage_kw["timeout_s"] == POST_STOP_USAGE_TIMEOUT_S
    assert usage_kw["retries"] == POST_STOP_USAGE_RETRIES

    # Local config endpoint is still enforced during verify even with 0 pre-stop `sessions` RPCs!
    def fake_run_cfg_surviving_orphan(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "stop":
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        if args[0] == "sessions":
            return ColabResult(
                args,
                0,
                "[?] m-s-from-cfg | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, (FIXTURES / "usage_normal.txt").read_text(encoding="utf-8"), "", 0.1, 1)
        raise AssertionError(f"Unexpected call: {args}")

    with pytest.raises(OperatorError) as surv_exc:
        stop_session(
            "mlr-cfg",
            config=cfg,
            verify=True,
            retries=1,
            run_fn=fake_run_cfg_surviving_orphan,
            sleep_fn=lambda _: None,
        )
    assert surv_exc.value.details["surviving_endpoints"] == ["m-s-from-cfg"]

    # Fallback case: session not in local config -> single short pre-stop `sessions` (15s, retries=0);
    # even if pre-stop times out, `stop` STILL executes and verify recovers across transient blip.
    fallback_calls: list[tuple[list[str], dict[str, Any]]] = []
    sessions_attempt = 0

    def fake_run_fallback(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal sessions_attempt
        fallback_calls.append((list(args), dict(kwargs)))
        if args[0] == "sessions":
            sessions_attempt += 1
            if sessions_attempt <= 2:
                raise OperatorError(
                    ErrorClass.TRANSIENT,
                    "timed out",
                    retryable=True,
                    exit_code=ExitCode.TRANSIENT,
                )
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "stop":
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, (FIXTURES / "usage_zero_rate.txt").read_text(encoding="utf-8"), "", 0.1, 1)
        raise AssertionError(f"Unexpected call: {args}")

    res_fb = stop_session(
        "mlr-missing-in-cfg",
        config=cfg,
        verify=True,
        retries=2,
        run_fn=fake_run_fallback,
        sleep_fn=lambda _: None,
    )
    assert res_fb["verified"] is True
    assert [c[0][0] for c in fallback_calls] == ["sessions", "stop", "sessions", "sessions", "usage"]
    assert fallback_calls[0][1]["timeout_s"] == PRE_STOP_LIST_TIMEOUT_S
    assert fallback_calls[0][1]["retries"] == PRE_STOP_LIST_RETRIES
    assert fallback_calls[2][1]["timeout_s"] == VERIFY_STOP_LIST_TIMEOUT_S
    assert fallback_calls[2][1]["retries"] == VERIFY_STOP_LIST_RETRIES

    # Nit #4: Default worst-case stop_session budget (pre + stop(1 retry) + verify(5x) + usage) stays well below 240s.
    worst_case_default_s = (
        PRE_STOP_LIST_TIMEOUT_S * (PRE_STOP_LIST_RETRIES + 1)
        + STOP_COMMAND_TIMEOUT_S * (STOP_COMMAND_RETRIES + 1)
        + 1.0 * STOP_COMMAND_RETRIES
        + VERIFY_STOP_LIST_TIMEOUT_S * 5
        + 2.0 * 4
        + POST_STOP_USAGE_TIMEOUT_S * (POST_STOP_USAGE_RETRIES + 1)
    )
    assert worst_case_default_s <= 200.0


def test_parse_sessions_kv_pipe_format_and_colab_prefixed_session_lines() -> None:
    """Round-1 Blocking #1: Parse `Session: ... | Endpoint: ...` and `[colab] [name] <ep>` accurately."""
    output = "\n".join(
        [
            "[colab] Checking active sessions...",
            "Session: mlr-live | Endpoint: m-s-billing | Hardware: H100",
            "Endpoint: m-s-reord | Variant: GPU | Name: mlr-kv-reord | Shape: High-RAM | Hardware: A100",
            "Session: ? | Endpoint: m-s-kv-orph | Hardware: T4",
            "[colab] [mlr-prefixed] m-s-pref-ep | Hardware: H100 | Shape: Standard | Variant: GPU",
            "[colab] Session: mlr-pref-kv | Endpoint: m-s-pref-kv-ep | Hardware: L4",
        ]
    )
    sessions = parse_sessions_output(output)
    assert [s["name"] for s in sessions] == [
        "mlr-live",
        "mlr-kv-reord",
        "?",
        "mlr-prefixed",
        "mlr-pref-kv",
    ]
    by_name = {s["name"]: s for s in sessions}
    assert by_name["mlr-live"]["endpoint"] == "m-s-billing"
    assert by_name["mlr-live"]["gpu"] == "H100"
    assert by_name["mlr-kv-reord"]["endpoint"] == "m-s-reord"
    assert by_name["mlr-kv-reord"]["gpu"] == "A100"
    assert by_name["mlr-kv-reord"]["shape"] == "High-RAM"
    assert by_name["mlr-kv-reord"]["variant"] == "GPU"
    assert by_name["?"]["endpoint"] == "m-s-kv-orph"
    assert by_name["?"]["orphan"] is True
    assert by_name["mlr-prefixed"]["endpoint"] == "m-s-pref-ep"
    assert by_name["mlr-prefixed"]["gpu"] == "H100"
    assert by_name["mlr-pref-kv"]["endpoint"] == "m-s-pref-kv-ep"
    assert by_name["mlr-pref-kv"]["gpu"] == "L4"

    # End-to-end `stop_session(..., verify=True)` MUST detect surviving VMs in all 3 formats
    # and MUST fail-closed on `No session data available: HTTP 503`!
    for surviving_line, target_name, target_ep in (
        ("Session: mlr-live | Endpoint: m-s-billing | Hardware: H100\n", "mlr-live", "m-s-billing"),
        ("[colab] [mlr-live] m-s-billing | Hardware: H100\n", "mlr-live", "m-s-billing"),
    ):

        def fake_surviving(args: list[str], _line: str = surviving_line, **kwargs: Any) -> ColabResult:
            if args[0] == "stop":
                return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
            if args[0] == "sessions":
                return ColabResult(args, 0, _line, "", 0.1, 1)
            if args[0] == "usage":
                return ColabResult(args, 0, (FIXTURES / "usage_normal.txt").read_text(encoding="utf-8"), "", 0.1, 1)
            raise AssertionError(f"Unexpected call: {args}")

        with pytest.raises(OperatorError) as surv_exc:
            stop_session(
                target_name,
                verify=True,
                retries=1,
                run_fn=fake_surviving,
                sleep_fn=lambda _: None,
            )
        assert surv_exc.value.exit_code == ExitCode.TRANSIENT
        assert surv_exc.value.details["surviving_endpoints"] == [target_ep]

    def fake_503_no_session_data(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "stop":
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        if args[0] == "sessions":
            return ColabResult(args, 0, "No session data available: HTTP 503\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected call: {args}")

    with pytest.raises(OperatorError) as bad_empty_exc:
        stop_session("mlr-live", verify=True, retries=1, run_fn=fake_503_no_session_data, sleep_fn=lambda _: None)
    assert bad_empty_exc.value.error_class == ErrorClass.UNKNOWN
    assert bad_empty_exc.value.retryable is False


def test_stop_session_reads_default_local_sessions_json_when_colab_config_unset() -> None:
    """Round-1 Blocking #2: Without `--colab-config`, stop_session reads default `~/.config/colab-cli/sessions.json` first."""
    default_cfg = Path.home() / ".config" / "colab-cli" / "sessions.json"
    default_cfg.parent.mkdir(parents=True, exist_ok=True)
    default_cfg.write_text(
        json.dumps({"mlr-default-cfg": {"name": "mlr-default-cfg", "endpoint": "m-s-default-ep"}}),
        encoding="utf-8",
    )

    calls: list[str] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        calls.append(args[0])
        if args[0] == "stop":
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        if args[0] == "sessions":
            # Local name removed by `stop`, but backend endpoint survives as `[?]`.
            return ColabResult(
                args,
                0,
                "[?] m-s-default-ep | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, (FIXTURES / "usage_normal.txt").read_text(encoding="utf-8"), "", 0.1, 1)
        raise AssertionError(f"Unexpected call: {args}")

    with pytest.raises(OperatorError) as exc_info:
        stop_session(
            "mlr-default-cfg",
            config=None,
            verify=True,
            retries=1,
            run_fn=fake_run,
            sleep_fn=lambda _: None,
        )
    # Zero pre-stop `sessions` RPC: `stop` ran first, and verify caught `[?] m-s-default-ep` via default config!
    assert calls == ["stop", "sessions", "usage"]
    assert exc_info.value.details["surviving_endpoints"] == ["m-s-default-ep"]


def test_stop_session_pre_stop_oserror_does_not_block_stop_while_auth_still_aborts() -> None:
    """Round-1 Blocking #3: Non-AUTH pre-stop exception (e.g. OSError) never blocks `colab stop`; AUTH still aborts."""
    calls_oserr: list[str] = []
    pre_raised = False

    def fake_run_oserror(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal pre_raised
        calls_oserr.append(args[0])
        if args[0] == "sessions" and not pre_raised:
            pre_raised = True
            raise OSError("transient local pipe error")
        if args[0] == "stop":
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, (FIXTURES / "usage_zero_rate.txt").read_text(encoding="utf-8"), "", 0.1, 1)
        raise AssertionError(f"Unexpected call: {args}")

    res = stop_session("mlr-oserr", verify=True, retries=1, run_fn=fake_run_oserror, sleep_fn=lambda _: None)
    assert res["verified"] is True
    assert calls_oserr == ["sessions", "stop", "sessions", "usage"]

    # AUTH error during pre-stop MUST still abort immediately without calling `stop`.
    calls_auth: list[str] = []

    def fake_run_auth(args: list[str], **kwargs: Any) -> ColabResult:
        calls_auth.append(args[0])
        if args[0] == "sessions":
            raise OperatorError(ErrorClass.AUTH, "401 Unauthorized", exit_code=ExitCode.AUTH)
        raise AssertionError(f"Should not call {args} after AUTH error")

    with pytest.raises(OperatorError) as auth_exc:
        stop_session("mlr-auth", verify=True, retries=1, run_fn=fake_run_auth, sleep_fn=lambda _: None)
    assert auth_exc.value.error_class == ErrorClass.AUTH
    assert calls_auth == ["sessions"]
