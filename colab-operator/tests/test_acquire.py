"""Tests for priority GPU/CPU acquisition (Acceptance O3, Decision D1, Audit O-4)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import pytest

import colab_operator.acquire as acquire_mod
import colab_operator.ownership as ownership_mod
from colab_operator.acquire import (
    COLAB_REQUEST_TIMEOUT_ENV,
    NEW_SESSION_TIMEOUT_S,
    acquire_session,
    parse_priority_list,
    parse_unlock_map,
    verify_gpu_name,
)
from colab_operator.colab import ColabResult
from colab_operator.config import OperatorConfig
from colab_operator.errors import ErrorClass, ExitCode, OperatorError
from colab_operator.ownership import (
    ACCOUNT_LOCK_ENV,
    ACCOUNT_LOCK_TIMEOUT_ENV,
    DEFAULT_ACCOUNT_LOCK_TIMEOUT_S,
    SIBLING_CONFIG_DIR_ENV,
    SIBLING_CONFIGS_ENV,
    SiblingEndpoint,
    account_file_lock,
    assess_transient_orphan,
    read_sibling_endpoints,
    resolve_account_lock_timeout_s,
    resolve_sibling_config_paths,
)
from colab_operator.usage import UsageInfo

FIXTURES = Path(__file__).parent / "fixtures"
USAGE_ZERO = (FIXTURES / "usage_zero_rate.txt").read_text(encoding="utf-8")
USAGE_ACTIVE = (FIXTURES / "usage_normal.txt").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolate_colab_operator_env() -> Any:
    """Prevent host COLAB_OPERATOR_* env vars from leaking into acquire tests (immune to test monkeypatch.undo)."""
    with pytest.MonkeyPatch.context() as mp:
        for env_key in (
            ACCOUNT_LOCK_ENV,
            ACCOUNT_LOCK_TIMEOUT_ENV,
            SIBLING_CONFIGS_ENV,
            SIBLING_CONFIG_DIR_ENV,
        ):
            mp.delenv(env_key, raising=False)
        for key in list(os.environ):
            if key.startswith("COLAB_OPERATOR_"):
                mp.delenv(key, raising=False)
        yield


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_acquire_priority_fallback_h100_g4_to_a100(tmp_path: Path) -> None:
    """O3 & O-4: H100 returns 400 -> G4 returns 412 -> A100 succeeds; uses >=600s timeout + COLAB_CLI_REQUEST_TIMEOUT."""
    status_file = tmp_path / "status.json"
    clock = FakeClock()
    new_calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, USAGE_ACTIVE if new_calls else USAGE_ZERO, "", 0.1, 1)
        if args[0] == "new":
            assert kwargs["timeout_s"] >= 600.0
            assert kwargs["timeout_s"] == NEW_SESSION_TIMEOUT_S
            assert kwargs["env_extra"]["COLAB_CLI_REQUEST_TIMEOUT"] == COLAB_REQUEST_TIMEOUT_ENV
            new_calls.append(list(args))
            gpu = args[args.index("--gpu") + 1]
            if gpu in ("H100", "G4"):
                raise OperatorError(
                    ErrorClass.UNAVAILABLE,
                    f"Allocation refused for {gpu}",
                    retryable=True,
                    exit_code=ExitCode.UNAVAILABLE,
                )
            return ColabResult(args, 0, "Created\n", "", 0.5, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA A100-SXM4-40GB\n", "", 0.2, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-test-a1",
        priority="H100,G4,A100",
        max_wait_s=600,
        poll_s=60,
        status_file=status_file,
        run_fn=fake_run,
        sleep_fn=clock.sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert res["gpu"] == "A100"
    assert res["nvidia_smi_name"] == "NVIDIA A100-SXM4-40GB"
    assert [a["gpu"] for a in res["attempts"]] == ["H100", "G4", "A100"]
    assert [a["result"] for a in res["attempts"]] == ["UNAVAILABLE", "UNAVAILABLE", "OK"]

    saved = json.loads(status_file.read_text(encoding="utf-8"))
    assert saved["state"] == "acquired"
    assert saved["last"]["A100"] == "OK"


def test_acquire_transient_new_aborts_on_orphan_suspected(tmp_path: Path) -> None:
    """Audit O-4: TRANSIENT on `colab new` checks sessions+usage and aborts with orphan_suspected=True."""
    status_file = tmp_path / "status.json"
    clock = FakeClock()
    new_called = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_called
        if args[0] == "sessions":
            if new_called == 0:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            # Backend now shows an unnamed [?] orphan after timeout!
            return ColabResult(
                args,
                0,
                "[?] m-s-ghost123 | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, USAGE_ACTIVE if new_called > 0 else USAGE_ZERO, "", 0.1, 1)
        if args[0] == "new":
            new_called += 1
            raise OperatorError(
                ErrorClass.TRANSIENT,
                "colab command timed out after 660.0s",
                retryable=True,
                exit_code=ExitCode.TRANSIENT,
            )
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-ghost",
            priority="H100,A100",
            max_wait_s=600,
            poll_s=60,
            status_file=status_file,
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.details["orphan_suspected"] is True
    assert new_called == 1  # Stopped immediately without trying A100!

    saved = json.loads(status_file.read_text(encoding="utf-8"))
    assert saved["state"] == "orphan_suspected"
    assert saved["orphan_suspected"] is True


def test_acquire_duplicate_session_detected_with_real_sessions_format() -> None:
    """Audit O-1: Duplicate session name is properly caught with real `colab sessions` output."""
    table = (FIXTURES / "sessions_table.txt").read_text(encoding="utf-8")

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, table, "", 0.1, 1)
        raise AssertionError(f"Should not call {args} when session already exists")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(session="mlr-bench-a1", priority="H100", run_fn=fake_run)
    assert exc_info.value.error_class == ErrorClass.GUARDRAIL
    assert exc_info.value.exit_code == ExitCode.GUARDRAIL


def test_acquire_nvidia_smi_mismatch_stops_and_continues() -> None:
    clock = FakeClock()
    stopped: list[str] = []
    current_gpu = ""

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal current_gpu
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, USAGE_ZERO, "", 0.1, 1)
        if args[0] == "new":
            current_gpu = args[args.index("--gpu") + 1]
            return ColabResult(args, 0, "Created\n", "", 0.2, 1)
        if args[0] == "exec":
            if current_gpu == "H100":
                return ColabResult(args, 0, "COLAB_OP_GPU_NAME::Tesla T4\n", "", 0.2, 1)
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA A100-SXM4-40GB\n", "", 0.2, 1)
        if args[0] == "stop":
            stopped.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-mismatch",
        priority="H100,A100",
        max_wait_s=600,
        poll_s=60,
        run_fn=fake_run,
        sleep_fn=clock.sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert stopped == ["mlr-mismatch"]
    assert res["gpu"] == "A100"
    assert res["attempts"][0]["result"] == "MISMATCH"
    assert res["attempts"][1]["result"] == "OK"


def test_acquire_invalid_gpu_exits_guardrail() -> None:
    with pytest.raises(OperatorError) as exc_info:
        parse_priority_list("H100,RTX4090")
    assert exc_info.value.error_class == ErrorClass.GUARDRAIL
    assert exc_info.value.exit_code == ExitCode.GUARDRAIL


def test_acquire_auth_aborts_immediately_after_single_new_call() -> None:
    clock = FakeClock()
    new_count = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_count
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, USAGE_ZERO, "", 0.1, 1)
        if args[0] == "new":
            new_count += 1
            raise OperatorError(ErrorClass.AUTH, "401 Unauthorized", exit_code=ExitCode.AUTH)
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-auth-fail",
            priority="H100,G4,A100",
            max_wait_s=600,
            poll_s=60,
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.error_class == ErrorClass.AUTH
    assert exc_info.value.exit_code == ExitCode.AUTH
    assert new_count == 1


def test_acquire_max_wait_timeout_cleans_up_created_session_and_updates_status_file(
    tmp_path: Path,
) -> None:
    status_file = tmp_path / "acquire_status.json"
    stderr_buf = io.StringIO()
    clock = FakeClock()
    stopped: list[str] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, USAGE_ACTIVE, "", 0.1, 1)
        if args[0] == "new":
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA H100 80GB HBM3\n", "", 0.1, 1)
        if args[0] == "stop":
            stopped.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-timeout",
            priority="H100",
            max_wait_s=120,
            poll_s=60,
            report_every_s=60,
            max_rate=5.0,
            status_file=status_file,
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=stderr_buf,
        )
    assert exc_info.value.error_class == ErrorClass.WAIT_TIMEOUT
    assert exc_info.value.exit_code == ExitCode.WAIT_TIMEOUT
    assert len(stopped) >= 1
    assert all(s == "mlr-timeout" for s in stopped)

    saved = json.loads(status_file.read_text(encoding="utf-8"))
    assert saved["state"] == "timeout"
    assert saved["round"] >= 2
    assert "[acquire]" in stderr_buf.getvalue()


def test_acquire_cpu_priority_for_stage0() -> None:
    captured_new_args: list[str] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, USAGE_ZERO, "", 0.1, 1)
        if args[0] == "new":
            captured_new_args.extend(args)
            return ColabResult(args, 0, "Created CPU session\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args (should not call exec/nvidia-smi): {args}")

    res = acquire_session(
        session="prep-bench",
        priority="CPU",
        run_fn=fake_run,
        stderr_stream=io.StringIO(),
    )
    assert captured_new_args == ["new", "-s", "prep-bench"]
    assert res["gpu"] == "CPU"
    assert res["nvidia_smi_name"] == ""


def test_verify_gpu_name_patterns() -> None:
    assert verify_gpu_name("H100", "NVIDIA H100 80GB HBM3")
    assert not verify_gpu_name("H100", "NVIDIA A100-SXM4-40GB")
    assert verify_gpu_name("A100", "NVIDIA A100-SXM4-40GB")
    assert verify_gpu_name("L4", "NVIDIA L4")
    assert not verify_gpu_name("L4", "NVIDIA L40S")
    assert verify_gpu_name("G4", "NVIDIA RTX PRO 6000 Blackwell")
    assert verify_gpu_name("T4", "Tesla T4")
    assert verify_gpu_name("CPU", "")


def test_parse_unlock_map_units_and_validation() -> None:
    """Stage 1: parse_unlock_map supports s/m/h units, case-insensitivity, and rejects invalid input."""
    assert parse_unlock_map(None) == {}
    assert parse_unlock_map("") == {}
    assert parse_unlock_map("a100=45m,L4=90m,T4=2h,G4=30s") == {
        "A100": 2700.0,
        "L4": 5400.0,
        "T4": 7200.0,
        "G4": 30.0,
    }
    assert parse_unlock_map({"A100": "15m", "L4": 600}) == {"A100": 900.0, "L4": 600.0}

    with pytest.raises(OperatorError) as bad_fmt:
        parse_unlock_map("A100:45m")
    assert bad_fmt.value.error_class == ErrorClass.USAGE
    assert bad_fmt.value.exit_code == ExitCode.USAGE

    with pytest.raises(OperatorError) as bad_gpu:
        parse_unlock_map("RTX4090=10m")
    assert bad_gpu.value.error_class == ErrorClass.GUARDRAIL
    assert bad_gpu.value.exit_code == ExitCode.GUARDRAIL


def test_acquire_unlock_soft_degrade_waits_for_high_priority_then_unlocks_fallback(
    tmp_path: Path,
) -> None:
    """Stage 1: G4 tried first; A100 stays LOCKED until 45m (2700s) elapse, then A100 unlocks and succeeds."""
    status_file = tmp_path / "status.json"
    clock = FakeClock()
    tried_with_ts: list[tuple[float, str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, USAGE_ZERO, "", 0.1, 1)
        if args[0] == "new":
            gpu = args[args.index("--gpu") + 1]
            tried_with_ts.append((clock(), gpu))
            if gpu == "G4":
                raise OperatorError(
                    ErrorClass.UNAVAILABLE,
                    "G4 unavailable",
                    retryable=True,
                    exit_code=ExitCode.UNAVAILABLE,
                )
            return ColabResult(args, 0, "Created\n", "", 0.2, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA A100-SXM4-40GB\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-unlock",
        priority="G4,A100",
        unlock="A100=45m",
        max_wait_s=3600,
        poll_s=900,
        status_file=status_file,
        run_fn=fake_run,
        sleep_fn=clock.sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert res["gpu"] == "A100"
    # At t=0, 900, 1800 only G4 is tried; at t=2700 G4 fails and A100 is unlocked & succeeds.
    assert tried_with_ts == [
        (0.0, "G4"),
        (900.0, "G4"),
        (1800.0, "G4"),
        (2700.0, "G4"),
        (2700.0, "A100"),
    ]
    saved = json.loads(status_file.read_text(encoding="utf-8"))
    assert saved["state"] == "acquired"
    assert saved["unlock_s"] == {"A100": 2700.0}


def test_acquire_all_candidates_initially_locked_sleeps_until_unlock() -> None:
    """Stage 1: When all candidates are initially locked, loop sleeps cleanly and acquires once unlocked."""
    clock = FakeClock()
    tried_with_ts: list[tuple[float, str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, USAGE_ZERO, "", 0.1, 1)
        if args[0] == "new":
            gpu = args[args.index("--gpu") + 1]
            tried_with_ts.append((clock(), gpu))
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA L4\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-all-locked",
        priority="L4",
        unlock="L4=2m",
        max_wait_s=300,
        poll_s=60,
        run_fn=fake_run,
        sleep_fn=clock.sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert res["gpu"] == "L4"
    assert tried_with_ts == [(120.0, "L4")]


def test_acquire_fast_fails_on_2x_consecutive_404_401_verify_disconnect(tmp_path: Path) -> None:
    """When Colab drops newly-created sessions with 404/401 twice in a row during verify, fast-fail immediately."""
    status_file = tmp_path / "status.json"
    stderr_buf = io.StringIO()
    clock = FakeClock()
    new_calls = 0
    stop_calls = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_calls, stop_calls
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, USAGE_ZERO, "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            raise OperatorError(
                ErrorClass.NOT_FOUND,
                "[colab] Session 'mlr-risk-a1' appears to be lost (404/401). Cleaning up.",
                exit_code=ExitCode.NOT_FOUND,
            )
        if args[0] == "stop":
            stop_calls += 1
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-risk-a1",
            priority="L4,T4",
            max_wait_s=3600,
            poll_s=60,
            disconnect_threshold=2,
            status_file=status_file,
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=stderr_buf,
        )

    assert exc_info.value.error_class == ErrorClass.NOT_FOUND
    assert exc_info.value.exit_code == ExitCode.NOT_FOUND
    assert exc_info.value.details["disconnect_fast_fail"] is True
    assert exc_info.value.details["consecutive_disconnects"] == 2
    # Aborted right after 2nd 404/401 without sleeping/spinning for 3600s!
    assert new_calls == 2
    assert stop_calls == 2
    assert clock() == 0.0
    saved = json.loads(status_file.read_text(encoding="utf-8"))
    assert saved["state"] == "disconnect_fast_fail"
    assert "FAST-FAIL" in stderr_buf.getvalue()


def test_acquire_max_rate_uses_delta_rate_when_sibling_vm_active() -> None:
    """When an existing sibling VM is already running (L4=2.73), acquiring T4 (+1.32 -> total 4.05) passes max_rate=3.0."""
    usage_before_txt = (
        "Current balance: 2000.00 compute units\n"
        "Usage rate: 2.73/hr\n"
        "Active assignments: 1\n"
    )
    usage_after_t4_txt = (
        "Current balance: 2000.00 compute units\n"
        "Usage rate: 4.05/hr\n"
        "Active assignments: 2\n"
    )
    usage_calls = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal usage_calls
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            usage_calls += 1
            return ColabResult(args, 0, usage_before_txt if usage_calls == 1 else usage_after_t4_txt, "", 0.1, 1)
        if args[0] == "new":
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::Tesla T4\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    clock = FakeClock()
    res = acquire_session(
        session="mlr-t4-conc",
        priority="T4",
        max_rate=3.0,
        run_fn=fake_run,
        sleep_fn=clock.sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert res["gpu"] == "T4"
    assert res["session"] == "mlr-t4-conc"
    assert res["usage_before"] is not None and res["usage_before"]["rate_per_hr"] == pytest.approx(2.73)
    assert res["usage_after"] is not None and res["usage_after"]["rate_per_hr"] == pytest.approx(4.05)


def test_acquire_max_rate_rejects_concurrent_over_cap_and_refreshes_usage_before(tmp_path: Path) -> None:
    """Round 1 rejects concurrent A100 (delta 9.59 > 3.0); Round 2 refreshes usage_before after sibling swaps to H100 and accepts T4 (delta 1.32 <= 3.0)."""
    usage_seq = [
        # Round 1 initial usage_before (L4 active)
        "Current balance: 2000.00 compute units\nUsage rate: 2.73/hr\nActive assignments: 1\n",
        # Round 1 usage_after acquiring A100 (+9.59 -> total 12.32 > max_rate 3.0 -> RATE_EXCEEDED!)
        "Current balance: 2000.00 compute units\nUsage rate: 12.32/hr\nActive assignments: 2\n",
        # stop_session post-stop usage check after rejecting A100
        "Current balance: 2000.00 compute units\nUsage rate: 2.73/hr\nActive assignments: 1\n",
        # Round 2 refreshed usage_before (sibling swapped to H100 = 16.50, active=1)
        "Current balance: 1998.00 compute units\nUsage rate: 16.50/hr\nActive assignments: 1\n",
        # Round 2 usage_after acquiring T4 (+1.32 -> total 17.82 <= max_rate 3.0 delta -> OK!)
        "Current balance: 1998.00 compute units\nUsage rate: 17.82/hr\nActive assignments: 2\n",
    ]
    stopped: list[str] = []
    clock = FakeClock()
    new_calls: list[str] = []
    status_file = tmp_path / "acquire_status.json"

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, usage_seq.pop(0), "", 0.1, 1)
        if args[0] == "new":
            gpu_arg = args[args.index("--gpu") + 1]
            new_calls.append(gpu_arg)
            # Round 1: A100 allocates (then rejected by max_rate), T4 unavailable -> advances to Round 2
            # Round 2: A100 unavailable, T4 allocates (passes refreshed delta max_rate!)
            if (len(new_calls) == 2 and gpu_arg == "T4") or (len(new_calls) == 3 and gpu_arg == "A100"):
                raise OperatorError(ErrorClass.UNAVAILABLE, "allocation refused", exit_code=ExitCode.UNAVAILABLE)
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            gpu_name = "NVIDIA A100-SXM4-40GB" if new_calls[-1] == "A100" else "Tesla T4"
            return ColabResult(args, 0, f"COLAB_OP_GPU_NAME::{gpu_name}\n", "", 0.1, 1)
        if args[0] == "stop":
            stopped.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-conc-retry",
        priority="A100,T4",
        max_rate=3.0,
        max_wait_s=300,
        poll_s=30,
        status_file=status_file,
        run_fn=fake_run,
        sleep_fn=clock.sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert res["gpu"] == "T4"
    assert stopped == ["mlr-conc-retry"]
    rate_exceeded = [a for a in res["attempts"] if a.get("result") == "RATE_EXCEEDED"]
    assert len(rate_exceeded) == 1
    assert rate_exceeded[0]["rate_per_hr"] == pytest.approx(9.59)
    assert rate_exceeded[0]["account_rate_per_hr"] == pytest.approx(12.32)
    assert res["usage_before"]["rate_per_hr"] == pytest.approx(16.50)
    assert res["usage_after"]["rate_per_hr"] == pytest.approx(17.82)
    assert usage_seq == []


def _write_colab_cli_config(path: Path, sessions: dict[str, str]) -> None:
    """Write a realistic google-colab-cli StateStore JSON mapping session_name -> SessionState."""
    payload = {
        name: {
            "name": name,
            "token": f"secret-tok-{name}",
            "url": f"https://8080-{ep}.prod.colab.dev",
            "endpoint": ep,
            "variant": "GPU",
            "accelerator": "H100",
            "machine_shape": "STANDARD",
        }
        for name, ep in sessions.items()
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _usage_text(active: int, rate: float = 0.0, balance: float = 1500.0) -> str:
    return (
        f"Current balance: {balance:.2f} compute units\n"
        f"Usage rate: {rate:.2f}/hr\n"
        f"Active assignments: {active}\n"
    )


def test_read_sibling_endpoints_ignores_missing_corrupt_and_excludes_own_config(
    tmp_path: Path,
) -> None:
    """Ownership helper reads sibling endpoints gracefully, ignores corrupt/missing files, and excludes own config."""
    cfg_dir = tmp_path / "colab-cli"
    cfg_dir.mkdir()
    own_cfg = cfg_dir / "track_a.json"
    sib_b = cfg_dir / "track_b.json"
    sib_c = tmp_path / "track_c.json"
    settings_json = cfg_dir / "settings.json"
    corrupt_json = cfg_dir / "corrupt.json"
    empty_json = cfg_dir / "empty.json"
    missing_json = tmp_path / "does_not_exist.json"

    _write_colab_cli_config(own_cfg, {"mlr-a": "m-s-own-ep"})
    _write_colab_cli_config(sib_b, {"mlr-b": "m-s-sib-b1"})
    _write_colab_cli_config(sib_c, {"mlr-c": "m-s-sib-c1"})
    settings_json.write_text(json.dumps({"latest_version": "0.8.0"}), encoding="utf-8")
    corrupt_json.write_text("{truncated json", encoding="utf-8")
    empty_json.write_text("   \n", encoding="utf-8")

    paths = resolve_sibling_config_paths(
        sibling_configs=[own_cfg, missing_json, tmp_path],
        sibling_config_dir=cfg_dir,
        exclude_config=own_cfg,
        env={SIBLING_CONFIGS_ENV: os.pathsep.join([str(sib_c), str(sib_b)])},
    )
    endpoints = read_sibling_endpoints(paths, exclude_config=own_cfg)

    assert set(endpoints.keys()) == {"m-s-sib-b1", "m-s-sib-c1"}
    assert "m-s-own-ep" not in endpoints
    assert endpoints["m-s-sib-b1"].session_name == "mlr-b"
    assert endpoints["m-s-sib-c1"].session_name == "mlr-c"


def test_acquire_concurrent_sibling_wins_same_round_0_to_1_503_continues_and_succeeds(
    tmp_path: Path,
) -> None:
    """P0 Bug A (0->1 same-round): Sibling B wins GPU before A hits 503 -> recognized as sibling, no ORPHAN_SUSPECTED."""
    own_cfg = tmp_path / "track_a.json"
    sib_cfg = tmp_path / "track_b.json"
    own_cfg.write_text("{}", encoding="utf-8")
    sib_cfg.write_text("{}", encoding="utf-8")
    status_file = tmp_path / "status_a.json"
    stderr_buf = io.StringIO()
    clock = FakeClock()
    sibling_won = False
    stopped: list[str] = []
    new_gpus: list[str] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal sibling_won
        if args[0] == "sessions":
            if not sibling_won:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            return ColabResult(
                args,
                0,
                "[?] m-s-sib-b1 | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            if not sibling_won:
                return ColabResult(args, 0, _usage_text(0, 0.0), "", 0.1, 1)
            if len(new_gpus) >= 2:
                return ColabResult(args, 0, _usage_text(2, 26.0), "", 0.1, 1)
            return ColabResult(args, 0, _usage_text(1, 16.5), "", 0.1, 1)
        if args[0] == "new":
            gpu = args[args.index("--gpu") + 1]
            new_gpus.append(gpu)
            if gpu == "H100":
                # Sibling B won H100 concurrently and wrote track_b.json before A's 503 returned.
                sibling_won = True
                _write_colab_cli_config(sib_cfg, {"mlr-b": "m-s-sib-b1"})
                raise OperatorError(
                    ErrorClass.TRANSIENT,
                    "HTTP 503 Service Unavailable",
                    retryable=True,
                    exit_code=ExitCode.TRANSIENT,
                )
            return ColabResult(args, 0, "Created\n", "", 0.2, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA A100-SXM4-40GB\n", "", 0.1, 1)
        if args[0] == "stop":
            stopped.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-a",
        priority="H100,A100",
        max_wait_s=600,
        poll_s=60,
        status_file=status_file,
        sibling_configs=[sib_cfg],
        sibling_recheck_s=3.0,
        config=OperatorConfig(colab_config=str(own_cfg)),
        run_fn=fake_run,
        sleep_fn=clock.sleep,
        clock_fn=clock,
        stderr_stream=stderr_buf,
    )
    assert res["gpu"] == "A100"
    assert new_gpus == ["H100", "A100"]
    assert stopped == []  # Never kills sibling VM!
    assert clock() == 0.0  # Sibling already present on disk -> no recheck sleep needed.
    assert res["attempts"][0]["result"] == "TRANSIENT"
    assert res["attempts"][0]["sibling_endpoints"] == ["m-s-sib-b1"]
    assert res["attempts"][1]["result"] == "OK"
    assert "m-s-sib-b1" in stderr_buf.getvalue()
    assert json.loads(status_file.read_text(encoding="utf-8"))["state"] == "acquired"


def test_acquire_concurrent_sibling_cross_round_1_to_1_503_continues_and_succeeds(
    tmp_path: Path,
) -> None:
    """P0 Bug A (1->1 cross-round): Sibling wins in Round 1; A hits 503 in Round 2 -> continues and succeeds."""
    cfg_dir = tmp_path / "colab-cli"
    cfg_dir.mkdir()
    own_cfg = cfg_dir / "track_a.json"
    sib_cfg = cfg_dir / "track_b.json"
    own_cfg.write_text("{}", encoding="utf-8")
    status_file = tmp_path / "status_cross.json"
    clock = FakeClock()
    sibling_won = False
    new_calls = 0
    stopped: list[str] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal sibling_won, new_calls
        if args[0] == "sessions":
            if not sibling_won:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            return ColabResult(
                args,
                0,
                "[?] m-s-sib-r1 | Hardware: L4 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            if not sibling_won:
                return ColabResult(args, 0, _usage_text(0, 0.0), "", 0.1, 1)
            return ColabResult(args, 0, _usage_text(1, 2.73), "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            if new_calls == 1:
                # Round 1: H100 unavailable; sibling wins before Round 2 starts.
                sibling_won = True
                _write_colab_cli_config(sib_cfg, {"mlr-b": "m-s-sib-r1"})
                raise OperatorError(
                    ErrorClass.UNAVAILABLE,
                    "Allocation refused",
                    retryable=True,
                    exit_code=ExitCode.UNAVAILABLE,
                )
            if new_calls == 2:
                # Round 2: A hits 503 while sibling is active (1 -> 1).
                raise OperatorError(
                    ErrorClass.TRANSIENT,
                    "HTTP 503 Service Unavailable",
                    retryable=True,
                    exit_code=ExitCode.TRANSIENT,
                )
            return ColabResult(args, 0, "Created\n", "", 0.2, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA H100 80GB HBM3\n", "", 0.1, 1)
        if args[0] == "stop":
            stopped.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-cross",
        priority="H100",
        max_wait_s=600,
        poll_s=60,
        status_file=status_file,
        sibling_config_dir=cfg_dir,
        sibling_recheck_s=0.0,
        config=OperatorConfig(colab_config=str(own_cfg)),
        run_fn=fake_run,
        sleep_fn=clock.sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert res["gpu"] == "H100"
    assert new_calls == 3
    assert stopped == []
    assert [a["result"] for a in res["attempts"]] == ["UNAVAILABLE", "TRANSIENT", "OK"]
    assert json.loads(status_file.read_text(encoding="utf-8"))["state"] == "acquired"


def test_acquire_sibling_delayed_config_write_caught_by_recheck(tmp_path: Path) -> None:
    """P0 Bug A race: Sibling writes its config JSON slightly after A's 503 -> recheck catches it and continues."""
    own_cfg = tmp_path / "track_a.json"
    sib_cfg = tmp_path / "track_b.json"
    own_cfg.write_text("{}", encoding="utf-8")
    # Note: sib_cfg does not even exist yet at start!
    clock = FakeClock()
    sleep_durations: list[float] = []
    sibling_on_backend = False
    new_calls = 0

    def racing_sleep(seconds: float) -> None:
        sleep_durations.append(seconds)
        clock.sleep(seconds)
        # During the 2.5s sibling recheck wait, sibling finishes flushing track_b.json!
        if sibling_on_backend and not sib_cfg.exists():
            _write_colab_cli_config(sib_cfg, {"mlr-b": "m-s-sib-delayed"})

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal sibling_on_backend, new_calls
        if args[0] == "sessions":
            if not sibling_on_backend:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            return ColabResult(
                args,
                0,
                "[?] m-s-sib-delayed | Hardware: A100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(
                args,
                0,
                _usage_text(1 if sibling_on_backend else 0, 9.59 if sibling_on_backend else 0.0),
                "",
                0.1,
                1,
            )
        if args[0] == "new":
            new_calls += 1
            if new_calls == 1:
                # Backend already shows sibling's VM, but sibling hasn't flushed sib_cfg yet!
                sibling_on_backend = True
                raise OperatorError(
                    ErrorClass.TRANSIENT,
                    "HTTP 503 Service Unavailable",
                    retryable=True,
                    exit_code=ExitCode.TRANSIENT,
                )
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA A100-SXM4-40GB\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-race",
        priority="H100,A100",
        max_wait_s=600,
        poll_s=60,
        sibling_configs=[sib_cfg],
        sibling_recheck_s=2.5,
        config=OperatorConfig(colab_config=str(own_cfg)),
        run_fn=fake_run,
        sleep_fn=racing_sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert res["gpu"] == "A100"
    assert new_calls == 2
    assert sleep_durations == [2.5]
    assert res["attempts"][0]["result"] == "TRANSIENT"
    assert res["attempts"][0]["sibling_endpoints"] == ["m-s-sib-delayed"]
    assert res["attempts"][1]["result"] == "OK"


