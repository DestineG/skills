"""Unit tests for Phase 0 observability, secret redaction, Windows zero-lock, diagnose, 1A upload, and 2A custom dataset fix."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from colab_ml_runner.adapters.bridge import BridgeAdapter
from colab_ml_runner.adapters.common import run_json_skill_cmd
from colab_ml_runner.adapters.git import GitAdapter
from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.cli import app
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import redact_and_truncate_tail, redact_argv, redact_text_secrets
from colab_ml_runner.ledger import CULedger
from colab_ml_runner.observability import (
    DIAGNOSE_SUMMARY_MAX_BYTES,
    RunObserver,
    diagnose_all,
    diagnose_run,
    get_current_observer,
    log_cli_error,
    observer_scope,
    prepare_truncated_events_file,
)
from colab_ml_runner.plan import parse_plan_dict
from colab_ml_runner.stages import RunOrchestrator
from colab_ml_runner.state import RunState, StateStore

from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator, _make_clock

cli_runner = CliRunner()


def test_windows_zero_lock_rename_and_pre_mkdir_buffering(tmp_path: Path) -> None:
    """Pre-mkdir events buffer in memory; after bind & write, run_dir.rename() succeeds on Windows with zero open handles."""
    run_dir = tmp_path / "runs" / "winlock-aabbccddeeff"
    obs = RunObserver(run_key="winlock-aabbccddeeff", state_root=tmp_path)

    # Events before run_dir.mkdir() stay in memory and do not prematurely create run_dir
    obs.log_info("buffered before mkdir")
    obs.record_subproc(tool="git", op="rev-parse", argv=["git", "rev-parse", "HEAD"], dur_ms=12.5, rc=0, ok=True)
    assert not run_dir.exists()
    assert not obs.is_bound

    run_dir.mkdir(parents=True, exist_ok=True)
    obs.bind_run_dir(run_dir)
    assert obs.is_bound

    obs.record_state("PREFLIGHT", from_state="INIT", note="starting")
    obs.record_run_end(final_state="DONE", note="finished")

    ev_lines = (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(ev_lines) == 3
    parsed = [json.loads(ln) for ln in ev_lines]
    assert [p["type"] for p in parsed] == ["subproc", "state", "run_end"]
    assert "buffered before mkdir" in (run_dir / "orchestrator.log").read_text(encoding="utf-8")

    # Zero persistent file handles -> immediate rename succeeds on Windows without WinError 32
    archive_dir = run_dir.parent / "winlock-aabbccddeeff.archived-test"
    run_dir.rename(archive_dir)
    assert archive_dir.is_dir()
    assert (archive_dir / "events.jsonl").is_file()
    assert (archive_dir / "orchestrator.log").is_file()

    # End-to-end two consecutive orchestrator runs archive the first run dir cleanly on Windows
    plan = parse_plan_dict(
        {
            "task": "winarch",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo ok"}],
        }
    )
    clock, sleep = _make_clock()
    orch1 = RunOrchestrator(
        operator=RichFakeOperator(gpu_sequence=["T4"]),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "e2e",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    assert orch1.run(plan)["state"] == "DONE"

    orch2 = RunOrchestrator(
        operator=RichFakeOperator(gpu_sequence=["T4"]),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "e2e",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    assert orch2.run(plan)["state"] == "DONE"
    archived = list((tmp_path / "e2e" / "runs").glob("winarch-aabbccddeeff.archived-*"))
    assert len(archived) == 1
    assert (archived[0] / "orchestrator.log").is_file()
    assert (archived[0] / "events.jsonl").is_file()


def test_secret_redaction_argv_stderr_timeout_and_step_tail(tmp_path: Path) -> None:
    """Redacts --env-file, exec -c (>120 chars), proxy creds, Authorization/Bearer, TOKEN/SECRET/KEY/PASSWORD before truncation."""
    long_code = "import os\n# HF_TOKEN=hf_super_secret_code_999\n" + ("x = 1; " * 40) + "TAIL_SHOULD_NOT_APPEAR"
    argv = [
        "uv",
        "run",
        "colab-operator",
        "exec",
        "-s",
        "mlr-demo-a1",
        "-c",
        long_code,
        "--proxy",
        "http://alice:EarthData@2026rs@127.0.0.1:7890",
        "--env-file",
        "C:/Users/six/AppData/Local/Temp/secret_env_1234.env",
        "--env-file=D:/tmp/other.env",
        "--token",
        "tok_flag_secret_42",
    ]
    red = redact_argv(argv, env={"HF_TOKEN": "hf_super_secret_code_999"})
    joined = " ".join(red)
    assert "secret_env_1234.env" not in joined
    assert "other.env" not in joined
    assert "<env-file:redacted>" in red
    assert "--env-file=<env-file:redacted>" in red
    assert "EarthData@2026rs" not in joined
    assert "alice" not in joined
    assert "http://***:***@127.0.0.1:7890" in red
    assert "hf_super_secret_code_999" not in joined
    assert "tok_flag_secret_42" not in joined
    assert "TAIL_SHOULD_NOT_APPEAR" not in joined
    code_idx = red.index("-c") + 1
    assert len(red[code_idx]) <= 120

    # Redaction BEFORE truncation: secret straddling the 1 KB boundary must not leak partially
    raw_stderr = (
        "header\n"
        + "A" * 200
        + " Authorization: Bearer bearer_secret_xyz987 "
        + "COPERNICUS_PASSWORD=Pass!Word999 "
        + "socks5://bob:s3cr3t@10.0.0.1:1080 "
        + "B" * 980
    )
    tail_1kb = redact_and_truncate_tail(raw_stderr, max_bytes=1024)
    assert len(tail_1kb.encode("utf-8")) <= 1024
    assert "bearer_secret_xyz987" not in tail_1kb
    assert "Pass!Word999" not in tail_1kb
    assert "s3cr3t" not in tail_1kb

    # Direct redact_text_secrets checks
    txt = redact_text_secrets(
        'Authorization: Basic dXNlcjpwYXNz\nBearer my_tok_123\n{"api_key": "k_secret"}\nhttps://u:p@host:8080/a'
    )
    for leaked in ("dXNlcjpwYXNz", "my_tok_123", "k_secret", "u:p@"):
        assert leaked not in txt

    # TimeoutExpired with bytes stderr captures redacted stderr_tail <= 1 KB in events.jsonl
    obs = RunObserver(run_key="to-1", state_root=tmp_path)
    obs.bind_run_dir(tmp_path / "runs" / "to-1")

    def _timeout_runner(cmd: list[str], **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(
            cmd=cmd,
            timeout=30.0,
            stderr=(b"proxy error Authorization: Bearer timeout_tok_777 " + b"Z" * 1500),
        )

    with pytest.raises(RunnerError) as exc_info:
        run_json_skill_cmd(
            ["uv", "run", "colab-operator", "job", "progress", "--proxy", "http://u:p@127.0.0.1:7890", "--json"],
            timeout_s=30.0,
            runner=_timeout_runner,
            observer=obs,
        )
    assert exc_info.value.error_class == ErrorClass.TRANSIENT
    assert exc_info.value.retryable is True
    assert "timeout_tok_777" not in str(exc_info.value.details)
    assert "timeout_tok_777" not in exc_info.value.message
    events = [json.loads(ln) for ln in (tmp_path / "runs" / "to-1" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(events) == 1
    ev = events[0]
    assert ev["tool"] == "colab-operator"
    assert ev["op"] == "job.progress"
    assert ev["ok"] is False
    assert ev["meta"]["timed_out"] is True
    assert "timeout_tok_777" not in ev["stderr_tail"]
    assert len(ev["stderr_tail"].encode("utf-8")) <= 1024
    assert "u:p@" not in " ".join(ev["argv_redacted"])


def test_soft_caps_fold_routine_polls_and_cli_errors_log_cap(tmp_path: Path) -> None:
    """Past soft cap, fast ok polling events/routine logs fold while state/slow/error/retry/swallowed/step_tail/run_end persist."""
    run_dir = tmp_path / "runs" / "cap-1"
    obs = RunObserver(
        run_key="cap-1",
        state_root=tmp_path,
        events_soft_cap_bytes=500,
        log_soft_cap_bytes=250,
    )
    obs.bind_run_dir(run_dir)

    for i in range(15):
        obs.record_subproc(tool="colab-operator", op="job.progress", argv=["colab-operator", "job", "progress"], dur_ms=40.0, rc=0, ok=True)
        obs.log_info(f"routine poll #{i}", routine=True)

    # Critical events MUST still be written even after soft cap is exceeded
    obs.record_subproc(tool="colab-operator", op="acquire", argv=["colab-operator", "acquire"], dur_ms=6500.0, rc=0, ok=True)
    obs.record_subproc(tool="colab-drive-bridge", op="push", argv=["colab-drive-bridge", "push"], dur_ms=100.0, rc=6, ok=False, err_class="TRANSIENT")
    obs.record_state("COLLECTING", from_state="RUNNING", note="done")
    obs.record_retry(label="push", attempt=1, max_attempts=3, delay_s=5.0)
    obs.record_swallowed_error("test.loc", RuntimeError("minor"), fallback="skip")
    obs.record_step_tail(step_id="train", job_name="train-a1", exit_code=1, tail="line1\nOOM_ERROR\n")
    obs.record_run_end(final_state="FAILED", note="oom")

    assert obs.folded_events > 0
    events = [json.loads(ln) for ln in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    types = [e["type"] for e in events]
    assert "state" in types
    assert "retry" in types
    assert "swallowed_err" in types
    assert "step_tail" in types
    assert "run_end" in types
    assert any(e["type"] == "subproc" and e["dur_ms"] == 6500.0 for e in events)
    assert any(e["type"] == "subproc" and e["ok"] is False for e in events)

    log_txt = (run_dir / "orchestrator.log").read_text(encoding="utf-8")
    assert "[STATE]" in log_txt
    assert "[RUN_END]" in log_txt
    assert "OOM_ERROR" in log_txt

    # Early-crash cli_errors.log soft cap trimming + redaction
    for i in range(25):
        log_cli_error(
            tmp_path,
            cmd="run",
            exc=RuntimeError(f"boom {i} Bearer secret_cli_{i}"),
            argv=["colab-ml-runner", "run", "--proxy", "http://u:p@127.0.0.1:7890"],
            soft_cap_bytes=2048,
        )
    cli_err_file = tmp_path / "cli_errors.log"
    assert cli_err_file.is_file()
    content = cli_err_file.read_text(encoding="utf-8")
    assert "secret_cli_" not in content
    assert "u:p@" not in content
    assert cli_err_file.stat().st_size < 4096


def test_contextvar_reset_and_heartbeat_thread_callback(tmp_path: Path) -> None:
    """ContextVar observer resets on exception; heartbeat daemon thread reports write failures via explicit callback."""
    assert get_current_observer() is None
    obs = RunObserver(run_key="ctx-1", state_root=tmp_path)
    obs.bind_run_dir(tmp_path / "runs" / "ctx-1")

    with pytest.raises(ValueError, match="boom"):
        with observer_scope(obs):
            assert get_current_observer() is obs
            raise ValueError("boom")
    assert get_current_observer() is None

    # Heartbeat thread uses explicit error_callback (no ContextVar cross-thread dependency)
    store = StateStore.create_initial(
        state_path=tmp_path / "runs" / "ctx-1" / "run_state.json",
        run_key="ctx-1",
        task="ctx",
        commit_sha="1" * 40,
        commit_short="1" * 12,
        branch="exp/ctx",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["T4"],
        cu_budget=10.0,
        max_gpu_hours=1.0,
        step_ids=["s1"],
    )

    def _failing_touch(*, save: bool = True) -> None:
        raise OSError("simulated disk error")

    store.touch_heartbeat = _failing_touch  # type: ignore[method-assign]
    hb = store.start_heartbeat_thread(
        interval_s=0.02,
        error_callback=lambda exc: obs.record_swallowed_error("state.heartbeat", exc, fallback="continue"),
    )
    try:
        time.sleep(0.08)
    finally:
        hb.stop()

    events = [json.loads(ln) for ln in (tmp_path / "runs" / "ctx-1" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(e["type"] == "swallowed_err" and e["op"] == "state.heartbeat" for e in events)


def test_adapters_record_subproc_events_via_contextvar_and_explicit_observer(tmp_path: Path) -> None:
    """OperatorAdapter, BridgeAdapter, and GitAdapter emit accurate (tool, op) events with timings and redaction."""
    obs = RunObserver(run_key="adp-1", state_root=tmp_path)
    obs.bind_run_dir(tmp_path / "runs" / "adp-1")

    def _ok_skill(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, "cmd": "x", "data": {"ok": True}, "duration_s": 0.01}), stderr=""
        )

    def _ok_git(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if "archive" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=b"tar-binary", stderr=b"")
        return subprocess.CompletedProcess(argv, 0, stdout="exp/adp-20261210\n", stderr="")

    op = OperatorAdapter(runner=_ok_skill, proxy="http://user:pw@127.0.0.1:7890")
    br = BridgeAdapter(runner=_ok_skill)
    git = GitAdapter(tmp_path, runner=_ok_git)

    with observer_scope(obs):
        op.job_launch(session="mlr-x-a1", job="train-a1", cmd="python train.py", env={"HF_TOKEN": "hf_abc_secret"})
        br.drive_upload(tmp_path / "x.txt", "runs/adp-1/x.txt")
        assert git.current_branch() == "exp/adp-20261210"
        git.create_archive(tmp_path / "code.tar")

    events = [json.loads(ln) for ln in (tmp_path / "runs" / "adp-1" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    pairs = [(e["tool"], e["op"]) for e in events]
    assert pairs == [
        ("colab-operator", "job.launch"),
        ("colab-drive-bridge", "drive.upload"),
        ("git", "rev-parse"),
        ("git", "archive"),
    ]
    launch_argv = " ".join(events[0]["argv_redacted"])
    assert "<env-file:redacted>" in launch_argv
    assert "hf_abc_secret" not in launch_argv
    assert "user:pw@" not in launch_argv
    assert all(e["dur_ms"] is not None and e["dur_ms"] >= 0 for e in events)


def test_report_every_throttling_step_tail_swallowed_err_and_1a_drive_upload(tmp_path: Path) -> None:
    """Verifies --report-every throttling, failed step 40-line tail redaction, swallowed_err capture, and 1A TEARDOWN uploads."""
    # 1. Throttling + DONE run -> uploads diagnose_summary.json (<20 KB) ONLY (not events.jsonl), outputs/ untouched
    plan_ok = parse_plan_dict(
        {
            "task": "throt",
            "gpu_priority": ["T4"],
            "cu_budget": 100.0,
            "max_gpu_hours": 10.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    t = [0.0]

    def clk() -> float:
        return t[0]

    def slp(s: float) -> None:
        t[0] += 300.0  # 5 min per poll

    op_ok = RichFakeOperator(
        gpu_sequence=["T4"],
        progress_script=[
            {"state": "running"},  # t=0 -> REPORT 1
            {"state": "running"},  # t=300 -> throttled
            {"state": "running"},  # t=600 -> throttled
            {"state": "running"},  # t=900 -> REPORT 2
            {"state": "running"},  # t=1200 -> throttled
            {"state": "exited", "exit_code": 0},
        ],
    )
    bridge_ok = RichFakeBridge()
    progress_msgs: list[str] = []
    orch_ok = RunOrchestrator(
        operator=op_ok,  # type: ignore[arg-type]
        bridge=bridge_ok,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "done_case",
        poll_interval_s=300.0,
        settle_poll_s=0.0,
        report_every_s=900.0,  # 15m
        sleep_fn=slp,
        clock_fn=clk,
        status_callback=progress_msgs.append,
    )
    res_ok = orch_ok.run(plan_ok)
    assert res_ok["state"] == "DONE"
    running_reports = [m for m in progress_msgs if "state=RUNNING" in m]
    assert len(running_reports) == 2  # t=0 and t=900 only!

    uploaded_done = [c[1] for c in bridge_ok.calls if c[0] == "drive_upload"]
    assert "runs/throt-aabbccddeeff/diagnose_summary.json" in uploaded_done
    assert "runs/throt-aabbccddeeff/events.jsonl" not in uploaded_done
    assert not any(p.startswith("outputs/") for p in uploaded_done)
    summary_file = tmp_path / "done_case" / "runs" / "throt-aabbccddeeff" / "diagnose_summary.json"
    assert summary_file.is_file()
    assert summary_file.stat().st_size < 20 * 1024

    # 2. FAILED run with 60-line remote log_tail (including secret) + swallowed error -> uploads diagnose_summary.json AND events.jsonl
    plan_fail = parse_plan_dict(
        {
            "task": "failrun",
            "gpu_priority": ["T4"],
            "cu_budget": 100.0,
            "max_gpu_hours": 10.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "max_retries": 0}],
        }
    )
    noisy_tail = "\n".join(
        [f"epoch line {i}" for i in range(1, 58)]
        + ["HF_TOKEN=hf_never_leak_tail_123", "RuntimeError: CUDA out of memory", "FATAL_END_LINE"]
    )
    op_fail = RichFakeOperator(
        gpu_sequence=["T4"],
        progress_script=[{"state": "exited", "exit_code": 1, "log_tail": noisy_tail}],
    )

    class _FlakyMirrorBridge(RichFakeBridge):
        def drive_upload(self, local_path: Any, remote_drive_rel: str) -> dict[str, Any]:
            if remote_drive_rel.endswith("cu_ledger.jsonl"):
                raise RunnerError(ErrorClass.TRANSIENT, "ledger upload flaky", exit_code=ExitCode.TRANSIENT)
            return super().drive_upload(local_path, remote_drive_rel)

    bridge_fail = _FlakyMirrorBridge()
    clock2, sleep2 = _make_clock()
    orch_fail = RunOrchestrator(
        operator=op_fail,  # type: ignore[arg-type]
        bridge=bridge_fail,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "fail_case",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep2,
        clock_fn=clock2,
    )
    res_fail = orch_fail.run(plan_fail)
    assert res_fail["state"] == "FAILED"
    assert res_fail["teardown"]["done"] is True

    uploaded_fail = [c[1] for c in bridge_fail.calls if c[0] == "drive_upload"]
    assert "runs/failrun-aabbccddeeff/diagnose_summary.json" in uploaded_fail
    assert "runs/failrun-aabbccddeeff/events.jsonl" in uploaded_fail

    fail_dir = tmp_path / "fail_case" / "runs" / "failrun-aabbccddeeff"
    fail_events = [json.loads(ln) for ln in (fail_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    step_tails = [e for e in fail_events if e["type"] == "step_tail"]
    assert len(step_tails) == 1
    st_meta = step_tails[0]["meta"]
    assert st_meta["lines"] <= 40
    assert len(st_meta["step_tail"].encode("utf-8")) <= 4096
    assert "CUDA out of memory" in st_meta["step_tail"]
    assert "FATAL_END_LINE" in st_meta["step_tail"]
    assert "hf_never_leak_tail_123" not in st_meta["step_tail"]
    assert any(e["type"] == "swallowed_err" and e["op"] == "mirror_state.upload_ledger" for e in fail_events)

    # 3. prepare_truncated_events_file caps oversized events.jsonl <= 2 MB with valid JSON lines
    big_events = tmp_path / "big_events.jsonl"
    one_line = json.dumps({"ts": "2026-12-10T00:00:00Z", "type": "subproc", "msg": "X" * 200}) + "\n"
    big_events.write_text(one_line * 12000, encoding="utf-8")  # > 2.5 MB
    assert big_events.stat().st_size > 2 * 1024 * 1024
    trunc_path, should_unlink = prepare_truncated_events_file(big_events, max_bytes=2 * 1024 * 1024)
    try:
        assert should_unlink is True
        assert trunc_path.stat().st_size <= 2 * 1024 * 1024
        first_line = trunc_path.read_text(encoding="utf-8").splitlines()[0]
        assert json.loads(first_line)["type"] == "subproc"
    finally:
        trunc_path.unlink(missing_ok=True)

    # 4. Best-effort diagnostics upload: failure during upload never breaks teardown
    class _BrokenDiagBridge(RichFakeBridge):
        def drive_upload(self, local_path: Any, remote_drive_rel: str) -> dict[str, Any]:
            if remote_drive_rel.endswith("diagnose_summary.json"):
                raise RunnerError(ErrorClass.TRANSIENT, "drive down", exit_code=ExitCode.TRANSIENT)
            return super().drive_upload(local_path, remote_drive_rel)

    orch_best_effort = RunOrchestrator(
        operator=RichFakeOperator(gpu_sequence=["T4"]),  # type: ignore[arg-type]
        bridge=_BrokenDiagBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "be_case",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep2,
        clock_fn=clock2,
    )
    res_be = orch_best_effort.run(plan_ok)
    assert res_be["state"] == "DONE"
    assert res_be["teardown"]["done"] is True


def test_cli_json_purity_report_every_wiring_and_diagnose_single_and_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies --json stdout purity, --report-every CLI wiring, cli_errors.log, and `diagnose` single + `--all`."""
    monkeypatch.setenv("MLR_STATE_DIR", str(tmp_path))

    # 1. Early crash on invalid plan writes cli_errors.log while keeping --json stdout strictly pure JSON
    bad_plan = tmp_path / "bad.toml"
    bad_plan.write_text("not = valid = toml\n", encoding="utf-8")
    r_bad = cli_runner.invoke(app, ["validate", str(bad_plan), "--json"])
    assert r_bad.exit_code == int(ExitCode.USAGE)
    p_bad = json.loads(r_bad.stdout)
    assert p_bad["ok"] is False
    assert (tmp_path / "cli_errors.log").is_file()
    assert "cmd=validate" in (tmp_path / "cli_errors.log").read_text(encoding="utf-8")

    # 2. CLI `run --report-every 5m --dry-run --json` wires report_every_s=300.0 and emits pure JSON stdout
    good_plan = tmp_path / "good.toml"
    good_plan.write_text(
        'task = "cli-wire"\n'
        'gpu_priority = ["T4"]\n'
        "cu_budget = 10\n"
        "max_gpu_hours = 1\n"
        "[[steps]]\n"
        'id = "s1"\nkind = "train"\nio = "overlap"\ncmd = "echo hi"\n',
        encoding="utf-8",
    )
    seen_report_every: list[float] = []
    orig_init = RunOrchestrator.__init__

    def _spy_init(self: RunOrchestrator, **kwargs: Any) -> None:
        seen_report_every.append(float(kwargs.get("report_every_s", -1)))
        orig_init(self, **kwargs)

    with (
        patch.object(RunOrchestrator, "__init__", _spy_init),
        patch("colab_ml_runner.cli.OperatorAdapter", return_value=RichFakeOperator(gpu_sequence=["T4"])),
        patch("colab_ml_runner.cli.BridgeAdapter", return_value=RichFakeBridge()),
        patch("colab_ml_runner.cli.GitAdapter", return_value=MockGit()),
    ):
        r_run = cli_runner.invoke(
            app,
            ["run", str(good_plan), "--dry-run", "--report-every", "5m", "--state-dir", str(tmp_path / "cli_state"), "--json"],
        )
    assert r_run.exit_code == 0, r_run.stdout
    assert seen_report_every == [300.0]
    p_run = json.loads(r_run.stdout)
    assert p_run["ok"] is True
    assert p_run["data"]["dry_run"] is True

    # 3. Seed 3 synthetic runs (including 1 archived) and test `diagnose <run_key>` and `diagnose --all --last 2`
    diag_root = tmp_path / "diag_state"

    def _seed_run(dir_name: str, run_key: str, final_state: str, ts_base: str, durs: list[float], fail_last: bool) -> None:
        rdir = diag_root / "runs" / dir_name
        rdir.mkdir(parents=True, exist_ok=True)
        st = {
            "schema_version": 1,
            "run_key": run_key,
            "task": run_key.split("-")[0],
            "state": final_state,
            "state_history": [
                {"state": "INIT", "ts": f"{ts_base}00Z", "note": "init"},
                {"state": "PREFLIGHT", "ts": f"{ts_base}05Z", "note": "pre"},
                {"state": "RUNNING", "ts": f"{ts_base}15Z", "note": "run"},
                {"state": final_state, "ts": f"{ts_base}55Z", "note": "end"},
            ],
            "gpu_history": ["L4"],
            "steps": {"train": {"status": "failed" if fail_last else "done", "attempts": 1, "gpu": "L4", "last_error": "rc=1" if fail_last else None}},
            "cu": {"budget": 20.0, "consumed_total": 1.5, "tripped": False},
        }
        (rdir / "run_state.json").write_text(json.dumps(st), encoding="utf-8")
        ledger = CULedger(rdir / "cu_ledger.jsonl", run_key)
        ledger.append("acquire_start", attempt=1, balance=100.0, ts=f"{ts_base}10Z")
        ledger.append("acquired", attempt=1, gpu="L4", balance=100.0, rate_per_hr=2.0, ts=f"{ts_base}15Z")
        ledger.append("stopped", attempt=1, gpu="L4", balance=98.5, rate_per_hr=0.0, ts=f"{ts_base}55Z")
        ledger.append("settled", attempt=1, gpu="L4", balance=98.5, rate_per_hr=0.0, ts=f"{ts_base}56Z")

        evs: list[dict[str, Any]] = [
            {"ts": f"{ts_base}00.000Z", "mono_s": 0.0, "type": "state", "state": "INIT", "step": None, "tool": "orchestrator", "op": "transition", "argv_redacted": None, "dur_ms": None, "rc": None, "ok": True, "err_class": None, "retryable": None, "stderr_tail": "", "meta": {}},
            {"ts": f"{ts_base}05.000Z", "mono_s": 5.0, "type": "state", "state": "PREFLIGHT", "step": None, "tool": "orchestrator", "op": "transition", "argv_redacted": None, "dur_ms": None, "rc": None, "ok": True, "err_class": None, "retryable": None, "stderr_tail": "", "meta": {}},
            {"ts": f"{ts_base}15.000Z", "mono_s": 15.0, "type": "state", "state": "RUNNING", "step": None, "tool": "orchestrator", "op": "transition", "argv_redacted": None, "dur_ms": None, "rc": None, "ok": True, "err_class": None, "retryable": None, "stderr_tail": "", "meta": {}},
        ]
        for idx, d in enumerate(durs):
            is_bad = fail_last and (idx == len(durs) - 1)
            evs.append(
                {
                    "ts": f"{ts_base}{20 + idx}.000Z",
                    "mono_s": 20.0 + idx,
                    "type": "subproc",
                    "state": "RUNNING",
                    "step": "train",
                    "tool": "colab-operator",
                    "op": "job.progress",
                    "argv_redacted": ["colab-operator", "job", "progress"],
                    "dur_ms": d,
                    "rc": 6 if is_bad else 0,
                    "ok": not is_bad,
                    "err_class": "TRANSIENT" if is_bad else None,
                    "retryable": is_bad,
                    "stderr_tail": "502 bad gateway" if is_bad else "",
                    "meta": {},
                }
            )
        if fail_last:
            evs.append({"ts": f"{ts_base}40.000Z", "mono_s": 40.0, "type": "retry", "state": "RUNNING", "step": "train", "tool": "colab-operator", "op": "job.progress", "argv_redacted": None, "dur_ms": None, "rc": None, "ok": False, "err_class": "TRANSIENT", "retryable": True, "stderr_tail": "502", "meta": {"label": "job_progress.transient", "attempt": 1, "max_attempts": 3, "delay_s": 2.0, "message": "502"}})
            evs.append({"ts": f"{ts_base}41.000Z", "mono_s": 41.0, "type": "retry", "state": "RUNNING", "step": "train", "tool": "colab-operator", "op": "job.progress", "argv_redacted": None, "dur_ms": None, "rc": None, "ok": False, "err_class": "TRANSIENT", "retryable": True, "stderr_tail": "502", "meta": {"label": "job_progress.transient", "attempt": 2, "max_attempts": 3, "delay_s": 4.0, "message": "502"}})
            evs.append({"ts": f"{ts_base}45.000Z", "mono_s": 45.0, "type": "swallowed_err", "state": "COLLECTING", "step": None, "tool": "orchestrator", "op": "collect.push_ckpt", "argv_redacted": None, "dur_ms": None, "rc": None, "ok": False, "err_class": "TRANSIENT", "retryable": True, "stderr_tail": "push timeout", "meta": {"location": "collect.push_ckpt", "fallback": "continue", "message": "push timeout"}})
            evs.append({"ts": f"{ts_base}50.000Z", "mono_s": 50.0, "type": "step_tail", "state": "RUNNING", "step": "train", "tool": "remote", "op": "train-a1", "argv_redacted": None, "dur_ms": None, "rc": 1, "ok": False, "err_class": "STEP_FAILED", "retryable": False, "stderr_tail": "ValueError: nan loss", "meta": {"job": "train-a1", "reason": "rc=1", "lines": 1, "step_tail": "ValueError: nan loss"}})
        evs.append({"ts": f"{ts_base}55.000Z", "mono_s": 55.0, "type": "state", "state": final_state, "step": None, "tool": "orchestrator", "op": "transition", "argv_redacted": None, "dur_ms": None, "rc": None, "ok": True, "err_class": None, "retryable": None, "stderr_tail": "", "meta": {}})
        evs.append({"ts": f"{ts_base}55.000Z", "mono_s": 55.0, "type": "run_end", "state": final_state, "step": None, "tool": "orchestrator", "op": "run_end", "argv_redacted": None, "dur_ms": None, "rc": None, "ok": final_state == "DONE", "err_class": "UNKNOWN" if fail_last else None, "retryable": False, "stderr_tail": "", "meta": {"final_state": final_state, "note": "nan loss" if fail_last else "all done", "folded_events": 0}})
        (rdir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8")

    _seed_run("old-111111111111.archived-20261201T000000Z", "old-111111111111", "DONE", "2026-12-01T00:00:", [100.0, 200.0], False)
    _seed_run("mid-222222222222.archived-20261205T000000Z", "mid-222222222222", "FAILED", "2026-12-05T00:00:", [300.0, 12000.0], True)
    _seed_run("cur-333333333333", "cur-333333333333", "FAILED", "2026-12-10T00:00:", [100.0, 500.0, 15000.0], True)

    # Single run diagnose via CLI --json
    r_one = cli_runner.invoke(app, ["diagnose", "cur-333333333333", "--state-dir", str(diag_root), "--json"])
    assert r_one.exit_code == 0, r_one.stdout
    p_one = json.loads(r_one.stdout)
    assert p_one["ok"] is True
    d1 = p_one["data"]
    assert d1["run_key"] == "cur-333333333333"
    assert d1["total_wall_s"] == pytest.approx(55.0, abs=0.1)
    assert any(s["state"] == "RUNNING" and s["pct"] > 50.0 for s in d1["stages"])
    assert d1["subproc_stats"][0]["tool"] == "colab-operator"
    assert d1["subproc_stats"][0]["op"] == "job.progress"
    assert d1["subproc_stats"][0]["count"] == 3
    assert d1["subproc_stats"][0]["p50_ms"] == 500.0
    assert d1["subproc_stats"][0]["max_ms"] == 15000.0
    assert d1["subproc_stats"][0]["failure_rate"] == pytest.approx(1 / 3, abs=0.01)
    assert d1["top_slow_subprocs"][0]["dur_ms"] == 15000.0
    assert d1["retries"]["count"] == 2
    assert d1["swallowed_errors"]["count"] == 1
    assert d1["failure_analysis"]["root_cause"] == "nan loss"
    assert d1["failure_analysis"]["remote_tails"][0]["tail"] == "ValueError: nan loss"

    # Compact summary hard budget (< 20 KB)
    compact = diagnose_run(diag_root / "runs" / "cur-333333333333", max_summary_bytes=DIAGNOSE_SUMMARY_MAX_BYTES)
    assert len(json.dumps(compact, ensure_ascii=False).encode("utf-8")) <= DIAGNOSE_SUMMARY_MAX_BYTES

    # Cross-run `diagnose --all --last 2 --json` (picks newest 2 including archived mid, excludes old)
    r_all = cli_runner.invoke(app, ["diagnose", "--all", "--last", "2", "--state-dir", str(diag_root), "--json"])
    assert r_all.exit_code == 0, r_all.stdout
    p_all = json.loads(r_all.stdout)
    assert p_all["ok"] is True
    da = p_all["data"]
    assert da["runs_analyzed"] == 2
    keys_seen = [r["run_key"] for r in da["runs"]]
    assert keys_seen == ["cur-333333333333", "mid-222222222222"]
    assert da["subproc_summary"]["total_calls"] == 5
    assert da["retries"]["count"] == 4
    assert da["swallowed_errors"]["count"] == 2
    assert len(da["optimization_priorities"]) >= 1

    # Usage & NOT_FOUND error paths for diagnose
    r_missing = cli_runner.invoke(app, ["diagnose", "nope-run", "--state-dir", str(diag_root), "--json"])
    assert r_missing.exit_code == int(ExitCode.NOT_FOUND)
    assert json.loads(r_missing.stdout)["error"]["class"] == "NOT_FOUND"

    r_noargs = cli_runner.invoke(app, ["diagnose", "--state-dir", str(diag_root), "--json"])
    assert r_noargs.exit_code == int(ExitCode.USAGE)

    r_both = cli_runner.invoke(app, ["diagnose", "cur-333333333333", "--all", "--state-dir", str(diag_root), "--json"])
    assert r_both.exit_code == int(ExitCode.USAGE)


def test_2a_custom_dataset_drive_path_skips_hf_and_fails_fast_when_missing(tmp_path: Path) -> None:
    """Decision 2A: kind=dataset with explicit drive_path (or kind=artifact) skips HF API & fails fast with NOT_FOUND (0 CPU VM)."""
    clock, sleep = _make_clock()

    def _forbid_hf(repo_id: str, kind: str, rev: str) -> str:
        raise AssertionError(f"HF API must NOT be called for Drive-backed input: {repo_id} ({kind}@{rev})")

    # 1. Self-built dataset present on Drive -> skips HF API, skips CPU VM, succeeds DONE
    plan_custom = parse_plan_dict(
        {
            "task": "tc-smoke",
            "gpu_priority": ["L4"],
            "cu_budget": 8.0,
            "max_gpu_hours": 1.0,
            "inputs": [
                {
                    "alias": "mini",
                    "kind": "dataset",
                    "id": "tc_wp_1a_mini",
                    "drive_path": "cache/datasets/tc_wp_1a_mini",
                }
            ],
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py --data $MLR_INPUT_mini"}],
        }
    )
    op_hit = RichFakeOperator(gpu_sequence=["L4"])
    bridge_hit = RichFakeBridge(existing_files={"cache/datasets/tc_wp_1a_mini": "hdf5-pack"})
    orch_hit = RunOrchestrator(
        operator=op_hit,  # type: ignore[arg-type]
        bridge=bridge_hit,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "hit",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
        hf_resolver=_forbid_hf,
    )
    res_hit = orch_hit.run(plan_custom)
    assert res_hit["state"] == "DONE"
    assert not any(c["priority"] == ["CPU"] for c in op_hit.acquire_calls)
    st_hit = StateStore.load(tmp_path / "hit" / "runs" / "tc-smoke-aabbccddeeff" / "run_state.json")
    assert st_hit.data["stage0"]["inputs"]["mini"]["drive_path"] == "cache/datasets/tc_wp_1a_mini"

    # 2. Self-built dataset MISSING on Drive -> immediate NOT_FOUND (exit 5), ZERO HF calls, ZERO CPU VM acquire
    op_miss = RichFakeOperator(gpu_sequence=["L4"])
    orch_miss = RunOrchestrator(
        operator=op_miss,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "miss_ds",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
        hf_resolver=_forbid_hf,
    )
    with pytest.raises(RunnerError) as exc_ds:
        orch_miss.run(plan_custom)
    assert exc_ds.value.exit_code == ExitCode.NOT_FOUND
    assert exc_ds.value.error_class == ErrorClass.NOT_FOUND
    assert op_miss.acquire_calls == []

    # 3. Artifact MISSING on Drive -> immediate NOT_FOUND (exit 5), ZERO CPU VM acquire
    plan_art = parse_plan_dict(
        {
            "task": "tc-art",
            "gpu_priority": ["L4"],
            "cu_budget": 8.0,
            "max_gpu_hours": 1.0,
            "inputs": [
                {
                    "alias": "weights",
                    "kind": "artifact",
                    "id": "pretrained-v1",
                    "drive_path": "cache/artifacts/pretrained_v1",
                }
            ],
            "steps": [{"id": "eval", "kind": "eval", "io": "overlap", "cmd": "python eval.py"}],
        }
    )
    op_art = RichFakeOperator(gpu_sequence=["L4"])
    orch_art = RunOrchestrator(
        operator=op_art,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "miss_art",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
        hf_resolver=_forbid_hf,
    )
    with pytest.raises(RunnerError) as exc_art:
        orch_art.run(plan_art)
    assert exc_art.value.exit_code == ExitCode.NOT_FOUND
    assert op_art.acquire_calls == []

    # 4. Disallowed drive_path prefix (e.g. files/datasets/...) rejected at plan parse/validate with GUARDRAIL (exit 8)
    with pytest.raises(RunnerError) as exc_prefix:
        parse_plan_dict(
            {
                "task": "bad-prefix",
                "gpu_priority": ["L4"],
                "cu_budget": 8.0,
                "max_gpu_hours": 1.0,
                "inputs": [
                    {
                        "alias": "mini",
                        "kind": "dataset",
                        "id": "tc_wp_1a",
                        "drive_path": "files/datasets/tc_wp_1a",
                    }
                ],
                "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
            }
        )
    assert exc_prefix.value.exit_code == ExitCode.GUARDRAIL

    # 5. Standard HF dataset WITHOUT drive_path still resolves HF SHA and acquires CPU VM on cache miss
    hf_called: list[tuple[str, str, str]] = []

    def _hf_ok(repo_id: str, kind: str, rev: str) -> str:
        hf_called.append((repo_id, kind, rev))
        return "1234567890abcdef1234567890abcdef12345678"

    plan_hf = parse_plan_dict(
        {
            "task": "hf-ds",
            "gpu_priority": ["T4"],
            "cu_budget": 8.0,
            "max_gpu_hours": 1.0,
            "inputs": [{"alias": "ds", "kind": "dataset", "id": "org/hf-ds", "revision": "main"}],
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )
    op_hf = RichFakeOperator(gpu_sequence=["T4"])
    orch_hf = RunOrchestrator(
        operator=op_hf,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "hf_ds",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
        hf_resolver=_hf_ok,
    )
    assert orch_hf.run(plan_hf)["state"] == "DONE"
    assert hf_called == [("org/hf-ds", "dataset", "main")]
    assert any(c["priority"] == ["CPU"] for c in op_hf.acquire_calls)


# ---------------------------------------------------------------------------
# Skill v0.2 regressions: Windows PermissionError save retry, heartbeat stop
# before terminal mirror, mlr_step tee + empty log_tail fallback, watch_stop retry
# ---------------------------------------------------------------------------


def test_v02_state_save_retries_permission_error_3_times(tmp_path: Path) -> None:
    """StateStore.save() retries os.replace 3 times (50/150/300 ms) on Windows PermissionError."""
    import os as _os

    store = StateStore.create_initial(
        state_path=tmp_path / "runs" / "win5" / "run_state.json",
        run_key="win5",
        task="win5",
        commit_sha="1" * 40,
        commit_short="1" * 12,
        branch="exp/win5",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["L4"],
        cu_budget=10.0,
        max_gpu_hours=1.0,
        step_ids=["s1"],
    )

    real_replace = _os.replace
    attempts = [0]
    sleeps: list[float] = []

    def _flaky_replace(src: Any, dst: Any) -> None:
        attempts[0] += 1
        if attempts[0] <= 3:
            raise PermissionError("[WinError 5] Access is denied")
        real_replace(src, dst)

    with (
        patch("colab_ml_runner.state.os.replace", side_effect=_flaky_replace),
        patch("colab_ml_runner.state.time.sleep", side_effect=sleeps.append),
    ):
        store.save()

    assert attempts[0] == 4
    assert sleeps == [0.05, 0.15, 0.30]

    # Exhausting all 3 retries propagates PermissionError
    sleeps2: list[float] = []
    with (
        patch("colab_ml_runner.state.os.replace", side_effect=PermissionError("[WinError 5] persistent")),
        patch("colab_ml_runner.state.time.sleep", side_effect=sleeps2.append),
    ):
        with pytest.raises(PermissionError):
            store.save()
    assert sleeps2 == [0.05, 0.15, 0.30]


def test_v02_teardown_stops_heartbeat_before_terminal_mirror(tmp_path: Path) -> None:
    """Heartbeat thread MUST be stopped before terminal transition / lock release / _mirror_state upload."""
    from colab_ml_runner.state import HeartbeatHandle

    plan = parse_plan_dict(
        {
            "task": "hbstop",
            "gpu_priority": ["L4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo ok"}],
        }
    )
    timeline: list[str] = []
    orig_hb_stop = HeartbeatHandle.stop

    def _spy_hb_stop(self: HeartbeatHandle) -> None:
        timeline.append("hb.stop")
        orig_hb_stop(self)

    class _TracingBridge(RichFakeBridge):
        def drive_upload(self, local_path: Any, remote_drive_rel: str) -> dict[str, Any]:
            if remote_drive_rel.endswith("run_state.json"):
                timeline.append("mirror.run_state.json")
            return super().drive_upload(local_path, remote_drive_rel)

    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=RichFakeOperator(gpu_sequence=["L4"]),  # type: ignore[arg-type]
        bridge=_TracingBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with patch.object(HeartbeatHandle, "stop", _spy_hb_stop):
        res = orch.run(plan)
    assert res["state"] == "DONE"
    assert "hb.stop" in timeline and "mirror.run_state.json" in timeline
    assert timeline.index("hb.stop") < timeline.index("mirror.run_state.json")


def test_v02_mlr_step_tees_stdout_and_steps_fallback_fetches_nonempty_tail(tmp_path: Path) -> None:
    """mlr_step.py tees step output to stdout (<job_dir>/log); steps.py falls back to VM step log when job_progress tail is empty."""
    import os as _os
    import sys as _sys

    remote_step = Path(__file__).resolve().parents[1] / "src" / "colab_ml_runner" / "remote" / "mlr_step.py"
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    out_dir = tmp_path / "out"
    sub_env = dict(_os.environ)
    sub_env["TOP_SECRET_TOKEN"] = "tok_do_not_leak_v02"

    # 1. Real mlr_step.py run exiting 75 -> stdout (<job_dir>/log) AND step log both receive live output, zero secret leak
    proc = subprocess.run(
        [
            _sys.executable,
            str(remote_step),
            "--step-id",
            "smoke_sat",
            "--cmd",
            f'{_sys.executable} -c "import sys; print(\'epoch 2 ckpt saved\'); print(\'simulated STOP exit 75\', file=sys.stderr); sys.exit(75)"',
            "--cwd",
            str(code_dir),
            "--out-dir",
            str(out_dir),
            "--ckpt-dir",
            str(tmp_path / "ckpt"),
            "--stop-file",
            str(tmp_path / "STOP"),
            "--run-id",
            "r-v02",
            "--attempt",
            "1",
            "--gpu",
            "L4",
            "--session",
            "s-v02",
            "--io-policy",
            "overlap",
            "--env-keys",
            "TOP_SECRET_TOKEN",
        ],
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 75
    assert "epoch 2 ckpt saved" in proc.stdout
    assert "simulated STOP exit 75" in proc.stdout
    assert "exited rc=75 status=stopped" in proc.stdout
    assert "tok_do_not_leak_v02" not in proc.stdout
    step_log_text = (out_dir / "logs" / "smoke_sat.attempt1.log").read_text(encoding="utf-8")
    assert "epoch 2 ckpt saved" in step_log_text
    assert "simulated STOP exit 75" in step_log_text
    assert "tok_do_not_leak_v02" not in step_log_text

    # 2. steps.py fallback: even if job_progress returns log_tail="", fallback exec_code fetches step log tail on exit 75
    plan = parse_plan_dict(
        {
            "task": "tailfb",
            "gpu_priority": ["L4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [
                {
                    "id": "smoke_sat",
                    "kind": "train",
                    "io": "overlap",
                    "cmd": "python smoke.py",
                    "resumable": True,
                    "max_retries": 1,
                }
            ],
        }
    )

    class _EmptyTailFallbackOp(RichFakeOperator):
        def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
            if "MLR_STEP_TAIL_JSON=" in code:
                payload = json.dumps("epoch 2 saved\nSTOP sentinel -> exit 75\n")
                return {"stdout": f"MLR_STEP_TAIL_JSON={payload}\n", "returncode": 0}
            return super().exec_code(session, code, **kwargs)

    op_fb = _EmptyTailFallbackOp(
        gpu_sequence=["L4"],
        progress_script=[
            {"state": "exited", "exit_code": 75, "log_tail": ""},  # attempt 1 -> empty job_progress tail -> fallback!
            {"state": "exited", "exit_code": 0, "log_tail": "epoch 3 done\n"},  # attempt 2 -> succeeds
        ],
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op_fb,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "fb_run",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    diag = diagnose_run(tmp_path / "fb_run" / "runs" / "tailfb-aabbccddeeff")
    tails = diag["failure_analysis"]["remote_tails"]
    assert len(tails) == 1
    assert tails[0]["rc"] == 75
    assert "STOP sentinel -> exit 75" in tails[0]["tail"]


def test_v02_watch_stop_retries_on_transient_timeout(tmp_path: Path) -> None:
    """stop_all_watchers_and_jobs retries transient watch_stop timeout once instead of silently giving up."""
    plan = parse_plan_dict(
        {
            "task": "wretry",
            "gpu_priority": ["L4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo ok"}],
        }
    )

    class _FlakyWatchStopBridge(RichFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.stop_attempts: dict[str, int] = {}

        def watch_stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
            tag = str(kwargs["tag"])
            self.stop_attempts[tag] = self.stop_attempts.get(tag, 0) + 1
            if tag == "mlr-ckpt" and self.stop_attempts[tag] == 1:
                raise RunnerError(
                    ErrorClass.TRANSIENT,
                    "Command timed out after 45s. Connection was lost.",
                    exit_code=ExitCode.TRANSIENT,
                    retryable=True,
                )
            return super().watch_stop(session, **kwargs)

    br = _FlakyWatchStopBridge()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=RichFakeOperator(gpu_sequence=["L4"]),  # type: ignore[arg-type]
        bridge=br,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert br.stop_attempts["mlr-ckpt"] == 2
    diag = diagnose_run(tmp_path / "runs" / "wretry-aabbccddeeff")
    assert diag["retries"]["by_label"].get("watch_stop(mlr-ckpt)") == 1
    assert diag["swallowed_errors"]["count"] == 0


def test_v02_diagnose_root_cause_is_none_when_not_failed_even_with_retried_subproc(tmp_path: Path) -> None:
    """When state == DONE or failed == False, failure_analysis.root_cause must be None even if an earlier retried subproc failed."""
    for state_name in ("DONE", "TEARDOWN"):
        rdir = tmp_path / "runs" / f"ok-{state_name.lower()}"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "run_state.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "run_key": f"ok-{state_name.lower()}",
                    "task": "dryrun",
                    "state": state_name,
                    "state_history": [
                        {"state": "INIT", "ts": "2026-12-10T11:00:00Z", "note": "init"},
                        {"state": state_name, "ts": "2026-12-10T12:00:00Z", "note": "all steps completed"},
                    ],
                    "gpu_history": ["L4"],
                    "steps": {"s1": {"status": "done", "attempts": 1, "gpu": "L4", "last_error": None}},
                    "cu": {"budget": 6.0, "consumed_total": 1.0, "tripped": False},
                }
            ),
            encoding="utf-8",
        )
        evs = [
            {
                "ts": "2026-12-10T11:50:00.000Z",
                "mono_s": 100.0,
                "type": "subproc",
                "state": "COLLECTING",
                "step": None,
                "tool": "colab-drive-bridge",
                "op": "watch.stop",
                "argv_redacted": ["colab-drive-bridge", "watch", "stop"],
                "dur_ms": 45280.0,
                "rc": 6,
                "ok": False,
                "err_class": "TRANSIENT",
                "retryable": True,
                "stderr_tail": "RuntimeError: Connection was lost.",
                "meta": {},
            },
            {
                "ts": "2026-12-10T11:50:00.005Z",
                "mono_s": 100.005,
                "type": "retry",
                "state": "COLLECTING",
                "step": None,
                "tool": "orchestrator",
                "op": "watch_stop(mlr-ckpt)",
                "argv_redacted": None,
                "dur_ms": None,
                "rc": None,
                "ok": False,
                "err_class": "TRANSIENT",
                "retryable": True,
                "stderr_tail": "Connection was lost.",
                "meta": {"label": "watch_stop(mlr-ckpt)", "attempt": 1, "max_attempts": 2, "delay_s": 2.0, "message": "Connection was lost."},
            },
            {
                "ts": "2026-12-10T11:50:06.000Z",
                "mono_s": 106.0,
                "type": "subproc",
                "state": "COLLECTING",
                "step": None,
                "tool": "colab-drive-bridge",
                "op": "watch.stop",
                "argv_redacted": ["colab-drive-bridge", "watch", "stop"],
                "dur_ms": 4200.0,
                "rc": 0,
                "ok": True,
                "err_class": None,
                "retryable": None,
                "stderr_tail": "",
                "meta": {},
            },
        ]
        (rdir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8")
        rep = diagnose_run(rdir)
        assert rep["failure_analysis"]["failed"] is False
        assert rep["failure_analysis"]["root_cause"] is None
        assert rep["retries"]["count"] == 1
        assert rep["retries"]["by_label"] == {"watch_stop(mlr-ckpt)": 1}

    # On a genuinely FAILED run, unrecovered failure takes precedence over an earlier recovered retry
    fdir = tmp_path / "runs" / "failed-unrec"
    fdir.mkdir(parents=True, exist_ok=True)
    (fdir / "run_state.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "run_key": "failed-unrec",
                "task": "dryrun",
                "state": "FAILED",
                "state_history": [{"state": "FAILED", "ts": "2026-12-10T12:00:00Z", "note": ""}],
                "steps": {},
                "cu": {},
            }
        ),
        encoding="utf-8",
    )
    fevs = [
        {"ts": "2026-12-10T11:50:00.000Z", "mono_s": 10.0, "type": "subproc", "state": "COLLECTING", "step": None, "tool": "colab-drive-bridge", "op": "watch.stop", "argv_redacted": [], "dur_ms": 45000.0, "rc": 6, "ok": False, "err_class": "TRANSIENT", "retryable": True, "stderr_tail": "early blip", "meta": {}},
        {"ts": "2026-12-10T11:50:05.000Z", "mono_s": 15.0, "type": "subproc", "state": "COLLECTING", "step": None, "tool": "colab-drive-bridge", "op": "watch.stop", "argv_redacted": [], "dur_ms": 3000.0, "rc": 0, "ok": True, "err_class": None, "retryable": None, "stderr_tail": "", "meta": {}},
        {"ts": "2026-12-10T11:51:00.000Z", "mono_s": 70.0, "type": "subproc", "state": "COLLECTING", "step": None, "tool": "colab-drive-bridge", "op": "push", "argv_redacted": [], "dur_ms": 5000.0, "rc": 1, "ok": False, "err_class": "UNKNOWN", "retryable": False, "stderr_tail": "disk quota full", "meta": {}},
    ]
    (fdir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in fevs) + "\n", encoding="utf-8")
    frep = diagnose_run(fdir)
    assert frep["failure_analysis"]["failed"] is True
    assert "colab-drive-bridge.push" in (frep["failure_analysis"]["root_cause"] or "")
    assert "early blip" not in (frep["failure_analysis"]["root_cause"] or "")


