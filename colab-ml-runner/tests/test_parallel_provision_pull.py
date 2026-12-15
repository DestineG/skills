"""Tests for bounded parallel PROVISIONING input pulls and pull_workers configuration."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from colab_ml_runner.adapters.bridge import BridgeAdapter
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.observability import RunObserver, infer_tool_and_op, observer_scope
from colab_ml_runner.plan import (
    DEFAULT_MAX_PARALLEL_INPUTS,
    DEFAULT_PULL_WORKERS,
    ExperimentPlan,
    parse_plan_dict,
)
from colab_ml_runner.stages import RunOrchestrator, _aggregate_pull_errors, _classify_bg_pull_failure
from colab_ml_runner.state import RunState, StateStore

from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator
from test_step_a_smoke_retry_wait_event import SmokeOperator


def _make_clock(start: float = 1000.0):
    now = [start]

    def clock() -> float:
        return now[0]

    def sleep(dt: float) -> None:
        now[0] += max(0.0, float(dt))

    return clock, sleep


def _orch(tmp_path: Path, op: Any, bridge: Any, **kw: Any) -> RunOrchestrator:
    clock, sleep = _make_clock()
    defaults: dict[str, Any] = {
        "poll_interval_s": 0.0,
        "settle_poll_s": 0.0,
        "settle_min_stable_s": 0.0,
        "settle_max_wait_s": 0.0,
        "sleep_fn": sleep,
        "clock_fn": clock,
    }
    defaults.update(kw)
    return RunOrchestrator(
        operator=op,
        bridge=bridge,
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        **defaults,
    )


def _base_plan_dict(
    *,
    inputs: list[dict[str, Any]],
    max_parallel_inputs: int | None = None,
    pull_workers: int | None = None,
    smoke: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "task": "par-pull",
        "gpu_priority": ["H100"],
        "cu_budget": 50.0,
        "max_gpu_hours": 4.0,
        "inputs": inputs,
        "steps": [
            {
                "id": "train",
                "kind": "train",
                "io": "overlap",
                "resumable": True,
                "cmd": "python train.py",
            }
        ],
    }
    if max_parallel_inputs is not None:
        d["max_parallel_inputs"] = max_parallel_inputs
    if pull_workers is not None:
        d["pull_workers"] = pull_workers
    if smoke is not None:
        d["smoke"] = smoke
    return d


class ParallelBgFakeBridge(RichFakeBridge):
    """Stateful fake bridge simulating real VM-side `pull --background` + `jobs_list` + `jobs_stop`."""

    def __init__(
        self,
        *,
        existing_files: dict[str, str],
        sizes_by_path: dict[str, int] | None = None,
        polls_needed_by_alias: dict[str, int] | None = None,
        outcomes_by_alias: dict[str, list[dict[str, Any]]] | None = None,
        on_jobs_list: Any = None,
    ) -> None:
        super().__init__(existing_files=existing_files)
        self.sizes_by_path = dict(sizes_by_path or {})
        self.polls_needed_by_alias = dict(polls_needed_by_alias or {})
        # Map alias -> list of attempt outcomes: {"state": "done"|"failed"|..., "exit_code": ..., "log_tail": ..., "polls": N}
        self.outcomes_by_alias = {k: list(v) for k, v in (outcomes_by_alias or {}).items()}
        self.on_jobs_list = on_jobs_list

        self.bg_jobs: dict[str, dict[str, Any]] = {}
        self.launch_order: list[str] = []
        self.pull_kwargs_history: list[dict[str, Any]] = []
        self.active_counts_history: list[int] = []
        self.max_concurrent_running: int = 0
        self.attempts_by_alias: dict[str, int] = {}
        self.stopped_tags: list[str] = []
        self.events: list[tuple[str, Any]] = []
        self.jobs_list_calls: int = 0

    def drive_exists(self, remote_drive_rel: str) -> dict[str, Any]:
        exists = remote_drive_rel in self.drive_files
        size = self.sizes_by_path.get(remote_drive_rel, 100) if exists else 0
        return {"exists": exists, "size": size}

    def pull(self, session: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("pull", kwargs))
        self.pull_kwargs_history.append(dict(kwargs))
        dest_vm = str(kwargs.get("dest_vm") or "")
        self.events.append(("pull", dest_vm, bool(kwargs.get("background"))))

        if kwargs.get("background") is True:
            tag = str(kwargs["tag"])
            alias = dest_vm.rsplit("/", 1)[-1]
            self.launch_order.append(alias)
            att = self.attempts_by_alias.get(alias, 0) + 1
            self.attempts_by_alias[alias] = att

            plan_list = self.outcomes_by_alias.get(alias)
            if plan_list:
                cfg = plan_list[min(att - 1, len(plan_list) - 1)]
            else:
                cfg = {
                    "state": "done",
                    "exit_code": 0,
                    "log_tail": "",
                    "polls": self.polls_needed_by_alias.get(alias, 2),
                }

            self.bg_jobs[tag] = {
                "tag": tag,
                "alias": alias,
                "kind": "pull",
                "state": "running",
                "polls_left": int(cfg.get("polls", 1)),
                "terminal_state": str(cfg.get("state", "done")),
                "terminal_rc": cfg.get("exit_code", 0),
                "terminal_tail": str(cfg.get("log_tail", "")),
                "never_finish": bool(cfg.get("never_finish", False)),
            }
            running_now = sum(1 for j in self.bg_jobs.values() if j["state"] == "running")
            self.active_counts_history.append(running_now)
            self.max_concurrent_running = max(self.max_concurrent_running, running_now)
            return {
                "session": session,
                "source": kwargs.get("src_drive_rel"),
                "dest": dest_vm,
                "op": "copy",
                "background": True,
                "tag": tag,
                "pgid": 1000 + len(self.launch_order),
                "log": f"/tmp/cdb/jobs/{tag}/log",
            }
        return {"ok": True}

    def jobs_list(self, session: str) -> dict[str, Any]:
        self.jobs_list_calls += 1
        if self.on_jobs_list is not None:
            self.on_jobs_list(self.jobs_list_calls, self)

        out: list[dict[str, Any]] = []
        for tag, j in self.bg_jobs.items():
            if j["state"] == "running" and not j["never_finish"]:
                j["polls_left"] -= 1
                if j["polls_left"] <= 0:
                    j["state"] = j["terminal_state"]
            out.append(
                {
                    "tag": tag,
                    "kind": j["kind"],
                    "state": j["state"],
                    "pgid": 1234,
                    "paused": False,
                    "exit_code": j["terminal_rc"] if j["state"] != "running" else None,
                    "log_tail": j["terminal_tail"] if j["state"] != "running" else "",
                }
            )
        return {"session": session, "jobs": out}

    def jobs_stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
        tag = str(kwargs["tag"])
        self.stopped_tags.append(tag)
        self.calls.append(("jobs_stop", tag))
        if tag in self.bg_jobs:
            self.bg_jobs[tag]["state"] = "stopped"
        return {"session": session, "tag": tag, "stopped": True}


# ---------------------------------------------------------------- schema & adapter tests


def test_plan_schema_and_validation_parallel_pull_fields() -> None:
    inp = [{"alias": "ds", "kind": "dataset", "id": "local/ds", "drive_path": "cache/datasets/ds"}]
    plan_default = parse_plan_dict(_base_plan_dict(inputs=inp))
    assert plan_default.max_parallel_inputs == DEFAULT_MAX_PARALLEL_INPUTS == 3
    assert plan_default.pull_workers == DEFAULT_PULL_WORKERS == 8
    # Defaults omitted from to_dict() for backward compatibility
    assert "max_parallel_inputs" not in plan_default.to_dict()
    assert "pull_workers" not in plan_default.to_dict()

    plan_custom = parse_plan_dict(_base_plan_dict(inputs=inp, max_parallel_inputs=4, pull_workers=12))
    assert plan_custom.max_parallel_inputs == 4
    assert plan_custom.pull_workers == 12
    assert plan_custom.to_dict()["max_parallel_inputs"] == 4
    assert plan_custom.to_dict()["pull_workers"] == 12

    for bad_par in (0, 9, True, -1):
        with pytest.raises(RunnerError) as exc:
            parse_plan_dict(_base_plan_dict(inputs=inp, max_parallel_inputs=bad_par))  # type: ignore[arg-type]
        assert exc.value.exit_code == ExitCode.USAGE

    for bad_w in (0, 17, False, -2):
        with pytest.raises(RunnerError) as exc:
            parse_plan_dict(_base_plan_dict(inputs=inp, pull_workers=bad_w))  # type: ignore[arg-type]
        assert exc.value.exit_code == ExitCode.USAGE


def test_bridge_adapter_pull_transfers_flag_and_observability_op() -> None:
    captured: list[list[str]] = []

    def _runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, "cmd": "pull", "data": {"ok": True}}), stderr=""
        )

    br = BridgeAdapter(hub_root="colab_hub", runner=_runner)
    br.pull("mlr-s1", src_drive_rel="cache/datasets/a", dest_vm="/content/mlr/inputs/a")
    assert "--transfers" not in captured[-1]

    br.pull(
        "mlr-s1",
        src_drive_rel="cache/datasets/a",
        dest_vm="/content/mlr/inputs/a",
        background=True,
        tag="prov-a",
        transfers=12,
    )
    argv = captured[-1]
    assert "--background" in argv and "--tag" in argv and "prov-a" in argv
    idx = argv.index("--transfers")
    assert argv[idx + 1] == "12"
    assert infer_tool_and_op(argv) == ("colab-drive-bridge", "pull")

    for bad in (0, -3, True):
        with pytest.raises(RunnerError) as exc:
            br.pull("mlr-s1", src_drive_rel="cache/datasets/a", dest_vm="/content/mlr/inputs/a", transfers=bad)  # type: ignore[arg-type]
        assert exc.value.exit_code == ExitCode.USAGE


# ---------------------------------------------------------------- orchestration tests


def test_parallel_provision_pull_bounded_concurrency_and_lpt_order(tmp_path: Path) -> None:
    inputs = [
        {"alias": "ocean", "kind": "dataset", "id": "d/ocean", "drive_path": "cache/datasets/ocean"},
        {"alias": "topo", "kind": "dataset", "id": "d/topo", "drive_path": "cache/datasets/topo"},
        {"alias": "baselines", "kind": "dataset", "id": "d/base", "drive_path": "cache/datasets/base"},
        {"alias": "protoB", "kind": "dataset", "id": "d/proto", "drive_path": "cache/datasets/proto"},
        {"alias": "imerg", "kind": "dataset", "id": "d/imerg", "drive_path": "cache/datasets/imerg"},
        # Intentionally placed LAST in plan.toml to test LPT scheduling
        {"alias": "wp_core", "kind": "dataset", "id": "d/wp", "drive_path": "cache/datasets/wp"},
    ]
    drive_files = {i["drive_path"]: "data" for i in inputs}
    sizes = {
        "cache/datasets/wp": 28_000_000_000,
        "cache/datasets/imerg": 4_200_000_000,
        "cache/datasets/proto": 2_500_000_000,
        "cache/datasets/base": 2_100_000_000,
        "cache/datasets/topo": 1_900_000_000,
        "cache/datasets/ocean": 1_400_000_000,
    }
    bridge = ParallelBgFakeBridge(
        existing_files=drive_files,
        sizes_by_path=sizes,
        polls_needed_by_alias={"wp_core": 5, "imerg": 2, "protoB": 2, "baselines": 1, "topo": 1, "ocean": 1},
    )
    op = RichFakeOperator()
    orch = _orch(tmp_path, op, bridge)
    plan = parse_plan_dict(_base_plan_dict(inputs=inputs, max_parallel_inputs=3, pull_workers=12))
    res = orch.run(plan)
    assert res["state"] == RunState.DONE.value
    # Strictly bounded at max_parallel_inputs=3, and truly overlapped 3 simultaneous jobs
    assert bridge.max_concurrent_running == 3
    # LPT scheduling: largest inputs started first even though wp_core was last in plan.toml
    assert bridge.launch_order[:3] == ["wp_core", "imerg", "protoB"]
    assert set(bridge.launch_order) == {"wp_core", "imerg", "protoB", "baselines", "topo", "ocean"}
    # Every input pull forwarded background=True, tag=prov-<alias>, transfers=12
    input_pulls = [kw for kw in bridge.pull_kwargs_history if "/inputs/" in str(kw.get("dest_vm"))]
    assert len(input_pulls) == 6
    assert all(kw.get("background") is True for kw in input_pulls)
    assert all(kw.get("transfers") == 12 for kw in input_pulls)
    assert {kw.get("tag") for kw in input_pulls} == {f"prov-{i['alias']}" for i in inputs}


def test_parallel_pull_preserves_plan_order_when_sizes_equal_or_zero(tmp_path: Path) -> None:
    inputs = [
        {"alias": "first_in", "kind": "dataset", "id": "d/1", "drive_path": "cache/datasets/d1"},
        {"alias": "second_in", "kind": "dataset", "id": "d/2", "drive_path": "cache/datasets/d2"},
        {"alias": "third_in", "kind": "dataset", "id": "d/3", "drive_path": "cache/datasets/d3"},
        {"alias": "fourth_in", "kind": "dataset", "id": "d/4", "drive_path": "cache/datasets/d4"},
    ]
    bridge = ParallelBgFakeBridge(
        existing_files={i["drive_path"]: "x" for i in inputs},
        sizes_by_path={i["drive_path"]: 0 for i in inputs},
        polls_needed_by_alias={i["alias"]: 1 for i in inputs},
    )
    orch = _orch(tmp_path, RichFakeOperator(), bridge)
    res = orch.run(parse_plan_dict(_base_plan_dict(inputs=inputs, max_parallel_inputs=2)))
    assert res["state"] == RunState.DONE.value
    assert bridge.max_concurrent_running == 2
    assert bridge.launch_order == ["first_in", "second_in", "third_in", "fourth_in"]


def test_parallel_pull_respects_smoke_vm_inputs_barrier(tmp_path: Path) -> None:
    inputs = [
        {"alias": "small1", "kind": "dataset", "id": "d/s1", "drive_path": "cache/datasets/s1"},
        {"alias": "small2", "kind": "dataset", "id": "d/s2", "drive_path": "cache/datasets/s2"},
        {"alias": "big1", "kind": "dataset", "id": "d/b1", "drive_path": "cache/datasets/b1"},
        {"alias": "big2", "kind": "dataset", "id": "d/b2", "drive_path": "cache/datasets/b2"},
    ]
    drive_files = {i["drive_path"]: "x" for i in inputs}
    smoke = {"vm_cmd": "python smoke.py", "vm_inputs": ["small1", "small2"]}

    # Case A: VM smoke passes -> small1 & small2 pulled BEFORE mlr-smoke, big1 & big2 AFTER mlr-smoke
    events: list[tuple[str, Any]] = []
    bridge_ok = ParallelBgFakeBridge(existing_files=drive_files)
    bridge_ok.events = events
    op_ok = SmokeOperator(smoke_rc=0, events=events)
    orch_ok = _orch(tmp_path / "ok", op_ok, bridge_ok)
    res = orch_ok.run(parse_plan_dict(_base_plan_dict(inputs=inputs, smoke=smoke, max_parallel_inputs=2)))
    assert res["state"] == RunState.DONE.value
    smoke_idx = next(i for i, e in enumerate(events) if e == ("launch", "mlr-smoke"))
    small_idxs = [i for i, e in enumerate(events) if e[0] == "pull" and ("/inputs/small" in str(e[1]))]
    big_idxs = [i for i, e in enumerate(events) if e[0] == "pull" and ("/inputs/big" in str(e[1]))]
    assert len(small_idxs) == 2 and all(i < smoke_idx for i in small_idxs)
    assert len(big_idxs) == 2 and all(i > smoke_idx for i in big_idxs)

    # Case B: VM smoke fails -> big1 & big2 NEVER pulled
    events_fail: list[tuple[str, Any]] = []
    bridge_fail = ParallelBgFakeBridge(existing_files=drive_files)
    bridge_fail.events = events_fail
    op_fail = SmokeOperator(smoke_rc=1, events=events_fail)
    orch_fail = _orch(tmp_path / "fail", op_fail, bridge_fail)
    with pytest.raises(RunnerError) as exc:
        orch_fail.run(parse_plan_dict(_base_plan_dict(inputs=inputs, smoke=smoke, max_parallel_inputs=2)))
    assert exc.value.error_class == ErrorClass.GUARDRAIL
    assert not any("/inputs/big" in str(kw.get("dest_vm")) for kw in bridge_fail.pull_kwargs_history)


def test_max_parallel_1_or_single_input_uses_foreground_pull(tmp_path: Path) -> None:
    inputs = [
        {"alias": "a", "kind": "dataset", "id": "d/a", "drive_path": "cache/datasets/a"},
        {"alias": "b", "kind": "dataset", "id": "d/b", "drive_path": "cache/datasets/b"},
    ]
    bridge = ParallelBgFakeBridge(existing_files={i["drive_path"]: "x" for i in inputs})
    orch = _orch(tmp_path / "serial", RichFakeOperator(), bridge)
    res = orch.run(parse_plan_dict(_base_plan_dict(inputs=inputs, max_parallel_inputs=1, pull_workers=6)))
    assert res["state"] == RunState.DONE.value
    input_pulls = [kw for kw in bridge.pull_kwargs_history if "/inputs/" in str(kw.get("dest_vm"))]
    assert len(input_pulls) == 2
    assert all(not kw.get("background") for kw in input_pulls)
    assert all(kw.get("transfers") == 6 for kw in input_pulls)
    assert bridge.jobs_list_calls == 0

    # Single-input plan with default max_parallel_inputs=3 also uses direct foreground pull
    bridge_one = ParallelBgFakeBridge(existing_files={"cache/datasets/a": "x"})
    orch_one = _orch(tmp_path / "single", RichFakeOperator(), bridge_one)
    res_one = orch_one.run(parse_plan_dict(_base_plan_dict(inputs=inputs[:1])))
    assert res_one["state"] == RunState.DONE.value
    one_pulls = [kw for kw in bridge_one.pull_kwargs_history if "/inputs/" in str(kw.get("dest_vm"))]
    assert len(one_pulls) == 1 and not one_pulls[0].get("background")
    assert one_pulls[0].get("transfers") == DEFAULT_PULL_WORKERS
    assert bridge_one.jobs_list_calls == 0


def test_parallel_pull_transient_retry_with_observer_events(tmp_path: Path) -> None:
    inputs = [
        {"alias": "flaky", "kind": "dataset", "id": "d/f", "drive_path": "cache/datasets/f"},
        {"alias": "steady1", "kind": "dataset", "id": "d/s1", "drive_path": "cache/datasets/s1"},
        {"alias": "steady2", "kind": "dataset", "id": "d/s2", "drive_path": "cache/datasets/s2"},
    ]
    bridge = ParallelBgFakeBridge(
        existing_files={i["drive_path"]: "x" for i in inputs},
        outcomes_by_alias={
            "flaky": [
                {"state": "failed", "exit_code": 1, "log_tail": "Connection reset by peer", "polls": 1},
                {"state": "done", "exit_code": 0, "log_tail": "", "polls": 1},
            ],
            "steady1": [{"state": "done", "exit_code": 0, "polls": 2}],
            "steady2": [{"state": "done", "exit_code": 0, "polls": 1}],
        },
    )
    obs = RunObserver(run_key="par-pull-aabbccddeeff")
    orch = _orch(tmp_path, RichFakeOperator(), bridge, observer=obs)
    with observer_scope(obs):
        res = orch.run(parse_plan_dict(_base_plan_dict(inputs=inputs, max_parallel_inputs=2)))
    assert res["state"] == RunState.DONE.value
    assert bridge.attempts_by_alias["flaky"] == 2
    assert bridge.attempts_by_alias["steady1"] == 1
    assert bridge.attempts_by_alias["steady2"] == 1

    events_path = tmp_path / "runs" / res["run_key"] / "events.jsonl"
    events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    retry_events = [e for e in events if e.get("type") == "retry" and "flaky" in str(e.get("op"))]
    assert len(retry_events) == 1


def test_parallel_pull_non_retryable_fast_fail_cancels_siblings(tmp_path: Path) -> None:
    inputs = [
        {"alias": "slow_ok", "kind": "dataset", "id": "d/slow", "drive_path": "cache/datasets/slow"},
        {"alias": "missing_ds", "kind": "dataset", "id": "d/miss", "drive_path": "cache/datasets/miss"},
        {"alias": "queued_ds", "kind": "dataset", "id": "d/q", "drive_path": "cache/datasets/q"},
    ]
    bridge = ParallelBgFakeBridge(
        existing_files={i["drive_path"]: "x" for i in inputs},
        outcomes_by_alias={
            "slow_ok": [{"state": "running", "never_finish": True, "polls": 99}],
            "missing_ds": [
                {"state": "failed", "exit_code": 3, "log_tail": "Drive path not found: colab_hub/cache/datasets/miss", "polls": 1}
            ],
            "queued_ds": [{"state": "done", "exit_code": 0, "polls": 1}],
        },
    )
    orch = _orch(tmp_path, RichFakeOperator(), bridge)
    with pytest.raises(RunnerError) as exc:
        orch.run(parse_plan_dict(_base_plan_dict(inputs=inputs, max_parallel_inputs=2)))
    assert exc.value.error_class == ErrorClass.NOT_FOUND
    assert exc.value.retryable is False
    # Non-retryable -> failed immediately on attempt 1 (no 3x retry waste)
    assert bridge.attempts_by_alias["missing_ds"] == 1
    # Sibling in-flight job cleanly stopped; queued third input never launched
    assert "prov-slow_ok" in bridge.stopped_tags
    assert "queued_ds" not in bridge.launch_order
    # Not misclassified as Colab session preemption (only 1 VM acquired)
    st = StateStore.load(tmp_path / "runs" / "par-pull-aabbccddeeff" / "run_state.json")
    assert st.state == RunState.FAILED
    assert len(st.data["attempts"]) == 1


def test_parallel_pull_aggregates_multiple_simultaneous_failures(tmp_path: Path) -> None:
    inputs = [
        {"alias": "good", "kind": "dataset", "id": "d/g", "drive_path": "cache/datasets/g"},
        {"alias": "bad_auth", "kind": "dataset", "id": "d/a", "drive_path": "cache/datasets/a"},
        {"alias": "bad_hash", "kind": "dataset", "id": "d/h", "drive_path": "cache/datasets/h"},
    ]
    bridge = ParallelBgFakeBridge(
        existing_files={i["drive_path"]: "x" for i in inputs},
        outcomes_by_alias={
            "good": [{"state": "done", "exit_code": 0, "polls": 1}],
            "bad_auth": [{"state": "failed", "exit_code": 1, "log_tail": "AUTH_EXPIRED invalid_grant", "polls": 1}],
            "bad_hash": [{"state": "failed", "exit_code": 1, "log_tail": "INTEGRITY_ERROR: md5 mismatch", "polls": 1}],
        },
    )
    orch = _orch(tmp_path, RichFakeOperator(), bridge)
    with pytest.raises(RunnerError) as exc:
        orch.run(parse_plan_dict(_base_plan_dict(inputs=inputs, max_parallel_inputs=3)))
    assert exc.value.error_class == ErrorClass.AUTH
    assert exc.value.exit_code == ExitCode.AUTH
    assert exc.value.retryable is False
    assert "bad_auth" in exc.value.message and "bad_hash" in exc.value.message
    det = exc.value.details
    assert isinstance(det, dict)
    assert {item["alias"] for item in det["failed_inputs"]} == {"bad_auth", "bad_hash"}
    assert det["succeeded_inputs"] == ["good"]


def test_parallel_pull_session_lost_triggers_preemption_without_jobs_stop(tmp_path: Path) -> None:
    inputs = [
        {"alias": "a", "kind": "dataset", "id": "d/a", "drive_path": "cache/datasets/a"},
        {"alias": "b", "kind": "dataset", "id": "d/b", "drive_path": "cache/datasets/b"},
    ]
    dropped = [False]

    def _drop_first_session(call_idx: int, br: ParallelBgFakeBridge) -> None:
        if not dropped[0]:
            dropped[0] = True
            raise RunnerError(
                ErrorClass.NOT_FOUND,
                "[colab] Session 'mlr-s1' appears to be lost (404/401). Cleaning up.",
                exit_code=ExitCode.NOT_FOUND,
                retryable=False,
            )

    bridge = ParallelBgFakeBridge(
        existing_files={i["drive_path"]: "x" for i in inputs},
        polls_needed_by_alias={"a": 1, "b": 1},
        on_jobs_list=_drop_first_session,
    )
    op = RichFakeOperator(gpu_sequence=["H100", "H100"])
    orch = _orch(tmp_path, op, bridge)
    res = orch.run(parse_plan_dict(_base_plan_dict(inputs=inputs, max_parallel_inputs=2)))
    assert res["state"] == RunState.DONE.value
    # Do not call jobs_stop against dead session when session-lost error occurs
    assert bridge.stopped_tags == []
    assert len(op.acquire_calls) == 2


def test_parallel_pull_per_input_timeout_stops_job_and_retries(tmp_path: Path) -> None:
    inputs = [
        {"alias": "hung", "kind": "dataset", "id": "d/h", "drive_path": "cache/datasets/h"},
        {"alias": "fast", "kind": "dataset", "id": "d/f", "drive_path": "cache/datasets/f"},
    ]
    bridge = ParallelBgFakeBridge(
        existing_files={i["drive_path"]: "x" for i in inputs},
        outcomes_by_alias={
            "hung": [
                {"state": "running", "never_finish": True, "polls": 99},
                {"state": "done", "exit_code": 0, "polls": 1},
            ],
            "fast": [{"state": "done", "exit_code": 0, "polls": 1}],
        },
    )
    orch = _orch(
        tmp_path,
        RichFakeOperator(),
        bridge,
        poll_interval_s=5.0,
        pull_input_timeout_s=10.0,
    )
    res = orch.run(parse_plan_dict(_base_plan_dict(inputs=inputs, max_parallel_inputs=2)))
    assert res["state"] == RunState.DONE.value
    assert "prov-hung" in bridge.stopped_tags
    assert bridge.attempts_by_alias["hung"] == 2


def test_parallel_pull_cooperative_abort_stops_active_jobs_and_marks_aborted(tmp_path: Path) -> None:
    inputs = [
        {"alias": "a", "kind": "dataset", "id": "d/a", "drive_path": "cache/datasets/a"},
        {"alias": "b", "kind": "dataset", "id": "d/b", "drive_path": "cache/datasets/b"},
    ]
    run_dir = tmp_path / "runs" / "par-pull-aabbccddeeff"

    def _trigger_abort(call_idx: int, br: ParallelBgFakeBridge) -> None:
        if call_idx == 1:
            (run_dir / "ABORT").write_text("user abort\n", encoding="utf-8")

    bridge = ParallelBgFakeBridge(
        existing_files={i["drive_path"]: "x" for i in inputs},
        outcomes_by_alias={
            "a": [{"state": "running", "never_finish": True, "polls": 99}],
            "b": [{"state": "running", "never_finish": True, "polls": 99}],
        },
        on_jobs_list=_trigger_abort,
    )
    orch = _orch(tmp_path, RichFakeOperator(), bridge)
    with pytest.raises(RunnerError) as exc:
        orch.run(parse_plan_dict(_base_plan_dict(inputs=inputs, max_parallel_inputs=2)))
    assert exc.value.details and exc.value.details.get("aborted") is True
    assert set(bridge.stopped_tags) == {"prov-a", "prov-b"}
    st = StateStore.load(run_dir / "run_state.json")
    assert st.state == RunState.ABORTED


def test_classify_and_aggregate_pull_errors_redacts_secrets() -> None:
    err_secret = _classify_bg_pull_failure(
        "ds1",
        "prov-ds1",
        "failed",
        1,
        "Bearer ya29.SUPER_SECRET_TOKEN_123456 failed with HTTP 401",
    )
    assert err_secret.error_class == ErrorClass.AUTH
    assert err_secret.retryable is False
    assert "SUPER_SECRET_TOKEN_123456" not in err_secret.message
    assert "SUPER_SECRET_TOKEN_123456" not in str(err_secret.details)

    sess_err = RunnerError(
        ErrorClass.NOT_FOUND,
        "Session 'mlr-x' appears to be lost (404/401).",
        exit_code=ExitCode.NOT_FOUND,
    )
    agg = _aggregate_pull_errors([("ds1", err_secret), ("ds2", sess_err)], {"ds0"})
    assert agg is sess_err

    # Multiple Drive NOT_FOUND failures preserve drive_not_found=True so they are never misclassified as session loss
    nf1 = _classify_bg_pull_failure("ds1", "prov-ds1", "failed", 3, "Drive path not found: a")
    nf2 = _classify_bg_pull_failure("ds2", "prov-ds2", "failed", 3, "Drive path not found: b")
    agg_nf = _aggregate_pull_errors([("ds1", nf1), ("ds2", nf2)], set())
    assert agg_nf.error_class == ErrorClass.NOT_FOUND
    assert agg_nf.retryable is False
    assert isinstance(agg_nf.details, dict) and agg_nf.details.get("drive_not_found") is True