def test_acquire_true_unknown_orphan_aborts_even_with_active_sibling_and_never_kills_sibling(
    tmp_path: Path,
) -> None:
    """True unknown orphan [?] ep_orphan still immediately triggers ORPHAN_SUSPECTED without stopping sibling VMs."""
    own_cfg = tmp_path / "track_a.json"
    sib_cfg = tmp_path / "track_b.json"
    own_cfg.write_text("{}", encoding="utf-8")
    _write_colab_cli_config(sib_cfg, {"mlr-b": "m-s-sib-b1"})
    status_file = tmp_path / "status_orphan.json"
    clock = FakeClock()
    new_called = 0
    stopped: list[str] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_called
        if args[0] == "sessions":
            if new_called == 0:
                return ColabResult(
                    args,
                    0,
                    "[?] m-s-sib-b1 | Hardware: L4 | Shape: Standard | Variant: GPU\n",
                    "",
                    0.1,
                    1,
                )
            return ColabResult(
                args,
                0,
                (
                    "[?] m-s-sib-b1 | Hardware: L4 | Shape: Standard | Variant: GPU\n"
                    "[?] ep_orphan | Hardware: H100 | Shape: Standard | Variant: GPU\n"
                ),
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(
                args,
                0,
                _usage_text(2 if new_called > 0 else 1, 19.23 if new_called > 0 else 2.73),
                "",
                0.1,
                1,
            )
        if args[0] == "new":
            new_called += 1
            raise OperatorError(
                ErrorClass.TRANSIENT,
                "HTTP 503 Service Unavailable",
                retryable=True,
                exit_code=ExitCode.TRANSIENT,
            )
        if args[0] == "stop":
            stopped.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-orphan-check",
            priority="H100,A100",
            max_wait_s=600,
            poll_s=60,
            status_file=status_file,
            sibling_configs=[sib_cfg],
            sibling_recheck_s=0.0,
            config=OperatorConfig(colab_config=str(own_cfg)),
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )

    assert exc_info.value.error_class == ErrorClass.TRANSIENT
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.retryable is False
    assert exc_info.value.details["orphan_suspected"] is True
    assert exc_info.value.details["new_unknown_sessions"] == [{"name": "?", "endpoint": "ep_orphan"}]
    assert exc_info.value.details["known_sibling_endpoints"] == ["m-s-sib-b1"]
    assert new_called == 1
    assert stopped == []  # Sibling VM must NEVER be killed!
    saved = json.loads(status_file.read_text(encoding="utf-8"))
    assert saved["state"] == "orphan_suspected"
    assert saved["orphan_suspected"] is True


