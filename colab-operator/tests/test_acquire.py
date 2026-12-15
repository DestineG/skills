"""Tests for priority GPU/CPU acquisition (Acceptance O3, Decision D1, Audit O-4)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from colab_operator.acquire import (
    COLAB_REQUEST_TIMEOUT_ENV,
    NEW_SESSION_TIMEOUT_S,
    acquire_session,
    parse_priority_list,
    parse_unlock_map,
    verify_gpu_name,
)
from colab_operator.colab import ColabResult
from colab_operator.errors import ErrorClass, ExitCode, OperatorError

FIXTURES = Path(__file__).parent / "fixtures"
USAGE_ZERO = (FIXTURES / "usage_zero_rate.txt").read_text(encoding="utf-8")
USAGE_ACTIVE = (FIXTURES / "usage_normal.txt").read_text(encoding="utf-8")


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

    res = acquire_session(
        session="mlr-t4-conc",
        priority="T4",
        max_rate=3.0,
        run_fn=fake_run,
        sleep_fn=lambda _: None,
        clock_fn=lambda: 0.0,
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
