"""Step A (smart retry, local/VM smoke) + `wait-event` listener tests."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from colab_ml_runner.cli import app
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.failure_policy import (
    append_failure,
    build_failure_record,
    classify_failure,
    compute_signature,
    extract_exception_line,
    should_retry_failed_step,
)
from colab_ml_runner.plan import parse_plan_dict
from colab_ml_runner.smoke import default_local_runner, run_local_smoke
from colab_ml_runner.stages import RunOrchestrator
from colab_ml_runner.state import RunState, StateStore
from colab_ml_runner.wait_event import (
    DEFAULT_UNTIL,
    active_listeners,
    listener_alive,
    listener_dir,
    parse_until,
    wait_for_state,
    write_listener_heartbeat,
)

from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator, _make_clock

CKPT_TB = (
    "Traceback (most recent call last):\n"
    '  File "/content/mlr/code/train/train_precip.py", line 88, in <module>\n'
    "    model.load_state_dict(sd)\n"
    "RuntimeError: Error(s) in loading state_dict for OmniPolar: Missing key(s) in state_dict: \"head.w\" at 0x7f3a2b\n"
    "[mlr_step] exit_code=1\n"
)


def _rec(attempt: int, *, exit_code: int | None = 1, tail: str = CKPT_TB, duration: float | None = 5.0) -> dict:
    return build_failure_record(attempt=attempt, exit_code=exit_code, tail=tail, duration_s=duration, at="t")


# ---------------------------------------------------------------- failure policy


def test_exception_line_and_signature_are_stable_across_volatile_tokens() -> None:
    assert extract_exception_line(CKPT_TB).startswith("RuntimeError: Error(s) in loading state_dict")
    sig1, strong1, _ = compute_signature(1, CKPT_TB)
    sig2, strong2, _ = compute_signature(1, CKPT_TB.replace("0x7f3a2b", "0x55aa00"))
    assert strong1 and strong2 and sig1 == sig2 and sig1.startswith("exc:")
    weak, strong, exc = compute_signature(2, "epoch 3 loss=0.1\nkilled\n")
    assert weak == "rc=2" and not strong and exc is None


@pytest.mark.parametrize(
    "exit_code,tail,error,expected",
    [
        (75, "", None, True),
        (-1, "", None, True),
        (137, "", None, True),
        (None, "", None, True),
        (1, "", "Job 'x-a1' went missing on VM", True),
        (1, "RuntimeError: NCCL error in: ProcessGroupNCCL.cpp unhandled system error", None, True),
        (1, "requests.exceptions.ConnectionError: ('Connection aborted.', ConnectionResetError(104))", None, True),
        (1, "OSError: [Errno 5] Input/output error: '/content/drive/x'", None, True),
        (1, CKPT_TB, None, False),
        (1, "KeyError: 'head.weight'", None, False),
    ],
)
def test_classify_failure(exit_code: Any, tail: str, error: Any, expected: bool) -> None:
    assert classify_failure(exit_code, tail, error=error)[0] is expected


def test_user_transient_pattern() -> None:
    assert classify_failure(1, "MyFlakyStorageError: retry me", extra_transient_patterns=[r"MyFlakyStorage"])[0]


def test_smart_policy_stops_on_identical_strong_signature() -> None:
    st: dict[str, Any] = {}
    append_failure(st, _rec(1))
    ok, reason = should_retry_failed_step(st)
    assert ok and "first" in reason
    append_failure(st, _rec(2, duration=4000.0))  # strong signature: duration irrelevant
    ok, reason = should_retry_failed_step(st)
    assert not ok and "deterministic" in reason


def test_smart_policy_retries_when_signature_changes_or_transient() -> None:
    st: dict[str, Any] = {}
    append_failure(st, _rec(1))
    append_failure(st, _rec(2, tail="KeyError: 'other'"))
    assert should_retry_failed_step(st)[0]
    append_failure(st, _rec(3, exit_code=137, tail=""))
    assert should_retry_failed_step(st)[0]
    # transient in between resets the comparison
    append_failure(st, _rec(4))
    assert should_retry_failed_step(st)[0]


def test_smart_policy_weak_signature_uses_fast_fail_window() -> None:
    quick: dict[str, Any] = {}
    append_failure(quick, _rec(1, exit_code=3, tail="no traceback here", duration=4.0))
    append_failure(quick, _rec(2, exit_code=3, tail="still none", duration=5.0))
    ok, reason = should_retry_failed_step(quick, fast_fail_window_s=60)
    assert not ok and "fast-fail" in reason
    slow: dict[str, Any] = {}
    append_failure(slow, _rec(1, exit_code=3, tail="", duration=900.0))
    append_failure(slow, _rec(2, exit_code=3, tail="", duration=5.0))
    assert should_retry_failed_step(slow, fast_fail_window_s=60)[0]
    unknown: dict[str, Any] = {}
    append_failure(unknown, _rec(1, exit_code=3, tail="", duration=None))
    append_failure(unknown, _rec(2, exit_code=3, tail="", duration=None))
    assert should_retry_failed_step(unknown)[0]


def test_always_policy_and_missing_history_keep_legacy_behaviour() -> None:
    st: dict[str, Any] = {}
    append_failure(st, _rec(1))
    append_failure(st, _rec(2))
    assert should_retry_failed_step(st, policy="always")[0]
    assert should_retry_failed_step({})[0]


def test_failure_history_is_capped() -> None:
    st: dict[str, Any] = {}
    for i in range(25):
        append_failure(st, _rec(i))
    assert len(st["failures"]) == 10 and st["failures"][-1]["attempt"] == 24


# ---------------------------------------------------------------- plan parsing

BASE_PLAN: dict[str, Any] = {
    "task": "stepa-exp",
    "gpu_priority": ["A100"],
    "cu_budget": 50.0,
    "max_gpu_hours": 4.0,
    "inputs": [
        {"alias": "ckpts", "kind": "artifact", "id": "ck", "drive_path": "ckpt/prev"},
        {"alias": "big", "kind": "dataset", "id": "bg", "drive_path": "cache/datasets/big"},
    ],
    "steps": [
        {
            "id": "train",
            "kind": "train",
            "io": "overlap",
            "cmd": "python train.py --init $MLR_INPUT_ckpts/best.pt",
            "inputs": ["ckpts", "big"],
            "max_retries": 3,
        }
    ],
}


def _plan(**extra: Any):
    d = json.loads(json.dumps(BASE_PLAN))
    d.update(extra)
    return parse_plan_dict(d)


def test_plan_parses_smoke_and_retry_tables() -> None:
    p = _plan(
        smoke={
            "local_cmd": "uv run python scripts/smoke.py",
            "vm_cmd": "python scripts/smoke.py --init $MLR_INPUT_ckpts/best.pt",
            "vm_inputs": ["ckpts"],
            "vm_timeout_min": 5,
        },
        retry={"policy": "smart", "fast_fail_window_s": 90, "transient_patterns": ["Flaky"]},
    )
    assert p.smoke is not None and p.smoke.vm_inputs == ("ckpts",) and p.smoke.vm_timeout_min == 5.0
    assert p.retry.fast_fail_window_s == 90.0 and p.retry.transient_patterns == ("Flaky",)
    d = p.to_dict()
    assert d["smoke"]["vm_inputs"] == ["ckpts"] and d["retry"]["policy"] == "smart"
    # defaults: no smoke, smart retry, to_dict unchanged for legacy plans
    legacy = _plan()
    assert legacy.smoke is None and legacy.retry.policy == "smart"
    assert "smoke" not in legacy.to_dict() and "retry" not in legacy.to_dict()


@pytest.mark.parametrize(
    "extra",
    [
        {"smoke": {"vm_cmd": "x", "vm_inputs": ["nope"]}},
        {"smoke": {"vm_inputs": ["ckpts"]}},
        {"retry": {"policy": "never"}},
        {"retry": {"transient_patterns": ["(unclosed"]}},
        {"smoke": {"local_cmd": "x", "bogus": 1}},
    ],
)
def test_plan_rejects_invalid_smoke_or_retry(extra: dict[str, Any]) -> None:
    with pytest.raises(RunnerError) as ei:
        _plan(**extra)
    assert ei.value.error_class == ErrorClass.USAGE


# ---------------------------------------------------------------- local smoke


def test_run_local_smoke_success_and_failure_with_fake_runner(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def ok_runner(cmd: str, *, cwd: Path, env: dict, timeout_s: float):
        seen.update(cmd=cmd, cwd=cwd, smoke=env.get("MLR_SMOKE"), timeout=timeout_s)
        return 0, "smoke ok\n", False

    res = run_local_smoke("echo hi", cwd=tmp_path, timeout_min=2, runner=ok_runner)
    assert res["exit_code"] == 0 and seen["smoke"] == "1" and seen["timeout"] == 120.0

    def bad_runner(cmd: str, **_: Any):
        return 1, CKPT_TB, False

    with pytest.raises(RunnerError) as ei:
        run_local_smoke("x", cwd=tmp_path, timeout_min=1, runner=bad_runner)
    assert ei.value.error_class == ErrorClass.GUARDRAIL and not ei.value.retryable
    assert ei.value.details["signature"].startswith("exc:")
    assert "loading state_dict" in ei.value.message

    def slow_runner(cmd: str, **_: Any):
        return None, "partial", True

    with pytest.raises(RunnerError) as ei2:
        run_local_smoke("x", cwd=tmp_path, timeout_min=1, runner=slow_runner)
    assert ei2.value.details["timed_out"] is True


def test_default_local_runner_real_process_rc_and_timeout(tmp_path: Path) -> None:
    py = f'"{sys.executable}"'
    rc, out, timed_out = default_local_runner(
        f"{py} -c \"import os,sys; print(os.environ['MLR_SMOKE']); sys.exit(3)\"",
        cwd=tmp_path,
        env={**os.environ, "MLR_SMOKE": "1"},
        timeout_s=60,
    )
    assert rc == 3 and "1" in out and not timed_out
    t0 = time.monotonic()
    rc2, _, timed_out2 = default_local_runner(
        f"{py} -c \"import time; time.sleep(30)\"", cwd=tmp_path, env=dict(os.environ), timeout_s=1.5
    )
    assert timed_out2 and rc2 is None and time.monotonic() - t0 < 25


# ---------------------------------------------------------------- orchestrator integration


class SmokeOperator(RichFakeOperator):
    def __init__(self, *, smoke_rc: int = 0, events: list | None = None, **kw: Any) -> None:
        super().__init__(**kw)
        self.smoke_rc = smoke_rc
        self.events = events if events is not None else []

    def job_launch(self, **kwargs: Any) -> dict[str, Any]:
        self.events.append(("launch", kwargs["job"]))
        return super().job_launch(**kwargs)

    def job_wait(self, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("job") == "mlr-smoke":
            return {"state": "exited", "exit_code": self.smoke_rc, "log_tail": CKPT_TB if self.smoke_rc else "ok"}
        return super().job_wait(**kwargs)


class OrderedBridge(RichFakeBridge):
    def __init__(self, *, events: list, **kw: Any) -> None:
        super().__init__(**kw)
        self.events = events

    def pull(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.events.append(("pull", kwargs.get("dest_vm")))
        return super().pull(session, **kwargs)


def _orch(tmp_path: Path, op: Any, bridge: Any, **kw: Any) -> RunOrchestrator:
    clock, sleep = _make_clock()
    return RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
        **kw,
    )


DRIVE = {"ckpt/prev": "x", "cache/datasets/big": "y"}


def _load_state(tmp_path: Path) -> StateStore:
    return StateStore.load(tmp_path / "runs" / "stepa-exp-aabbccddeeff" / "run_state.json")


def test_deterministic_step_failure_stops_after_two_attempts(tmp_path: Path) -> None:
    fail = {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB}
    op = RichFakeOperator(progress_script=[dict(fail) for _ in range(4)])
    orch = _orch(tmp_path, op, RichFakeBridge(existing_files=dict(DRIVE)))
    try:
        res = orch.run(_plan())
        final_state = res["state"]
    except RunnerError:
        final_state = _load_state(tmp_path).state.value
    assert final_state == "FAILED"
    step_jobs = [j for j in op.launched_jobs if str(j["job"]).startswith("train-a")]
    assert len(step_jobs) == 2, step_jobs  # max_retries=3 would have allowed 4
    st = _load_state(tmp_path).data["steps"]["train"]
    assert st["fast_fail"]["reason"].startswith("deterministic failure")
    assert [f["signature"] for f in st["failures"]][0] == st["failures"][1]["signature"]
    assert op.stopped_sessions  # GPU released


def test_legacy_always_policy_uses_all_retries(tmp_path: Path) -> None:
    fail = {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB}
    op = RichFakeOperator(progress_script=[dict(fail) for _ in range(4)])
    orch = _orch(tmp_path, op, RichFakeBridge(existing_files=dict(DRIVE)))
    try:
        orch.run(_plan(retry={"policy": "always"}))
    except RunnerError:
        pass
    assert len([j for j in op.launched_jobs if str(j["job"]).startswith("train-a")]) == 4


def test_transient_failures_keep_retrying(tmp_path: Path) -> None:
    nccl = {"state": "exited", "exit_code": 1, "log_tail": "RuntimeError: NCCL error: unhandled system error"}
    op = RichFakeOperator(progress_script=[dict(nccl), dict(nccl), {"state": "exited", "exit_code": 0}])
    orch = _orch(tmp_path, op, RichFakeBridge(existing_files=dict(DRIVE)))
    res = orch.run(_plan())
    assert res["state"] == "DONE"
    assert len([j for j in op.launched_jobs if str(j["job"]).startswith("train-a")]) == 3


def test_vm_smoke_runs_before_large_inputs_and_passes(tmp_path: Path) -> None:
    events: list = []
    op = SmokeOperator(events=events)
    bridge = OrderedBridge(events=events, existing_files=dict(DRIVE))
    plan = _plan(smoke={"vm_cmd": "python smoke.py --init $MLR_INPUT_ckpts/best.pt", "vm_inputs": ["ckpts"]})
    res = _orch(tmp_path, op, bridge).run(plan)
    assert res["state"] == "DONE"
    order = [e for e in events if e[0] in ("pull", "launch") and (e[1] or "").find("code_snapshot") < 0]
    i_ck = order.index(("pull", "/content/mlr/inputs/ckpts"))
    i_smoke = order.index(("launch", "mlr-smoke"))
    i_big = order.index(("pull", "/content/mlr/inputs/big"))
    assert i_ck < i_smoke < i_big
    smoke_job = next(j for j in op.launched_jobs if j["job"] == "mlr-smoke")
    assert smoke_job["env"]["MLR_INPUT_ckpts"] == "/content/mlr/inputs/ckpts"
    assert smoke_job["env"]["MLR_SMOKE"] == "1"
    assert _load_state(tmp_path).data["smoke"]["vm"]["ok"] is True


def test_vm_smoke_failure_aborts_before_large_pull_and_tears_down(tmp_path: Path) -> None:
    events: list = []
    op = SmokeOperator(smoke_rc=1, events=events)
    bridge = OrderedBridge(events=events, existing_files=dict(DRIVE))
    plan = _plan(smoke={"vm_cmd": "python smoke.py", "vm_inputs": ["ckpts"]})
    with pytest.raises(RunnerError) as ei:
        _orch(tmp_path, op, bridge).run(plan)
    assert ei.value.error_class == ErrorClass.GUARDRAIL
    assert ("pull", "/content/mlr/inputs/big") not in events
    assert not [j for j in op.launched_jobs if str(j["job"]).startswith("train-a")]
    assert op.stopped_sessions  # 5-layer teardown still released the GPU
    st = _load_state(tmp_path)
    assert st.state == RunState.FAILED
    assert st.data["smoke"]["vm"]["ok"] is False


def test_local_smoke_failure_blocks_before_any_acquire(tmp_path: Path) -> None:
    calls: list = []

    def bad_runner(cmd: str, **kw: Any):
        calls.append((cmd, kw["cwd"]))
        return 1, "Traceback\nKeyError: 'head.w'\n", False

    op = RichFakeOperator()
    orch = _orch(tmp_path, op, RichFakeBridge(existing_files=dict(DRIVE)), local_smoke_runner=bad_runner)
    with pytest.raises(RunnerError) as ei:
        orch.run(_plan(smoke={"local_cmd": "uv run python scripts/smoke.py"}))
    assert ei.value.error_class == ErrorClass.GUARDRAIL and calls
    assert op.acquire_calls == []
    st = _load_state(tmp_path)
    assert st.state == RunState.FAILED and st.data["smoke"]["local"]["ok"] is False


def test_local_smoke_runs_in_dry_run_and_can_be_skipped(tmp_path: Path) -> None:
    calls: list = []

    def ok_runner(cmd: str, **kw: Any):
        calls.append(cmd)
        return 0, "ok", False

    plan = _plan(smoke={"local_cmd": "uv run python scripts/smoke.py"})
    res = _orch(tmp_path / "a", RichFakeOperator(), RichFakeBridge(existing_files=dict(DRIVE)), local_smoke_runner=ok_runner).run(
        plan, dry_run=True
    )
    assert res["dry_run"] is True and calls == ["uv run python scripts/smoke.py"]
    calls.clear()
    _orch(tmp_path / "b", RichFakeOperator(), RichFakeBridge(existing_files=dict(DRIVE)), local_smoke_runner=ok_runner).run(
        plan, dry_run=True, skip_local_smoke=True
    )
    assert calls == []


# ---------------------------------------------------------------- wait-event


def _write_state(path: Path, state: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"state": state, "current": {"active_step": "train", "session": "mlr-x"}}), "utf-8")
    os.replace(tmp, path)


class FakeTime:
    def __init__(self) -> None:
        self.t = 0.0
        self.hooks: dict[float, Any] = {}

    def clock(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s
        for at in sorted(list(self.hooks)):
            if self.t >= at:
                self.hooks.pop(at)()


def test_parse_until_validation() -> None:
    assert parse_until(None) == DEFAULT_UNTIL
    assert parse_until("holding, done ,DONE") == ("HOLDING", "DONE")
    with pytest.raises(RunnerError) as ei:
        parse_until("HOLDIN")
    assert ei.value.error_class == ErrorClass.USAGE


def test_wait_for_state_wakes_on_target_and_cleans_heartbeat(tmp_path: Path) -> None:
    sp = tmp_path / "runs" / "rk" / "run_state.json"
    _write_state(sp, "RUNNING")
    ft = FakeTime()
    seen_alive: list[bool] = []
    ft.hooks[4.0] = lambda: seen_alive.append(listener_alive(tmp_path, "rk"))
    ft.hooks[6.0] = lambda: _write_state(sp, "HOLDING")
    res = wait_for_state(
        sp, run_key="rk", state_root=tmp_path, until=("HOLDING",), poll_s=2.0, clock_fn=ft.clock, sleep_fn=ft.sleep
    )
    assert res["matched"] and res["state"] == "HOLDING" and res["active_step"] == "train"
    assert seen_alive == [True]
    assert not list(listener_dir(tmp_path, "rk").glob("wait_event.*.json"))  # heartbeat removed on exit


def test_wait_for_state_terminal_unmatched_and_timeout_and_not_found(tmp_path: Path) -> None:
    sp = tmp_path / "runs" / "rk" / "run_state.json"
    _write_state(sp, "FAILED")
    res = wait_for_state(sp, run_key="rk", state_root=tmp_path, until=("HOLDING",), sleep_fn=lambda s: None)
    assert res["terminal"] and not res["matched"] and res["state"] == "FAILED"

    _write_state(sp, "RUNNING")
    ft = FakeTime()
    with pytest.raises(RunnerError) as ei:
        wait_for_state(sp, run_key="rk", state_root=tmp_path, timeout_s=10, clock_fn=ft.clock, sleep_fn=ft.sleep)
    assert ei.value.error_class == ErrorClass.WAIT_TIMEOUT and ei.value.exit_code == ExitCode.WAIT_TIMEOUT

    ft2 = FakeTime()
    with pytest.raises(RunnerError) as ei2:
        wait_for_state(
            tmp_path / "runs" / "missing" / "run_state.json",
            run_key="missing",
            state_root=tmp_path,
            appear_timeout_s=5,
            clock_fn=ft2.clock,
            sleep_fn=ft2.sleep,
        )
    assert ei2.value.error_class == ErrorClass.NOT_FOUND


def test_wait_for_state_require_change_ignores_stale_terminal(tmp_path: Path) -> None:
    sp = tmp_path / "runs" / "rk" / "run_state.json"
    _write_state(sp, "FAILED")  # stale terminal state from the previous run of this run_key
    ft = FakeTime()
    ft.hooks[4.0] = lambda: _write_state(sp, "PREFLIGHT")
    ft.hooks[8.0] = lambda: _write_state(sp, "FAILED")
    res = wait_for_state(
        sp, run_key="rk", state_root=tmp_path, require_change=True, poll_s=2.0, clock_fn=ft.clock, sleep_fn=ft.sleep
    )
    assert res["state"] == "FAILED" and res["waited_s"] >= 8.0


def test_listener_alive_requires_fresh_heartbeat_and_live_pid(tmp_path: Path) -> None:
    write_listener_heartbeat(tmp_path, "rk", pid=os.getpid(), until=("HOLDING",), started_at="t", wall_fn=lambda: 1000.0)
    assert listener_alive(tmp_path, "rk", wall_fn=lambda: 1010.0)
    assert not listener_alive(tmp_path, "rk", wall_fn=lambda: 1016.0)  # stale (>15 s)
    assert not listener_alive(tmp_path, "rk", wall_fn=lambda: 1010.0, pid_alive=lambda pid: False)
    assert not listener_alive(tmp_path, "other")
    assert active_listeners(tmp_path, "rk", wall_fn=lambda: 1001.0)[0]["until"] == ["HOLDING"]


def test_cli_wait_event_json(tmp_path: Path) -> None:
    sp = tmp_path / "runs" / "rk-cli" / "run_state.json"
    _write_state(sp, "DONE")
    runner = CliRunner()
    res = runner.invoke(app, ["wait-event", "rk-cli", "--state-dir", str(tmp_path), "--json", "--poll", "0.2s"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output.strip().splitlines()[-1])
    assert payload["ok"] and payload["data"]["state"] == "DONE" and payload["data"]["matched"]

    res2 = runner.invoke(app, ["wait-event", "rk-cli", "--until", "BOGUS", "--state-dir", str(tmp_path)])
    assert res2.exit_code == int(ExitCode.USAGE)
    res3 = runner.invoke(
        app,
        ["wait-event", "--state-dir", str(tmp_path)],
    )
    assert res3.exit_code == int(ExitCode.USAGE)