def test_acquire_cross_round_sibling_does_not_double_count_and_catches_lagging_orphan(
    tmp_path: Path,
) -> None:
    """Round 2 syncs known sibling into baseline so a lagging true orphan (1->2) is still caught."""
    own_cfg = tmp_path / "track_a.json"
    sib_cfg = tmp_path / "track_b.json"
    own_cfg.write_text("{}", encoding="utf-8")
    clock = FakeClock()
    sibling_won = False
    orphan_leaked = False
    new_calls = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal sibling_won, orphan_leaked, new_calls
        if args[0] == "sessions":
            if not sibling_won:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            # Even after orphan_leaked=True, `sessions` lags and only lists the sibling!
            return ColabResult(
                args,
                0,
                "[?] m-s-sib-r1 | Hardware: L4 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            active = 2 if orphan_leaked else (1 if sibling_won else 0)
            return ColabResult(args, 0, _usage_text(active, active * 2.73), "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            if new_calls == 1:
                sibling_won = True
                _write_colab_cli_config(sib_cfg, {"mlr-b": "m-s-sib-r1"})
                raise OperatorError(ErrorClass.UNAVAILABLE, "refused", exit_code=ExitCode.UNAVAILABLE)
            orphan_leaked = True
            raise OperatorError(
                ErrorClass.TRANSIENT,
                "503 Service Unavailable",
                retryable=True,
                exit_code=ExitCode.TRANSIENT,
            )
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-lag-orphan",
            priority="H100",
            max_wait_s=600,
            poll_s=60,
            sibling_configs=[sib_cfg],
            sibling_recheck_s=0.0,
            config=OperatorConfig(colab_config=str(own_cfg)),
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.retryable is False
    assert exc_info.value.details["orphan_suspected"] is True
    assert exc_info.value.details["baseline_assignments"] == 1
    assert exc_info.value.details["expected_max_assignments"] == 1
    assert exc_info.value.details["active_assignments"] == 2


def test_acquire_stale_sibling_config_entry_does_not_mask_true_orphan(tmp_path: Path) -> None:
    """A stale endpoint sitting in a sibling config (not active on backend) must never mask a real orphan."""
    own_cfg = tmp_path / "track_a.json"
    stale_sib_cfg = tmp_path / "track_stale.json"
    own_cfg.write_text("{}", encoding="utf-8")
    _write_colab_cli_config(stale_sib_cfg, {"mlr-dead": "m-s-stale-dead"})
    new_called = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_called
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(1 if new_called > 0 else 0), "", 0.1, 1)
        if args[0] == "new":
            new_called += 1
            raise OperatorError(ErrorClass.TRANSIENT, "timeout", retryable=True, exit_code=ExitCode.TRANSIENT)
        raise AssertionError(f"Unexpected args: {args}")

    clock = FakeClock()
    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-stale-check",
            priority="H100",
            sibling_configs=[stale_sib_cfg],
            sibling_recheck_s=0.0,
            config=OperatorConfig(colab_config=str(own_cfg)),
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.details["orphan_suspected"] is True
    assert exc_info.value.retryable is False


def test_acquire_account_lock_serializes_new_only_not_backoff_and_handles_contention(
    tmp_path: Path,
) -> None:
    """Optional --account-lock is held ONLY around `colab new`, never across sleep/exec, and times out cleanly if held."""
    lock_file = tmp_path / "account.lock"
    clock = FakeClock()

    # 1. Contention check: while one handle holds the lock, a second acquisition times out cleanly.
    with account_file_lock(lock_file, timeout_s=1.0, clock_fn=clock, sleep_fn=clock.sleep):
        with pytest.raises(OperatorError) as lock_exc:
            with account_file_lock(
                lock_file,
                timeout_s=0.5,
                poll_s=0.25,
                clock_fn=clock,
                sleep_fn=clock.sleep,
            ):
                pass
        assert lock_exc.value.error_class == ErrorClass.TRANSIENT
        assert lock_exc.value.details["account_lock_timeout"] is True

    # 2. Scope check inside acquire_session: locked during `new`, unlocked during `sleep_fn` and `exec`.
    lock_busy_during: dict[str, bool] = {}
    new_calls = 0

    def _is_lock_held() -> bool:
        probe_clock = FakeClock()
        try:
            with account_file_lock(
                lock_file, timeout_s=0.0, clock_fn=probe_clock, sleep_fn=probe_clock.sleep
            ):
                return False
        except OperatorError as exc:
            if exc.details.get("account_lock_timeout"):
                return True
            raise

    def probe_sleep(seconds: float) -> None:
        lock_busy_during["sleep"] = _is_lock_held()
        clock.sleep(seconds)

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_calls
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(0), "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            lock_busy_during[f"new_{new_calls}"] = _is_lock_held()
            if new_calls == 1:
                raise OperatorError(ErrorClass.UNAVAILABLE, "refused", exit_code=ExitCode.UNAVAILABLE)
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            lock_busy_during["exec"] = _is_lock_held()
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA L4\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-lock-scope",
        priority="L4",
        max_wait_s=300,
        poll_s=30,
        account_lock=lock_file,
        run_fn=fake_run,
        sleep_fn=probe_sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert res["gpu"] == "L4"
    assert lock_busy_during == {"new_1": True, "sleep": False, "new_2": True, "exec": False}
    assert _is_lock_held() is False


def test_acquire_state_file_permission_error_stops_newly_created_vm_via_os_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0 Bug B: PermissionError during final status-file os.replace MUST stop the newly created VM and clean tmp."""
    status_file = tmp_path / "acquire_status.json"
    stopped: list[str] = []
    real_replace = os.replace
    replace_calls = 0

    def flaky_replace(src: Any, dst: Any) -> None:
        nonlocal replace_calls
        replace_calls += 1
        # Fail on the final "acquired" write (2nd write after 1st "acquiring" write).
        if Path(dst) == status_file and replace_calls == 2:
            raise PermissionError(13, "Access is denied", str(dst))
        real_replace(src, dst)

    monkeypatch.setattr(acquire_mod.os, "replace", flaky_replace)

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(0), "", 0.1, 1)
        if args[0] == "new":
            gpu = args[args.index("--gpu") + 1]
            if gpu == "H100":
                raise OperatorError(ErrorClass.UNAVAILABLE, "refused", exit_code=ExitCode.UNAVAILABLE)
            return ColabResult(args, 0, "Created\n", "", 0.2, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA A100-SXM4-40GB\n", "", 0.1, 1)
        if args[0] == "stop":
            stopped.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    clock = FakeClock()
    with pytest.raises(PermissionError):
        acquire_session(
            session="mlr-state-fail",
            priority="H100,A100",
            max_wait_s=300,
            poll_s=30,
            status_file=status_file,
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )

    assert len(stopped) >= 1
    assert stopped == ["mlr-state-fail"]
    # Temporary status write files must be cleaned up on failure.
    leftover_tmps = list(tmp_path.glob("*.tmp"))
    assert leftover_tmps == []


def test_acquire_final_status_write_permission_error_stops_vm_but_reuse_does_not(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0 Bug B: Direct _write_status_file PermissionError stops newly created VM, while --reuse never kills existing VM."""
    status_file = tmp_path / "status.json"
    stopped_new: list[str] = []

    def fail_on_acquired(path: Path | None, payload: dict[str, Any]) -> None:
        if path is not None and payload.get("state") == "acquired":
            raise PermissionError("simulated locked status file on Windows")

    monkeypatch.setattr(acquire_mod, "_write_status_file", fail_on_acquired)

    def fake_run_new(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(0), "", 0.1, 1)
        if args[0] == "new":
            return ColabResult(args, 0, "Created\n", "", 0.2, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA H100 80GB HBM3\n", "", 0.1, 1)
        if args[0] == "stop":
            stopped_new.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    clock_new = FakeClock()
    with pytest.raises(PermissionError):
        acquire_session(
            session="mlr-leak-guard",
            priority="H100",
            status_file=status_file,
            run_fn=fake_run_new,
            sleep_fn=clock_new.sleep,
            clock_fn=clock_new,
            stderr_stream=io.StringIO(),
        )
    assert stopped_new == ["mlr-leak-guard"]

    # When reuse=True attaches to an already-existing VM, status write failure must NOT stop the pre-existing VM.
    stopped_reuse: list[str] = []

    def fake_run_reuse(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(
                args,
                0,
                "[mlr-existing] m-s-exist1 | Hardware: A100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(1, 9.59), "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA A100-SXM4-40GB\n", "", 0.1, 1)
        if args[0] == "stop":
            stopped_reuse.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    clock_reuse = FakeClock()
    with pytest.raises(PermissionError):
        acquire_session(
            session="mlr-existing",
            priority="A100",
            reuse=True,
            status_file=status_file,
            run_fn=fake_run_reuse,
            sleep_fn=clock_reuse.sleep,
            clock_fn=clock_reuse,
            stderr_stream=io.StringIO(),
        )
    assert stopped_reuse == []


def test_acquire_env_multi_sibling_0_to_2_and_sessions_lag_recheck(tmp_path: Path) -> None:
    """COLAB_OPERATOR_SIBLING_CONFIGS resolves multiple siblings (0->2) and recheck catches backend sessions lag."""
    own_cfg = tmp_path / "track_a.json"
    sib_b = tmp_path / "track_b.json"
    sib_c = tmp_path / "track_c.json"
    own_cfg.write_text("{}", encoding="utf-8")
    _write_colab_cli_config(sib_b, {"mlr-b": "m-s-sib-b1"})
    _write_colab_cli_config(sib_c, {"mlr-c": "m-s-sib-c1"})

    clock = FakeClock()
    rechecked = False
    new_calls = 0

    def lag_sleep(seconds: float) -> None:
        nonlocal rechecked
        rechecked = True
        clock.sleep(seconds)

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_calls
        if args[0] == "sessions":
            if new_calls == 0:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            if not rechecked:
                # Simulate backend sessions list momentarily lagging behind usage (shows only 1 of 2 siblings).
                return ColabResult(
                    args,
                    0,
                    "[?] m-s-sib-b1 | Hardware: L4 | Shape: Standard | Variant: GPU\n",
                    "",
                    0.1,
                    1,
                )
            return ColabResult(
                args,
                0,
                (
                    "[?] m-s-sib-b1 | Hardware: L4 | Shape: Standard | Variant: GPU\n"
                    "[?] m-s-sib-c1 | Hardware: T4 | Shape: Standard | Variant: GPU\n"
                ),
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            active = 2 if new_calls > 0 else 0
            return ColabResult(args, 0, _usage_text(active, active * 2.0), "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            if new_calls == 1:
                raise OperatorError(ErrorClass.TRANSIENT, "503", retryable=True, exit_code=ExitCode.TRANSIENT)
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::Tesla T4\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-env-sib",
        priority="H100,T4",
        sibling_recheck_s=2.0,
        env={SIBLING_CONFIGS_ENV: os.pathsep.join([str(sib_b), str(sib_c)])},
        config=OperatorConfig(colab_config=str(own_cfg)),
        run_fn=fake_run,
        sleep_fn=lag_sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert rechecked is True
    assert res["gpu"] == "T4"
    assert res["attempts"][0]["sibling_endpoints"] == ["m-s-sib-b1", "m-s-sib-c1"]


def test_acquire_keyboard_interrupt_during_final_status_write_cleans_up_vm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BaseException (KeyboardInterrupt) during final status write still stops the newly created VM."""
    status_file = tmp_path / "status.json"
    stopped: list[str] = []

    def interrupt_on_acquired(path: Path | None, payload: dict[str, Any]) -> None:
        if path is not None and payload.get("state") == "acquired":
            raise KeyboardInterrupt("simulated Ctrl-C during final write")

    monkeypatch.setattr(acquire_mod, "_write_status_file", interrupt_on_acquired)

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(0), "", 0.1, 1)
        if args[0] == "new":
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA L4\n", "", 0.1, 1)
        if args[0] == "stop":
            stopped.append(args[2])
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    clock = FakeClock()
    with pytest.raises(KeyboardInterrupt):
        acquire_session(
            session="mlr-sigint",
            priority="L4",
            status_file=status_file,
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert stopped == ["mlr-sigint"]


def test_acquire_baseline_interleaving_round1_sibling_between_sessions_and_usage_catches_orphan(
    tmp_path: Path,
) -> None:
    """Blocking #1 (Round 1 interleaving): Sibling created between initial sessions([]) and usage(1) must neither double-count nor mask a lagging orphan."""
    own_cfg = tmp_path / "track_a.json"
    sib_cfg = tmp_path / "track_b.json"
    own_cfg.write_text("{}", encoding="utf-8")
    sib_cfg.write_text("{}", encoding="utf-8")

    # Subcase A: Sibling creates m-s-sib-r1 between initial list_sessions([]) and usage(1),
    # then `colab new` hits 503 AND leaks a lagging true orphan (active=2, sessions still shows only m-s-sib-r1).
    sessions_calls = 0
    new_calls = 0

    def fake_run_orphan(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal sessions_calls, new_calls
        if args[0] == "sessions":
            sessions_calls += 1
            if sessions_calls == 1:
                # Immediately after initial sessions([]), sibling B wins GPU & writes track_b.json before usage() runs!
                _write_colab_cli_config(sib_cfg, {"mlr-b": "m-s-sib-r1"})
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            return ColabResult(
                args,
                0,
                "[?] m-s-sib-r1 | Hardware: L4 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            active = 2 if new_calls > 0 else 1
            return ColabResult(args, 0, _usage_text(active, active * 2.73), "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            raise OperatorError(ErrorClass.TRANSIENT, "HTTP 503", retryable=True, exit_code=ExitCode.TRANSIENT)
        raise AssertionError(f"Unexpected args: {args}")

    clock_orphan = FakeClock()
    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-r1-interleave-orphan",
            priority="H100,A100",
            sibling_configs=[sib_cfg],
            sibling_recheck_s=0.0,
            config=OperatorConfig(colab_config=str(own_cfg)),
            run_fn=fake_run_orphan,
            sleep_fn=clock_orphan.sleep,
            clock_fn=clock_orphan,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.retryable is False
    assert exc_info.value.details["orphan_suspected"] is True
    assert exc_info.value.details["expected_max_assignments"] == 1
    assert exc_info.value.details["active_assignments"] == 2
    assert new_calls == 1

    # Subcase B: Same interleaving, but clean 503 (no orphan, active stays 1) -> continues and succeeds!
    sib_cfg.write_text("{}", encoding="utf-8")
    sessions_calls_b = 0
    new_calls_b = 0

    def fake_run_clean(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal sessions_calls_b, new_calls_b
        if args[0] == "sessions":
            sessions_calls_b += 1
            if sessions_calls_b == 1:
                _write_colab_cli_config(sib_cfg, {"mlr-b": "m-s-sib-r1"})
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            return ColabResult(
                args,
                0,
                "[?] m-s-sib-r1 | Hardware: L4 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            active = 2 if new_calls_b >= 2 else 1
            return ColabResult(args, 0, _usage_text(active, active * 2.73), "", 0.1, 1)
        if args[0] == "new":
            new_calls_b += 1
            if new_calls_b == 1:
                raise OperatorError(ErrorClass.TRANSIENT, "HTTP 503", retryable=True, exit_code=ExitCode.TRANSIENT)
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA A100-SXM4-40GB\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    clock_clean = FakeClock()
    res = acquire_session(
        session="mlr-r1-interleave-clean",
        priority="H100,A100",
        sibling_configs=[sib_cfg],
        sibling_recheck_s=0.0,
        config=OperatorConfig(colab_config=str(own_cfg)),
        run_fn=fake_run_clean,
        sleep_fn=clock_clean.sleep,
        clock_fn=clock_clean,
        stderr_stream=io.StringIO(),
    )
    assert res["gpu"] == "A100"
    assert new_calls_b == 2


def test_acquire_baseline_interleaving_cross_round_and_reverse_order_no_false_positive_or_double_count(
    tmp_path: Path,
) -> None:
    """Blocking #1 (Cross-round & reverse sampling order): No false positive on 0->1 and no double-counting on 1->2."""
    sib_map = {
        "m-s-sib-r2": SiblingEndpoint(
            endpoint="m-s-sib-r2", session_name="mlr-b", config_path="track_b.json"
        )
    }
    post_sessions = [{"name": "?", "endpoint": "m-s-sib-r2", "orphan": True}]

    # Reverse sampling order: usage sampled as 0, sibling created, then sessions sampled [?] m-s-sib-r2.
    clean_assessment = assess_transient_orphan(
        post_sessions,
        UsageInfo(balance=1000.0, rate_per_hr=2.73, active_assignments=1, ts="2026-12-19T00:00:00Z"),
        baseline_session_keys={("?", "m-s-sib-r2")},
        baseline_assignments=0,
        sibling_endpoints=sib_map,
    )
    assert clean_assessment.orphan_suspected is False
    assert clean_assessment.expected_max_assignments == 1

    orphan_assessment = assess_transient_orphan(
        post_sessions,
        UsageInfo(balance=1000.0, rate_per_hr=12.32, active_assignments=2, ts="2026-12-19T00:00:00Z"),
        baseline_session_keys={("?", "m-s-sib-r2")},
        baseline_assignments=0,
        sibling_endpoints=sib_map,
    )
    assert orphan_assessment.orphan_suspected is True
    assert orphan_assessment.expected_max_assignments == 1

    # End-to-end cross-round interleaving: Round 2 refreshes sessions([]) -> sibling creates m-s-sib-r2 -> usage(1).
    own_cfg = tmp_path / "track_a.json"
    sib_cfg = tmp_path / "track_b.json"
    own_cfg.write_text("{}", encoding="utf-8")
    sib_cfg.write_text("{}", encoding="utf-8")
    clock = FakeClock()
    sibling_active = False
    round2_sessions_seen = False
    new_calls = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal sibling_active, round2_sessions_seen, new_calls
        if args[0] == "sessions":
            if new_calls == 1 and not round2_sessions_seen:
                # Start of Round 2: sessions returns [] first, then sibling immediately wins before Round 2 usage()!
                round2_sessions_seen = True
                sibling_active = True
                _write_colab_cli_config(sib_cfg, {"mlr-b": "m-s-sib-r2"})
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            if not sibling_active:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            return ColabResult(
                args,
                0,
                "[?] m-s-sib-r2 | Hardware: L4 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            active = 2 if new_calls >= 3 else (1 if sibling_active else 0)
            return ColabResult(args, 0, _usage_text(active, active * 2.73), "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            if new_calls == 1:
                raise OperatorError(ErrorClass.UNAVAILABLE, "refused", exit_code=ExitCode.UNAVAILABLE)
            if new_calls == 2:
                raise OperatorError(ErrorClass.TRANSIENT, "HTTP 503", retryable=True, exit_code=ExitCode.TRANSIENT)
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA H100 80GB HBM3\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    res = acquire_session(
        session="mlr-cross-interleave",
        priority="H100",
        max_wait_s=600,
        poll_s=60,
        sibling_configs=[sib_cfg],
        sibling_recheck_s=0.0,
        config=OperatorConfig(colab_config=str(own_cfg)),
        run_fn=fake_run,
        sleep_fn=clock.sleep,
        clock_fn=clock,
        stderr_stream=io.StringIO(),
    )
    assert res["gpu"] == "H100"
    assert new_calls == 3


def test_acquire_recheck_usage_failure_fails_closed_as_orphan_suspected(tmp_path: Path) -> None:
    """Blocking #2a: If recheck `usage` fails after initial anomaly, MUST fail-closed as ORPHAN_SUSPECTED (never continue to new)."""
    own_cfg = tmp_path / "track_a.json"
    sib_cfg = tmp_path / "track_b.json"
    own_cfg.write_text("{}", encoding="utf-8")
    sib_cfg.write_text("{}", encoding="utf-8")
    status_file = tmp_path / "status_recheck_usage.json"
    clock = FakeClock()
    usage_calls = 0
    new_calls = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal usage_calls, new_calls
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            usage_calls += 1
            if usage_calls == 1:
                return ColabResult(args, 0, _usage_text(0), "", 0.1, 1)
            if usage_calls == 2:
                # Initial post-503 check detects unexpected active assignment (0 -> 1)!
                return ColabResult(args, 0, _usage_text(1, 9.59), "", 0.1, 1)
            # Recheck usage probe fails transiently!
            raise OperatorError(
                ErrorClass.TRANSIENT,
                "HTTP 503 Service Unavailable on usage",
                retryable=True,
                exit_code=ExitCode.TRANSIENT,
            )
        if args[0] == "new":
            new_calls += 1
            raise OperatorError(ErrorClass.TRANSIENT, "HTTP 503", retryable=True, exit_code=ExitCode.TRANSIENT)
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-recheck-usage-fail",
            priority="H100,A100",
            status_file=status_file,
            sibling_configs=[sib_cfg],
            sibling_recheck_s=3.0,
            config=OperatorConfig(colab_config=str(own_cfg)),
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.error_class == ErrorClass.TRANSIENT
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.retryable is False
    assert exc_info.value.details["orphan_suspected"] is True
    assert "usage_recheck_failed" in exc_info.value.details["recheck_error"]
    assert new_calls == 1  # Never tried A100!
    assert clock() == 3.0
    assert json.loads(status_file.read_text(encoding="utf-8"))["state"] == "orphan_suspected"


def test_acquire_recheck_sessions_failure_fails_closed_non_retryable(tmp_path: Path) -> None:
    """Blocking #2b: If recheck `sessions` fails after initial anomaly, MUST fail-closed with retryable=False ORPHAN_SUSPECTED."""
    own_cfg = tmp_path / "track_a.json"
    sib_cfg = tmp_path / "track_b.json"
    own_cfg.write_text("{}", encoding="utf-8")
    sib_cfg.write_text("{}", encoding="utf-8")
    status_file = tmp_path / "status_recheck_sessions.json"
    clock = FakeClock()
    sessions_calls = 0
    new_calls = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal sessions_calls, new_calls
        if args[0] == "sessions":
            sessions_calls += 1
            if sessions_calls == 1:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            if sessions_calls == 2:
                return ColabResult(
                    args,
                    0,
                    "[?] m-s-mystery | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                    "",
                    0.1,
                    1,
                )
            # Recheck sessions probe fails with retryable=True!
            raise OperatorError(
                ErrorClass.TRANSIENT,
                "HTTP 502 Bad Gateway on sessions",
                retryable=True,
                exit_code=ExitCode.TRANSIENT,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(1 if new_calls > 0 else 0), "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            raise OperatorError(ErrorClass.TRANSIENT, "HTTP 503", retryable=True, exit_code=ExitCode.TRANSIENT)
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-recheck-sessions-fail",
            priority="H100,A100",
            status_file=status_file,
            sibling_configs=[sib_cfg],
            sibling_recheck_s=2.0,
            config=OperatorConfig(colab_config=str(own_cfg)),
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.error_class == ErrorClass.TRANSIENT
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.retryable is False
    assert exc_info.value.details["orphan_suspected"] is True
    assert "sessions_recheck_failed" in exc_info.value.details["recheck_error"]
    assert new_calls == 1
    assert json.loads(status_file.read_text(encoding="utf-8"))["state"] == "orphan_suspected"


def test_read_sibling_endpoints_rejects_orphan_and_unnamed_entries_and_handles_invalid_utf8(
    tmp_path: Path,
) -> None:
    """Blocking #3 & Nit #5: Reject name='?', empty name, orphan=true claims; ignore truncated UTF-8 files cleanly."""
    cfg_dir = tmp_path / "colab-cli"
    cfg_dir.mkdir()
    own_cfg = cfg_dir / "track_a.json"
    own_cfg.write_text("{}", encoding="utf-8")

    # Spoofed/orphan entries that MUST NOT be trusted as sibling ownership proofs.
    (cfg_dir / "spoof_q.json").write_text(
        json.dumps(
            {
                "?": {"name": "?", "endpoint": "m-s-q-both"},
                "mlr-q-name": {"name": "?", "endpoint": "m-s-q-name"},
                "mlr-empty-name": {"name": "   ", "endpoint": "m-s-empty-name"},
                "mlr-orphan-flag": {
                    "name": "mlr-orphan-flag",
                    "endpoint": "m-s-orphan-flag",
                    "orphan": True,
                },
                "mlr-orphan-str": {
                    "name": "mlr-orphan-str",
                    "endpoint": "m-s-orphan-str",
                    "orphan": "true",
                },
            }
        ),
        encoding="utf-8",
    )
    (cfg_dir / "spoof_key_q.json").write_text(
        json.dumps({"?": {"endpoint": "m-s-key-q-only"}}),
        encoding="utf-8",
    )
    (cfg_dir / "spoof_list.json").write_text(
        json.dumps(
            {
                "sessions": [
                    {"name": "?", "endpoint": "m-s-list-q", "orphan": True},
                    {"endpoint": "m-s-list-noname"},
                    {"name": "mlr-legit-list", "endpoint": "m-s-legit-list", "orphan": False},
                ]
            }
        ),
        encoding="utf-8",
    )
    # Nit #5: truncated multi-byte UTF-8 sequence written mid-flush.
    (cfg_dir / "truncated_utf8.json").write_bytes(b'{"mlr-utf8": {"name": "\xe4\xb8')
    # Legitimate sibling config.
    _write_colab_cli_config(cfg_dir / "track_b.json", {"mlr-b": "m-s-legit-b"})

    paths = resolve_sibling_config_paths(sibling_config_dir=cfg_dir, exclude_config=own_cfg)
    endpoints = read_sibling_endpoints(paths, exclude_config=own_cfg)
    assert set(endpoints.keys()) == {"m-s-legit-b", "m-s-legit-list"}

    # Defense in depth: assess_transient_orphan also refuses SiblingEndpoint with name='?' or ''.
    direct_assessment = assess_transient_orphan(
        [{"name": "?", "endpoint": "m-s-q-direct", "orphan": True}],
        UsageInfo(balance=1000.0, rate_per_hr=2.73, active_assignments=1, ts="2026-12-19T00:00:00Z"),
        baseline_session_keys=set(),
        baseline_assignments=0,
        sibling_endpoints={
            "m-s-q-direct": SiblingEndpoint(
                endpoint="m-s-q-direct", session_name="?", config_path="bad.json"
            )
        },
    )
    assert direct_assessment.orphan_suspected is True
    assert direct_assessment.new_unknown == frozenset({("?", "m-s-q-direct")})

    # End-to-end acquire: spoofed orphan=true entry in sibling_config_dir does NOT suppress ORPHAN_SUSPECTED!
    new_called = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_called
        if args[0] == "sessions":
            if new_called == 0:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            return ColabResult(
                args,
                0,
                "[?] m-s-orphan-flag | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(1 if new_called > 0 else 0), "", 0.1, 1)
        if args[0] == "new":
            new_called += 1
            raise OperatorError(ErrorClass.TRANSIENT, "HTTP 503", retryable=True, exit_code=ExitCode.TRANSIENT)
        raise AssertionError(f"Unexpected args: {args}")

    clock = FakeClock()
    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-spoof-reject",
            priority="H100,A100",
            sibling_config_dir=cfg_dir,
            sibling_recheck_s=0.0,
            config=OperatorConfig(colab_config=str(own_cfg)),
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.retryable is False
    assert exc_info.value.details["orphan_suspected"] is True
    assert exc_info.value.details["new_unknown_sessions"] == [
        {"name": "?", "endpoint": "m-s-orphan-flag"}
    ]
    assert new_called == 1


def test_acquire_state_file_permission_error_with_unverified_stop_exposes_cleanup_unverified_and_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocking #4: If stop_session verification fails after status PermissionError (or MISMATCH), retain ownership and surface cleanup_unverified + surviving endpoint."""
    status_file = tmp_path / "status.json"
    stderr_buf = io.StringIO()

    def fail_on_acquired(path: Path | None, payload: dict[str, Any]) -> None:
        if path is not None and payload.get("state") == "acquired":
            raise PermissionError("WinError 5: locked status file")

    with monkeypatch.context() as mp:
        mp.setattr(acquire_mod, "_write_status_file", fail_on_acquired)

        created = False
        stop_calls = 0

        def fake_run_persisting(args: list[str], **kwargs: Any) -> ColabResult:
            nonlocal created, stop_calls
            if args[0] == "sessions":
                if not created:
                    return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
                # Even after `colab stop`, the VM refuses to disappear!
                return ColabResult(
                    args,
                    0,
                    "[mlr-unverified] m-s-still-billing | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                    "",
                    0.1,
                    1,
                )
            if args[0] == "usage":
                return ColabResult(args, 0, _usage_text(1 if created else 0, 16.5 if created else 0.0), "", 0.1, 1)
            if args[0] == "new":
                created = True
                return ColabResult(args, 0, "Created\n", "", 0.1, 1)
            if args[0] == "exec":
                return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA H100 80GB HBM3\n", "", 0.1, 1)
            if args[0] == "stop":
                stop_calls += 1
                return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
            raise AssertionError(f"Unexpected args: {args}")

        clock = FakeClock()
        with pytest.raises(OperatorError) as exc_info:
            acquire_session(
                session="mlr-unverified",
                priority="H100",
                status_file=status_file,
                run_fn=fake_run_persisting,
                sleep_fn=clock.sleep,
                clock_fn=clock,
                stderr_stream=stderr_buf,
            )

    assert stop_calls == 1
    assert exc_info.value.retryable is False
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert isinstance(exc_info.value.__cause__, PermissionError)
    assert exc_info.value.details["cleanup_unverified"] is True
    assert exc_info.value.details["surviving_endpoints"] == ["m-s-still-billing"]
    assert exc_info.value.details["remaining_created_sessions"] == ["mlr-unverified"]
    assert exc_info.value.details["cause_type"] == "PermissionError"
    assert exc_info.value.details["unverified_sessions"][0]["session"] == "mlr-unverified"
    assert exc_info.value.details["unverified_sessions"][0]["endpoint"] == "m-s-still-billing"
    assert exc_info.value.details["unverified_sessions"][0]["verified"] is False
    assert "m-s-still-billing" in stderr_buf.getvalue()

    # Mid-loop GPU mismatch with unverified stop MUST also abort immediately instead of calling `new` again!
    mismatch_status = tmp_path / "mismatch_status.json"
    mismatch_created = False
    mismatch_new_calls = 0

    def fake_run_mismatch_persisting(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal mismatch_created, mismatch_new_calls
        if args[0] == "sessions":
            if not mismatch_created:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            return ColabResult(
                args,
                0,
                "[mlr-mm-live] m-s-mm-stuck | Hardware: T4 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(1 if mismatch_created else 0), "", 0.1, 1)
        if args[0] == "new":
            mismatch_new_calls += 1
            mismatch_created = True
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::Tesla T4\n", "", 0.1, 1)
        if args[0] == "stop":
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    clock_mm = FakeClock()
    with pytest.raises(OperatorError) as mm_exc:
        acquire_session(
            session="mlr-mm-live",
            priority="H100,A100",
            status_file=mismatch_status,
            run_fn=fake_run_mismatch_persisting,
            sleep_fn=clock_mm.sleep,
            clock_fn=clock_mm,
            stderr_stream=io.StringIO(),
        )
    assert mismatch_new_calls == 1  # Aborted immediately; never tried A100 while T4 is still alive!
    assert mm_exc.value.retryable is False
    assert mm_exc.value.details["cleanup_unverified"] is True
    assert mm_exc.value.details["surviving_endpoints"] == ["m-s-mm-stuck"]
    assert mm_exc.value.details["remaining_created_sessions"] == ["mlr-mm-live"]
    saved_mm = json.loads(mismatch_status.read_text(encoding="utf-8"))
    assert saved_mm["state"] == "cleanup_unverified"
    assert saved_mm["cleanup_unverified"] is True
    assert saved_mm["surviving_endpoints"] == ["m-s-mm-stuck"]


def test_acquire_cross_round_delayed_orphan_after_prior_503_aborts_before_second_new(
    tmp_path: Path,
) -> None:
    """Round-2 #1: Delayed unknown [?] X (or usage bump) appearing on Round 2 after Round 1 503 aborts BEFORE calling `new` again."""
    # Subcase A: Delayed unknown [?] m-s-delayed-orphan surfaces on Round 2 start.
    clock = FakeClock()
    new_calls = 0
    round2_started = False

    def sleep_advance(seconds: float) -> None:
        nonlocal round2_started
        round2_started = True
        clock.sleep(seconds)

    def fake_run_delayed_ep(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_calls
        if args[0] == "sessions":
            if not round2_started:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            return ColabResult(
                args,
                0,
                "[?] m-s-delayed-orphan | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(1 if round2_started else 0), "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            raise OperatorError(ErrorClass.TRANSIENT, "HTTP 503", retryable=True, exit_code=ExitCode.TRANSIENT)
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-delayed-orphan",
            priority="H100",
            max_wait_s=600,
            poll_s=60,
            run_fn=fake_run_delayed_ep,
            sleep_fn=sleep_advance,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.retryable is False
    assert exc_info.value.details["orphan_suspected"] is True
    assert exc_info.value.details["delayed_from_prior_transient"] is True
    assert exc_info.value.details["new_unknown_sessions"] == [
        {"name": "?", "endpoint": "m-s-delayed-orphan"}
    ]
    assert new_calls == 1  # Never issued a second `colab new`!

    # Subcase B: Delayed usage-only jump (0 -> 1, sessions still empty) on Round 2 after Round 1 503.
    clock_b = FakeClock()
    new_calls_b = 0
    round2_b = False

    def sleep_advance_b(seconds: float) -> None:
        nonlocal round2_b
        round2_b = True
        clock_b.sleep(seconds)

    def fake_run_delayed_usage(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_calls_b
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(1 if round2_b else 0), "", 0.1, 1)
        if args[0] == "new":
            new_calls_b += 1
            raise OperatorError(ErrorClass.TRANSIENT, "HTTP 503", retryable=True, exit_code=ExitCode.TRANSIENT)
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_b:
        acquire_session(
            session="mlr-delayed-usage",
            priority="H100",
            max_wait_s=600,
            poll_s=60,
            run_fn=fake_run_delayed_usage,
            sleep_fn=sleep_advance_b,
            clock_fn=clock_b,
            stderr_stream=io.StringIO(),
        )
    assert exc_b.value.exit_code == ExitCode.TRANSIENT
    assert exc_b.value.retryable is False
    assert exc_b.value.details["orphan_suspected"] is True
    assert exc_b.value.details["delayed_from_prior_transient"] is True
    assert new_calls_b == 1


def test_acquire_recheck_empty_sessions_never_clears_unclaimed_initial_unknown_endpoint(
    tmp_path: Path,
) -> None:
    """Round-2 #2: Empty `list_sessions()` on recheck MUST fail-closed if initially observed unknown endpoint X was never claimed by a sibling."""
    own_cfg = tmp_path / "track_a.json"
    sib_cfg = tmp_path / "track_b.json"
    own_cfg.write_text("{}", encoding="utf-8")
    sib_cfg.write_text("{}", encoding="utf-8")
    clock = FakeClock()
    sessions_calls = 0
    new_calls = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal sessions_calls, new_calls
        if args[0] == "sessions":
            sessions_calls += 1
            if sessions_calls == 1:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            if sessions_calls == 2:
                # Initial post-503 check observes unknown endpoint X.
                return ColabResult(
                    args,
                    0,
                    "[?] m-s-unclaimed-x | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                    "",
                    0.1,
                    1,
                )
            # Recheck transiently returns empty list!
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            active = 1 if sessions_calls == 2 else 0
            return ColabResult(args, 0, _usage_text(active), "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            raise OperatorError(ErrorClass.TRANSIENT, "HTTP 503", retryable=True, exit_code=ExitCode.TRANSIENT)
        raise AssertionError(f"Unexpected args: {args}")

    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-recheck-empty",
            priority="H100,A100",
            sibling_configs=[sib_cfg],
            sibling_recheck_s=3.0,
            config=OperatorConfig(colab_config=str(own_cfg)),
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.retryable is False
    assert exc_info.value.details["orphan_suspected"] is True
    assert exc_info.value.details["new_unknown_sessions"] == [
        {"name": "?", "endpoint": "m-s-unclaimed-x"}
    ]
    assert exc_info.value.details["recheck_error"] == "unclaimed_initial_unknown_persists"
    assert new_calls == 1


def test_read_sibling_endpoints_ignores_metadata_dict_in_wrapper_and_nameless_top_level(
    tmp_path: Path,
) -> None:
    """Round-2 #3: Never parse arbitrary `metadata` dicts in wrapper documents or nameless top-level dicts as siblings."""
    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir()
    own_cfg = cfg_dir / "track_a.json"
    own_cfg.write_text("{}", encoding="utf-8")

    (cfg_dir / "wrap_empty_meta.json").write_text(
        json.dumps({"sessions": {}, "metadata": {"endpoint": "ep_meta_1"}}),
        encoding="utf-8",
    )
    (cfg_dir / "wrap_named_meta.json").write_text(
        json.dumps({"sessions": {}, "metadata": {"name": "meta", "endpoint": "ep_meta_2"}}),
        encoding="utf-8",
    )
    (cfg_dir / "wrap_list_meta.json").write_text(
        json.dumps({"sessions": [], "metadata": {"name": "meta", "endpoint": "ep_meta_3"}}),
        encoding="utf-8",
    )
    (cfg_dir / "top_nameless_meta.json").write_text(
        json.dumps({"metadata": {"endpoint": "ep_meta_4"}}),
        encoding="utf-8",
    )
    (cfg_dir / "wrap_valid_plus_meta.json").write_text(
        json.dumps(
            {
                "sessions": {"mlr-wrap": {"endpoint": "ep_legit_wrap"}},
                "metadata": {"name": "meta", "endpoint": "ep_meta_5"},
            }
        ),
        encoding="utf-8",
    )
    _write_colab_cli_config(cfg_dir / "track_b.json", {"mlr-top": "ep_legit_top"})

    paths = resolve_sibling_config_paths(sibling_config_dir=cfg_dir, exclude_config=own_cfg)
    endpoints = read_sibling_endpoints(paths, exclude_config=own_cfg)
    assert set(endpoints.keys()) == {"ep_legit_wrap", "ep_legit_top"}


def test_acquire_cleanup_detects_endpoint_surviving_as_unnamed_orphan_after_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round-2 #4: If `colab stop` deletes local name while same endpoint stays alive as `[?] ep`, cleanup MUST report cleanup_unverified."""
    own_cfg = tmp_path / "track_a.json"
    own_cfg.write_text("{}", encoding="utf-8")
    status_file = tmp_path / "status.json"

    def fail_on_acquired(path: Path | None, payload: dict[str, Any]) -> None:
        if path is not None and payload.get("state") == "acquired":
            raise PermissionError("locked status file")

    monkeypatch.setattr(acquire_mod, "_write_status_file", fail_on_acquired)

    created = False
    stopped_called = False

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal created, stopped_called
        if args[0] == "sessions":
            if not created:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            if not stopped_called:
                return ColabResult(
                    args,
                    0,
                    "[mlr-name-gone] m-s-still-as-q | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                    "",
                    0.1,
                    1,
                )
            # `colab stop` removed local name, but backend endpoint is STILL billing as `[?]`!
            return ColabResult(
                args,
                0,
                "[?] m-s-still-as-q | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(1 if created else 0), "", 0.1, 1)
        if args[0] == "new":
            created = True
            _write_colab_cli_config(own_cfg, {"mlr-name-gone": "m-s-still-as-q"})
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        if args[0] == "exec":
            return ColabResult(args, 0, "COLAB_OP_GPU_NAME::NVIDIA H100 80GB HBM3\n", "", 0.1, 1)
        if args[0] == "stop":
            stopped_called = True
            own_cfg.write_text("{}", encoding="utf-8")  # Local entry deleted!
            return ColabResult(args, 0, "Stopped\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    clock = FakeClock()
    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-name-gone",
            priority="H100",
            status_file=status_file,
            config=OperatorConfig(colab_config=str(own_cfg)),
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=io.StringIO(),
        )
    assert exc_info.value.retryable is False
    assert exc_info.value.details["cleanup_unverified"] is True
    assert exc_info.value.details["surviving_endpoints"] == ["m-s-still-as-q"]
    assert exc_info.value.details["remaining_created_sessions"] == ["mlr-name-gone"]


def test_acquire_orphan_status_write_permission_error_preserves_exit_6_orphan_suspected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round-2 #5: PermissionError while writing `orphan_suspected` status file MUST NOT override exit 6 ORPHAN_SUSPECTED."""
    status_file = tmp_path / "status.json"
    stderr_buf = io.StringIO()
    new_called = 0

    def fail_orphan_write(path: Path | None, payload: dict[str, Any]) -> None:
        if path is not None and payload.get("state") == "orphan_suspected":
            raise PermissionError("WinError 5: status file locked")

    monkeypatch.setattr(acquire_mod, "_write_status_file", fail_orphan_write)

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_called
        if args[0] == "sessions":
            if new_called == 0:
                return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
            return ColabResult(
                args,
                0,
                "[?] m-s-ghost-ep | Hardware: H100 | Shape: Standard | Variant: GPU\n",
                "",
                0.1,
                1,
            )
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(1 if new_called > 0 else 0), "", 0.1, 1)
        if args[0] == "new":
            new_called += 1
            raise OperatorError(ErrorClass.TRANSIENT, "HTTP 503", retryable=True, exit_code=ExitCode.TRANSIENT)
        raise AssertionError(f"Unexpected args: {args}")

    clock = FakeClock()
    with pytest.raises(OperatorError) as exc_info:
        acquire_session(
            session="mlr-orphan-io",
            priority="H100",
            status_file=status_file,
            run_fn=fake_run,
            sleep_fn=clock.sleep,
            clock_fn=clock,
            stderr_stream=stderr_buf,
        )
    assert exc_info.value.error_class == ErrorClass.TRANSIENT
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.retryable is False
    assert exc_info.value.details["orphan_suspected"] is True
    assert "WARNING: failed to write status file" in stderr_buf.getvalue()


def test_acquire_account_lock_bounded_by_remaining_max_wait_and_rechecks_deadline_after_lock(
    tmp_path: Path,
) -> None:
    """Round-2 #6: Account lock wait never exceeds remaining max_wait_s, and post-lock deadline expiry raises WAIT_TIMEOUT without calling `new`."""
    lock_file = tmp_path / "account.lock"

    # Subcase A: Lock held indefinitely while max_wait_s=5.0 and default lock timeout -> exits WAIT_TIMEOUT at t=5.0.
    clock_a = FakeClock()
    new_calls_a = 0

    def fake_run_a(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_calls_a
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(0), "", 0.1, 1)
        if args[0] == "new":
            new_calls_a += 1
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    with account_file_lock(lock_file, timeout_s=1.0, clock_fn=clock_a, sleep_fn=clock_a.sleep):
        with pytest.raises(OperatorError) as exc_a:
            acquire_session(
                session="mlr-lock-maxwait",
                priority="H100",
                max_wait_s=5.0,
                poll_s=60.0,
                account_lock=lock_file,
                account_lock_timeout_s=DEFAULT_ACCOUNT_LOCK_TIMEOUT_S,
                run_fn=fake_run_a,
                sleep_fn=clock_a.sleep,
                clock_fn=clock_a,
                stderr_stream=io.StringIO(),
            )
    assert exc_a.value.error_class == ErrorClass.WAIT_TIMEOUT
    assert exc_a.value.exit_code == ExitCode.WAIT_TIMEOUT
    assert new_calls_a == 0
    assert clock_a() == pytest.approx(5.0)  # Bounded by max_wait_s=5.0, NOT default lock timeout!

    # Subcase B: Lock is released right as clock reaches max_wait_s (post-lock deadline re-check blocks `colab new`).
    clock_b = FakeClock()
    new_calls_b = 0
    holder = account_file_lock(lock_file, timeout_s=1.0, clock_fn=clock_b, sleep_fn=clock_b.sleep)
    holder.__enter__()
    holder_released = False

    def sleep_and_release_at_deadline(seconds: float) -> None:
        nonlocal holder_released
        # Jump directly past max_wait_s=5.0 and release lock so account_file_lock succeeds on next attempt!
        clock_b.now = 5.5
        if not holder_released:
            holder.__exit__(None, None, None)
            holder_released = True

    def fake_run_b(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_calls_b
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(0), "", 0.1, 1)
        if args[0] == "new":
            new_calls_b += 1
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    try:
        with pytest.raises(OperatorError) as exc_b:
            acquire_session(
                session="mlr-lock-post-deadline",
                priority="H100",
                max_wait_s=5.0,
                poll_s=60.0,
                account_lock=lock_file,
                account_lock_timeout_s=DEFAULT_ACCOUNT_LOCK_TIMEOUT_S,
                run_fn=fake_run_b,
                sleep_fn=sleep_and_release_at_deadline,
                clock_fn=clock_b,
                stderr_stream=io.StringIO(),
            )
    finally:
        if not holder_released:
            holder.__exit__(None, None, None)

    assert exc_b.value.error_class == ErrorClass.WAIT_TIMEOUT
    assert exc_b.value.exit_code == ExitCode.WAIT_TIMEOUT
    assert "before `colab new`" in exc_b.value.message
    assert new_calls_b == 0  # Deadline re-check after acquiring lock prevented creating a VM!
    # Verify lock was cleanly released before raising WAIT_TIMEOUT.
    probe_clock = FakeClock()
    with account_file_lock(lock_file, timeout_s=0.0, clock_fn=probe_clock, sleep_fn=probe_clock.sleep):
        pass


def test_acquire_post_lock_rechecks_delayed_orphan_from_prior_503(tmp_path: Path) -> None:
    """Round 3 Blocking #1: If a delayed orphan from a prior 503 becomes visible while waiting for
    account_lock, post-lock recheck must abort with ORPHAN_SUSPECTED before issuing a second `new`.
    """
    lock_file = tmp_path / "account.lock"
    clock = FakeClock()
    holder = None
    orphan_visible = False
    new_calls = 0

    def sleep_fn(seconds: float) -> None:
        nonlocal holder, orphan_visible
        clock.sleep(seconds)
        if seconds == 10.0:
            holder = account_file_lock(
                lock_file, timeout_s=1.0, clock_fn=clock, sleep_fn=clock.sleep
            )
            holder.__enter__()
        elif holder is not None and clock() >= 12.0:
            orphan_visible = True
            holder.__exit__(None, None, None)
            holder = None

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal new_calls
        if args[0] == "sessions":
            out = (
                "[?] m-s-delayed-lock | Hardware: H100 | Shape: Standard | Variant: GPU\n"
                if orphan_visible
                else "No active sessions found on server.\n"
            )
            return ColabResult(args, 0, out, "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(1 if orphan_visible else 0), "", 0.1, 1)
        if args[0] == "new":
            new_calls += 1
            if new_calls == 1:
                raise OperatorError(
                    ErrorClass.TRANSIENT,
                    "HTTP 503",
                    retryable=True,
                    exit_code=ExitCode.TRANSIENT,
                )
            return ColabResult(args, 0, "Created\n", "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    try:
        with pytest.raises(OperatorError) as exc_info:
            acquire_session(
                session="mlr-post-lock-orphan",
                priority="H100",
                max_wait_s=100.0,
                poll_s=10.0,
                account_lock=lock_file,
                run_fn=fake_run,
                sleep_fn=sleep_fn,
                clock_fn=clock,
                stderr_stream=io.StringIO(),
            )
    finally:
        if holder is not None:
            holder.__exit__(None, None, None)

    assert exc_info.value.error_class == ErrorClass.TRANSIENT
    assert exc_info.value.exit_code == ExitCode.TRANSIENT
    assert exc_info.value.retryable is False
    assert exc_info.value.details["orphan_suspected"] is True
    assert new_calls == 1


def test_account_lock_timeout_single_source_env_precedence_and_validation(tmp_path: Path) -> None:
    """Medium #5: Single source of truth for DEFAULT_ACCOUNT_LOCK_TIMEOUT_S, env/CLI precedence, and validation."""
    assert acquire_mod.DEFAULT_ACCOUNT_LOCK_TIMEOUT_S is ownership_mod.DEFAULT_ACCOUNT_LOCK_TIMEOUT_S
    assert DEFAULT_ACCOUNT_LOCK_TIMEOUT_S == NEW_SESSION_TIMEOUT_S + 30.0

    # Precedence: explicit arg > COLAB_OPERATOR_ACCOUNT_LOCK_TIMEOUT > default
    assert resolve_account_lock_timeout_s(None, env={}) == DEFAULT_ACCOUNT_LOCK_TIMEOUT_S
    assert resolve_account_lock_timeout_s(None, env={ACCOUNT_LOCK_TIMEOUT_ENV: "2m"}) == 120.0
    assert resolve_account_lock_timeout_s("45s", env={ACCOUNT_LOCK_TIMEOUT_ENV: "2m"}) == 45.0
    assert resolve_account_lock_timeout_s(0.0, env={ACCOUNT_LOCK_TIMEOUT_ENV: "2m"}) == 0.0
    assert resolve_account_lock_timeout_s("0s", env={}) == 0.0

    # Invalid negative / malformed values raise USAGE (exit 2).
    for bad in ("-5s", "", "bad", -1.0, float("nan"), float("inf")):
        with pytest.raises(OperatorError) as bad_exc:
            resolve_account_lock_timeout_s(bad, env={})
        assert bad_exc.value.error_class == ErrorClass.USAGE
        assert bad_exc.value.exit_code == ExitCode.USAGE

    with pytest.raises(OperatorError) as bad_env_exc:
        resolve_account_lock_timeout_s(None, env={ACCOUNT_LOCK_TIMEOUT_ENV: "-10s"})
    assert bad_env_exc.value.error_class == ErrorClass.USAGE
    assert bad_env_exc.value.exit_code == ExitCode.USAGE

    # End-to-end acquire_session honors COLAB_OPERATOR_ACCOUNT_LOCK_TIMEOUT when lock is contended.
    lock_file = tmp_path / "contended.lock"
    clock = FakeClock()

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(0), "", 0.1, 1)
        raise AssertionError(f"Should not call {args} while account lock is contended")

    with account_file_lock(lock_file, timeout_s=1.0, clock_fn=clock, sleep_fn=clock.sleep):
        with pytest.raises(OperatorError) as env_timeout_exc:
            acquire_session(
                session="mlr-env-lock-timeout",
                priority="H100",
                max_wait_s=100.0,
                poll_s=10.0,
                account_lock=lock_file,
                env={ACCOUNT_LOCK_TIMEOUT_ENV: "2s"},
                run_fn=fake_run,
                sleep_fn=clock.sleep,
                clock_fn=clock,
                stderr_stream=io.StringIO(),
            )
    assert env_timeout_exc.value.error_class == ErrorClass.TRANSIENT
    assert env_timeout_exc.value.details["account_lock_timeout"] is True
    assert clock() == pytest.approx(2.0)

    # Explicit account_lock_timeout_s overrides COLAB_OPERATOR_ACCOUNT_LOCK_TIMEOUT.
    clock_override = FakeClock()
    with account_file_lock(lock_file, timeout_s=1.0, clock_fn=clock_override, sleep_fn=clock_override.sleep):
        with pytest.raises(OperatorError) as cli_timeout_exc:
            acquire_session(
                session="mlr-cli-lock-timeout",
                priority="H100",
                max_wait_s=100.0,
                poll_s=10.0,
                account_lock=lock_file,
                account_lock_timeout_s="1s",
                env={ACCOUNT_LOCK_TIMEOUT_ENV: "20s"},
                run_fn=fake_run,
                sleep_fn=clock_override.sleep,
                clock_fn=clock_override,
                stderr_stream=io.StringIO(),
            )
    assert cli_timeout_exc.value.error_class == ErrorClass.TRANSIENT
    assert cli_timeout_exc.value.details["account_lock_timeout"] is True
    assert clock_override() == pytest.approx(1.0)


def test_acquire_env_isolation_clears_host_account_lock_and_advancing_clock_bounds_contention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Medium #6: Autouse isolation clears host COLAB_OPERATOR_* env vars; held env lock never hangs with FakeClock."""
    for env_key in (
        ACCOUNT_LOCK_ENV,
        ACCOUNT_LOCK_TIMEOUT_ENV,
        SIBLING_CONFIGS_ENV,
        SIBLING_CONFIG_DIR_ENV,
    ):
        assert env_key not in os.environ

    # Even if a test explicitly injects a held COLAB_OPERATOR_ACCOUNT_LOCK into os.environ,
    # passing an advancing FakeClock bounds contention cleanly without hanging.
    held_lock = tmp_path / "host_held.lock"
    clock = FakeClock()
    monkeypatch.setenv(ACCOUNT_LOCK_ENV, str(held_lock))
    monkeypatch.setenv(ACCOUNT_LOCK_TIMEOUT_ENV, "1s")

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "sessions":
            return ColabResult(args, 0, "No active sessions found on server.\n", "", 0.1, 1)
        if args[0] == "usage":
            return ColabResult(args, 0, _usage_text(0), "", 0.1, 1)
        raise AssertionError(f"Unexpected args: {args}")

    with account_file_lock(held_lock, timeout_s=1.0, clock_fn=clock, sleep_fn=clock.sleep):
        with pytest.raises(OperatorError) as exc_info:
            acquire_session(
                session="mlr-host-env-lock",
                priority="H100",
                max_wait_s=60.0,
                run_fn=fake_run,
                sleep_fn=clock.sleep,
                clock_fn=clock,
                stderr_stream=io.StringIO(),
            )
    assert exc_info.value.details["account_lock_timeout"] is True
    assert clock() == pytest.approx(1.0)