def test_v02_teardown_persists_terminal_state_before_drive_mirror_and_skips_parallel_vm_settle(tmp_path: Path) -> None:
    """Local run_state.json transitions TEARDOWN -> DONE & saves BEFORE Drive mirror/diagnostics, and fast-paths parallel-VM settle."""
    plan = parse_plan_dict(
        {
            "task": "tdorder",
            "gpu_priority": ["L4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo ok"}],
        }
    )

    # 1. Inspect local run_state.json right when _mirror_state calls drive_upload -> must ALREADY be DONE & unlocked,
    #    even when drive_upload raises a stall/error!
    observed_disk_state_during_mirror: list[dict[str, Any]] = []

    class _InspectAndFailMirrorBridge(RichFakeBridge):
        def drive_upload(self, local_path: Any, remote_drive_rel: str) -> dict[str, Any]:
            if remote_drive_rel.endswith("run_state.json"):
                disk_data = json.loads(Path(local_path).read_text(encoding="utf-8"))
                observed_disk_state_during_mirror.append(disk_data)
                raise RuntimeError("simulated Drive mirror hang/failure")
            return super().drive_upload(local_path, remote_drive_rel)

    # Also verify parallel external VMs (active_assignments=2, rate_per_hr=0.16) skip 10-min settle_usage polling
    class _ParallelVmsOperator(RichFakeOperator):
        def __init__(self) -> None:
            super().__init__(gpu_sequence=["L4"])
            self.stopped_seen = False
            self.usage_calls_after_stop = 0

        def stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
            self.stopped_seen = True
            self.stopped_sessions.append(session)
            return {
                "session": session,
                "stopped": True,
                "verified": True,
                "usage_after": {"balance": 2207.35, "rate_per_hr": 0.16, "active_assignments": 2},
            }

        def usage(self) -> dict[str, Any]:
            if self.stopped_seen:
                self.usage_calls_after_stop += 1
            return {"balance": 2207.35, "rate_per_hr": 0.16, "active_assignments": 2}

    op_par = _ParallelVmsOperator()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op_par,  # type: ignore[arg-type]
        bridge=_InspectAndFailMirrorBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "par",
        poll_interval_s=0.0,
        settle_poll_s=60.0,
        settle_max_wait_s=600.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert op_par.usage_calls_after_stop == 0  # skipped hopeless 600s zero-rate wait!
    assert len(observed_disk_state_during_mirror) == 1
    assert observed_disk_state_during_mirror[0]["state"] == "DONE"
    assert observed_disk_state_during_mirror[0]["teardown"]["done"] is True
    assert observed_disk_state_during_mirror[0]["lock"]["pid"] is None

    final_disk = StateStore.load(tmp_path / "par" / "runs" / "tdorder-aabbccddeeff" / "run_state.json")
    assert final_disk.state == RunState.DONE

    # 2. Transient usage() error inside settle_usage must NOT leave local run_state.json stuck in TEARDOWN
    class _SettleFailOperator(RichFakeOperator):
        def __init__(self) -> None:
            super().__init__(gpu_sequence=["L4"])
            self.stopped_seen = False

        def stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
            self.stopped_seen = True
            return super().stop(session, **kwargs)

        def usage(self) -> dict[str, Any]:
            if self.stopped_seen:
                raise RunnerError(ErrorClass.TRANSIENT, "usage transient during settle", exit_code=ExitCode.TRANSIENT, retryable=True)
            return super().usage()

    orch2 = RunOrchestrator(
        operator=_SettleFailOperator(),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "settle_err",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res2 = orch2.run(plan)
    assert res2["state"] == "DONE"
    assert res2["teardown"]["done"] is True
    diag2 = diagnose_run(tmp_path / "settle_err" / "runs" / "tdorder-aabbccddeeff")
    assert diag2["failure_analysis"]["failed"] is False
    assert diag2["failure_analysis"]["root_cause"] is None
    assert "teardown.settle_usage" in diag2["swallowed_errors"]["by_location"]
