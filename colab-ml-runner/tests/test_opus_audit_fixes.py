"""Comprehensive regression tests for Opus #33 audit fixes (P0-1, P1-1..P1-7, P2, S1, S4, B9 window exhaustion)."""

from __future__ import annotations

import atexit
import io
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from colab_ml_runner.adapters.operator import OperatorAdapter
from colab_ml_runner.cli import app
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.ledger import CULedger
from colab_ml_runner.plan import parse_plan_dict
from colab_ml_runner.stages import RunOrchestrator
from colab_ml_runner.state import RunState, StateStore, utc_now_iso
from colab_ml_runner.steps import check_rclone_idle

from test_orchestrator_flows import MockGit, RichFakeBridge, RichFakeOperator, _make_clock

REPO_ROOT = Path(__file__).resolve().parents[1]
REMOTE_STEP = REPO_ROOT / "src" / "colab_ml_runner" / "remote" / "mlr_step.py"


class SessionAwareBridge(RichFakeBridge):
    """Tracks watchers per session; pause on a session without that watcher fails like real bridge (exit 1)."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.watchers: dict[str, set[str]] = {}

    def watch_start(self, session: str, **kw: Any) -> dict[str, Any]:
        self.watchers.setdefault(session, set()).add(kw["tag"])
        self.calls.append(("watch_start", (session, kw["tag"])))
        return {"ok": True}

    def watch_pause(self, session: str, **kw: Any) -> dict[str, Any]:
        if kw["tag"] not in self.watchers.get(session, set()):
            raise RunnerError(ErrorClass.UNKNOWN, f"No job {kw['tag']!r} found.", exit_code=ExitCode.UNKNOWN)
        self.calls.append(("watch_pause", (session, kw["tag"])))
        return {"state": "paused"}


def _two_step_plan(task: str = "probe"):
    return parse_plan_dict(
        {
            "task": task,
            "gpu_priority": ["H100", "A100"],
            "cu_budget": 60.0,
            "max_gpu_hours": 6.0,
            "steps": [
                {"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "resumable": True},
                {"id": "bench", "kind": "bench_latency", "io": "quiet", "cmd": "python bench.py"},
            ],
        }
    )


# --- P0-1: Preemption resets executor watcher/prefetch state & quiet mode tolerates missing watcher ---
def test_p0_1_preemption_restarts_watchers_on_new_session(tmp_path: Path) -> None:
    op = RichFakeOperator(
        gpu_sequence=["H100", "A100"],
        progress_script=[
            {"state": "running"},
            RunnerError(ErrorClass.NOT_FOUND, "Session lost (404)", exit_code=ExitCode.NOT_FOUND),
            {"state": "exited", "exit_code": 0},
            {"state": "exited", "exit_code": 0},
        ],
    )
    bridge = SessionAwareBridge(existing_files={"ckpt/probe-aabbccddeeff": "ckpt"})
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(_two_step_plan())
    assert "mlr-probe-a1" in bridge.watchers
    assert "mlr-probe-a2" in bridge.watchers
    assert res["state"] == "DONE"


# --- P1-1: Resume in PROVISIONING with live session re-runs idempotent _provision_vm ---
def test_p1_1_resume_provisioning_alive_reruns_provision(tmp_path: Path) -> None:
    plan = _two_step_plan()
    run_key = "probe-aabbccddeeff"
    st = StateStore.create_initial(
        state_path=tmp_path / "runs" / run_key / "run_state.json",
        run_key=run_key,
        task="probe",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/probe",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["H100"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train", "bench"],
    )
    st.data["state"] = RunState.PROVISIONING.value
    st.data["lock"] = {"pid": None, "host": None, "heartbeat_at": None}
    st.data["stage0"].update(
        status="done",
        code_snapshot={"drive_path": f"runs/{run_key}/code/c.tar", "sha256": "d" * 64},
    )
    st.data["current"] = {
        "attempt": 1,
        "session": "mlr-probe-a1",
        "gpu": "H100",
        "run_id": "probe-H100-aabbccddeeff",
        "active_job": None,
        "active_step": None,
    }
    st.data["attempts"].append(
        {
            "attempt": 1,
            "session": "mlr-probe-a1",
            "gpu": "H100",
            "acquired_at": utc_now_iso(),
            "released_at": None,
            "end_reason": None,
            "cu_before": 1000.0,
            "cu_after": None,
            "official_rate_per_hr": 10.0,
        }
    )
    st.save()

    op = RichFakeOperator(live_sessions=[{"name": "mlr-probe-a1"}])
    uploads: list[str] = []
    orig = op.upload_text_file

    def _up(session: str, remote_path: str, content: str, **kw: Any):
        uploads.append(remote_path)
        return orig(session, remote_path, content, **kw)

    op.upload_text_file = _up  # type: ignore[assignment]
    bridge = RichFakeBridge()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan, resume_state=st)
    assert res["state"] == "DONE"
    assert "/content/mlr/mlr_step.py" in uploads
    assert any(c == ("bootstrap", "mlr-probe-a1") for c in bridge.calls)


# --- P1-2: New run refuses non-terminal run_key (exit 8) & archives terminal run_key ---
def test_p1_2_new_run_refuses_non_terminal_and_archives_terminal(tmp_path: Path) -> None:
    plan = _two_step_plan()
    run_key = "probe-aabbccddeeff"
    sp = tmp_path / "runs" / run_key / "run_state.json"
    st = StateStore.create_initial(
        state_path=sp,
        run_key=run_key,
        task="probe",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/probe",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["H100"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["train", "bench"],
    )
    st.data["state"] = RunState.RUNNING.value
    st.save()

    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=RichFakeOperator(),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with pytest.raises(RunnerError) as exc:
        orch.run(plan)
    assert exc.value.exit_code == ExitCode.GUARDRAIL
    assert "resume" in exc.value.message.lower()

    # Now mark existing run DONE and seed old ledger; new run should archive old dir and succeed
    st.data["state"] = RunState.DONE.value
    st.save()
    (sp.parent / "cu_ledger.jsonl").write_text('{"event":"old"}\n', encoding="utf-8")

    res = orch.run(plan)
    assert res["state"] == "DONE"
    archived = list((tmp_path / "runs").glob(f"{run_key}.archived-*"))
    assert len(archived) == 1
    assert (archived[0] / "cu_ledger.jsonl").read_text(encoding="utf-8") == '{"event":"old"}\n'
    new_ledger = (sp.parent / "cu_ledger.jsonl").read_text(encoding="utf-8")
    assert '{"event":"old"}' not in new_ledger


# --- P1-3: job_kill timeout = grace + 180 & soft-abort timeout still reaches COLLECTING -> ABORTED ---
def test_p1_3_job_kill_timeout_and_soft_abort_timeout_reaches_aborted(tmp_path: Path) -> None:
    seen_timeouts: list[float] = []

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_timeouts.append(float(kwargs["timeout"]))
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, "cmd": "job.kill", "data": {"killed": True}, "duration_s": 0.1}), stderr=""
        )

    adapter = OperatorAdapter(runner=_run)
    adapter.job_kill(session="s1", job="j1", grace="600s")
    adapter.job_kill(session="s1", job="j1", grace="10m")
    assert seen_timeouts == [780.0, 780.0]

    # End-to-end: soft budget-abort triggers job_kill which times out -> still reaches COLLECTING & ABORTED
    plan = parse_plan_dict(
        {
            "task": "softto",
            "gpu_priority": ["H100"],
            "cu_budget": 10.0,
            "max_gpu_hours": 6.0,
            "steps": [{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )

    class _TimeoutKillOperator(RichFakeOperator):
        def job_kill(self, **kwargs: Any) -> dict[str, Any]:
            self.killed_jobs.append(kwargs)
            raise RunnerError(ErrorClass.TRANSIENT, "job_kill timed out", exit_code=ExitCode.TRANSIENT)

    op = _TimeoutKillOperator(
        progress_script=[{"state": "running"}],
        usage_script=[
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
            {"balance": 990.4, "rate_per_hr": 10.0, "active_assignments": 1},  # 9.6/10 -> 96% soft_stop
            {"balance": 990.0, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 990.0, "rate_per_hr": 0.0, "active_assignments": 0},
        ],
    )
    bridge = RichFakeBridge()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "ABORTED"
    assert res["teardown"]["collected"] is True
    assert len(op.killed_jobs) == 1


# --- P1-4: Secret rejection in step.env, env_from_local via --env-file, and full redaction in mlr_step ---
def test_p1_4_secret_rejection_env_file_and_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Suspicious secret key in step.env rejected with GUARDRAIL (exit 8)
    for bad_key in ("HF_TOKEN", "WANDB_API_KEY", "MY_SECRET", "DB_PASSWORD"):
        with pytest.raises(RunnerError) as exc:
            parse_plan_dict(
                {
                    "task": "sec",
                    "gpu_priority": ["T4"],
                    "cu_budget": 10.0,
                    "max_gpu_hours": 1.0,
                    "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi", "env": {bad_key: "val"}}],
                }
            )
        assert exc.value.exit_code == ExitCode.GUARDRAIL

    # 2. OperatorAdapter.job_launch uses --env-file (never --env K=V on CLI) and deletes temp file in finally
    captured_argv: list[list[str]] = []
    captured_env_file_content: list[str] = []
    captured_env_file_path: list[Path] = []

    def _run_launch(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_argv.append(list(argv))
        assert "--env" not in argv
        assert "--env-file" in argv
        p = Path(argv[argv.index("--env-file") + 1])
        captured_env_file_path.append(p)
        captured_env_file_content.append(p.read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, "cmd": "job.launch", "data": {"job": "j1", "pgid": 1}, "duration_s": 0.1}), stderr=""
        )

    adapter = OperatorAdapter(runner=_run_launch)
    adapter.job_launch(session="s1", job="j1", cmd="echo hi", env={"HF_TOKEN": "hf_secret_123", "FOO": "bar"})
    assert "hf_secret_123" not in " ".join(captured_argv[0])
    assert "HF_TOKEN=hf_secret_123" in captured_env_file_content[0]
    assert not captured_env_file_path[0].exists()

    # 3. mlr_step.py redacts ALL --env-keys values (even non-secret keys like CUSTOM_TAG) as "***"
    out_dir = tmp_path / "out"
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    sub_env = dict(os.environ)
    sub_env["CUSTOM_TAG"] = "plain_value_must_redact"
    sub_env["HF_TOKEN"] = "hf_super_secret"
    proc = subprocess.run(
        [
            sys.executable,
            str(REMOTE_STEP),
            "--step-id",
            "s1",
            "--cmd",
            f'{sys.executable} -c "import os; assert os.environ[\'CUSTOM_TAG\'] == \'plain_value_must_redact\'"',
            "--cwd",
            str(code_dir),
            "--out-dir",
            str(out_dir),
            "--ckpt-dir",
            str(tmp_path / "ckpt"),
            "--stop-file",
            str(tmp_path / "STOP"),
            "--run-id",
            "r1",
            "--attempt",
            "1",
            "--gpu",
            "T4",
            "--session",
            "s",
            "--io-policy",
            "overlap",
            "--env-keys",
            "CUSTOM_TAG,HF_TOKEN",
        ],
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    marker = json.loads((out_dir / "steps" / "s1.json").read_text(encoding="utf-8"))
    assert marker["env"]["CUSTOM_TAG"] == "***"
    assert marker["env"]["HF_TOKEN"] == "***"
    log_text = (out_dir / "logs" / "s1.attempt1.log").read_text(encoding="utf-8")
    assert "plain_value_must_redact" not in log_text
    assert "hf_super_secret" not in log_text

    # 4. env_from_local missing in os.environ fails with GUARDRAIL
    plan = parse_plan_dict(
        {
            "task": "locenv",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi", "env_from_local": ["MISSING_SECRET_XYZ"]}],
        }
    )
    monkeypatch.delenv("MISSING_SECRET_XYZ", raising=False)
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=RichFakeOperator(),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "loc",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with pytest.raises(RunnerError) as exc2:
        orch.run(plan)
    assert exc2.value.exit_code == ExitCode.GUARDRAIL


# --- P1-5 & S1: Local HF resolution with HF_TOKEN, no silent fallback to 'main', cache pre-check, real bytes ---
def test_p1_5_s1_local_hf_resolution_cache_precheck_and_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    resolved_sha = "abcdef0123456789abcdef0123456789abcdef01"
    seen_headers: list[dict[str, str]] = []

    class _FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    class _FakeOpener:
        def open(self, req: Any, timeout: float = 30.0) -> _FakeResp:
            seen_headers.append(dict(req.header_items()))
            return _FakeResp(json.dumps({"sha": resolved_sha}).encode("utf-8"))

    monkeypatch.setenv("HF_TOKEN", "hf_local_test_tok")
    plan = parse_plan_dict(
        {
            "task": "s1test",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "inputs": [{"alias": "m1", "kind": "model", "id": "org/priv-model", "revision": "main"}],
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )

    # 1. Cache miss -> downloads on CPU VM and records actual non-zero bytes (4096 from RichFakeOperator)
    op = RichFakeOperator(gpu_sequence=["T4"])
    bridge = RichFakeBridge()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "miss",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with patch("urllib.request.build_opener", return_value=_FakeOpener()):
        res = orch.run(plan)
    assert res["state"] == "DONE"
    assert any(h.get("Authorization") == "Bearer hf_local_test_tok" for h in seen_headers)
    st = StateStore.load(tmp_path / "miss" / "runs" / "s1test-aabbccddeeff" / "run_state.json")
    assert st.data["stage0"]["inputs"]["m1"]["revision_sha"] == resolved_sha
    assert st.data["stage0"]["inputs"]["m1"]["drive_path"] == f"cache/hf/org__priv-model@{resolved_sha[:12]}"
    assert st.data["stage0"]["inputs"]["m1"]["bytes"] == 4096

    # 2. Cache hit using resolved SHA -> skips CPU VM acquire completely
    op_hit = RichFakeOperator(gpu_sequence=["T4"])
    bridge_hit = RichFakeBridge(existing_files={f"cache/hf/org__priv-model@{resolved_sha[:12]}": "cached"})
    orch_hit = RunOrchestrator(
        operator=op_hit,  # type: ignore[arg-type]
        bridge=bridge_hit,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "hit",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with patch("urllib.request.build_opener", return_value=_FakeOpener()):
        res_hit = orch_hit.run(plan)
    assert res_hit["state"] == "DONE"
    assert not any(c["priority"] == ["CPU"] for c in op_hit.acquire_calls)

    # 3. Unresolvable revision (404) fails instead of falling back to 'main'
    class _Fail404Opener:
        def open(self, req: Any, timeout: float = 30.0) -> Any:
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

    orch_404 = RunOrchestrator(
        operator=RichFakeOperator(),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "err404",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with patch("urllib.request.build_opener", return_value=_Fail404Opener()):
        with pytest.raises(RunnerError) as exc:
            orch_404.run(plan)
    assert exc.value.exit_code == ExitCode.NOT_FOUND


# --- P1-6: Stopped (T state) rclone processes are treated as idle ---
def test_p1_6_stopped_rclone_treated_as_idle() -> None:
    class _StoppedRcloneOp:
        def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
            return {"stdout": "RCLONE_PIDS=1234:T 5678:Z\n", "returncode": 0}

    class _ActiveRcloneOp:
        def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
            return {"stdout": "RCLONE_PIDS=1234:R\n", "returncode": 0}

    assert check_rclone_idle(_StoppedRcloneOp(), "s1") is True  # type: ignore[arg-type]
    assert check_rclone_idle(_ActiveRcloneOp(), "s1") is False  # type: ignore[arg-type]


# --- P1-7: Cooperative ABORT sentinel & abort CLI lock protection ---
def test_p1_7_cooperative_abort_sentinel_and_cli_lock_guard(tmp_path: Path) -> None:
    # 1. CLI `abort` writes ABORT sentinel and refuses destructive stop when live lock is held (unless --force)
    run_key = "ab-aabbccddeeff"
    sp = tmp_path / "runs" / run_key / "run_state.json"
    st = StateStore.create_initial(
        state_path=sp,
        run_key=run_key,
        task="ab",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/ab",
        dirty=False,
        patch_sha256=None,
        plan_sha256="a" * 64,
        gpu_priority=["T4"],
        cu_budget=10.0,
        max_gpu_hours=1.0,
        step_ids=["s1"],
    )
    st.data["state"] = RunState.RUNNING.value
    st.data["lock"] = {"pid": 99999, "host": "other-live-host", "heartbeat_at": utc_now_iso()}
    st.data["current"] = {"attempt": 1, "session": "mlr-ab-a1", "gpu": "T4", "run_id": "ab-T4-aabbccddeeff", "active_job": "s1-a1", "active_step": "s1"}
    st.save()

    runner = CliRunner()
    with patch("colab_ml_runner.cli.OperatorAdapter.stop") as mock_stop:
        res = runner.invoke(app, ["abort", run_key, "--state-dir", str(tmp_path), "--json"])
    assert res.exit_code == int(ExitCode.GUARDRAIL)
    mock_stop.assert_not_called()
    assert (sp.parent / "ABORT").is_file()

    # With --force, abort proceeds
    with patch("colab_ml_runner.cli.OperatorAdapter.job_kill", return_value={"killed": True}), \
         patch("colab_ml_runner.cli.OperatorAdapter.stop", return_value={"stopped": True, "verified": True}):
        res_force = runner.invoke(app, ["abort", run_key, "--force", "--state-dir", str(tmp_path), "--json"])
    assert res_force.exit_code == 0, res_force.stdout
    assert StateStore.load(sp).state == RunState.ABORTED

    # 2. Main loop checks ABORT sentinel and soft-stops cleanly -> COLLECTING -> TEARDOWN -> ABORTED
    plan = parse_plan_dict(
        {
            "task": "coop",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    run_dir2 = tmp_path / "coop" / "runs" / "coop-aabbccddeeff"

    class _WriteAbortOnProgressOp(RichFakeOperator):
        def job_progress(self, **kwargs: Any) -> dict[str, Any]:
            (run_dir2 / "ABORT").write_text("abort\n", encoding="utf-8")
            return {"state": "running"}

    op2 = _WriteAbortOnProgressOp(gpu_sequence=["T4"])
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op2,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "coop",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res2 = orch.run(plan)
    assert res2["state"] == "ABORTED"
    assert len(op2.killed_jobs) == 1


# --- P2 items: lock released after terminal transition, TEARDOWN resume preserves DONE, atexit on fail, Stage 0 finally, usage() fallback, CODE_EXTRACT_OK ---
def test_p2_terminal_lock_released_and_teardown_resume_preserves_done(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "p2lock",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=RichFakeOperator(gpu_sequence=["T4"]),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    st = StateStore.load(tmp_path / "runs" / "p2lock-aabbccddeeff" / "run_state.json")
    assert st.data["lock"]["pid"] is None
    assert st.data["lock"]["heartbeat_at"] is None

    # Resume completing TEARDOWN with collected=True -> DONE
    sp2 = tmp_path / "td" / "runs" / "p2lock-aabbccddeeff" / "run_state.json"
    st2 = StateStore.create_initial(
        state_path=sp2,
        run_key="p2lock-aabbccddeeff",
        task="p2lock",
        commit_sha="a" * 40,
        commit_short="aabbccddeeff",
        branch="exp/p2",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["T4"],
        cu_budget=10.0,
        max_gpu_hours=1.0,
        step_ids=["s1"],
    )
    st2.data["state"] = RunState.TEARDOWN.value
    st2.data["teardown"]["collected"] = True
    st2.data["lock"] = {"pid": None, "host": None, "heartbeat_at": None}
    st2.data["current"] = {"attempt": 1, "session": "mlr-p2lock-a1", "gpu": "T4", "run_id": "p2lock-T4-aabbccddeeff", "active_job": None, "active_step": None}
    st2.save()

    orch2 = RunOrchestrator(
        operator=RichFakeOperator(gpu_sequence=["T4"]),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "td",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res2 = orch2.run(plan, resume_state=st2)
    assert res2["state"] == "DONE"


def test_p2_stage0_finally_does_not_mask_original_error_and_missing_code_extract_ok(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "s0mask",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "inputs": [{"alias": "m1", "kind": "model", "id": "org/m1", "revision": "1" * 40}],
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )

    class _ExplodingFinallyOp(RichFakeOperator):
        def job_wait(self, **kwargs: Any) -> dict[str, Any]:
            raise RunnerError(ErrorClass.UNKNOWN, "ORIGINAL_STAGE0_FAILURE", exit_code=ExitCode.UNKNOWN)

        def stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("STOP_EXPLODED")

        def usage(self) -> dict[str, Any]:
            if self.acquire_calls:
                raise RuntimeError("USAGE_EXPLODED")
            return {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0}

    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=_ExplodingFinallyOp(),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "mask",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with pytest.raises(RunnerError, match="ORIGINAL_STAGE0_FAILURE"):
        orch.run(plan)

    # Missing CODE_EXTRACT_OK marker raises RunnerError
    plan2 = parse_plan_dict(
        {
            "task": "noextract",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )

    class _NoMarkerOp(RichFakeOperator):
        def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
            return {"stdout": "silent failure\n", "returncode": 0}

    orch2 = RunOrchestrator(
        operator=_NoMarkerOp(),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "nomarker",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        max_provisioning_retries=0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with pytest.raises(RunnerError, match="CODE_EXTRACT_OK"):
        orch2.run(plan2)


def test_p2_usage_failure_records_warning_and_rate_fallback_trips_budget(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "ufail",
            "gpu_priority": ["H100"],
            "cu_budget": 5.0,
            "max_gpu_hours": 6.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py"}],
        }
    )
    t = [0.0]

    def clk() -> float:
        return t[0]

    def slp(s: float) -> None:
        t[0] += 3600.0  # 1 hour -> at 10 CU/hr = 10 CU > 5 CU budget

    class _UsageFailsDuringRunOp(RichFakeOperator):
        def __init__(self) -> None:
            super().__init__(gpu_sequence=["H100"], progress_script=[{"state": "running"}, {"state": "running"}])
            self._usage_calls = 0

        def usage(self) -> dict[str, Any]:
            self._usage_calls += 1
            # Calls 1-2 are preflight + acquire_start; call 3-4 fail during running; later calls succeed in teardown
            if self._usage_calls in (3, 4):
                raise RunnerError(ErrorClass.TRANSIENT, "usage 503", exit_code=ExitCode.TRANSIENT)
            return {"balance": 990.0, "rate_per_hr": 0.0, "active_assignments": 0}

    warnings: list[str] = []
    orch = RunOrchestrator(
        operator=_UsageFailsDuringRunOp(),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=3600.0,
        settle_poll_s=0.0,
        sleep_fn=slp,
        clock_fn=clk,
        status_callback=warnings.append,
    )
    res = orch.run(plan)
    assert res["state"] == "ABORTED"
    assert any("usage() failed" in w for w in warnings)
    ledger = CULedger(tmp_path / "runs" / "ufail-aabbccddeeff" / "cu_ledger.jsonl", "ufail-aabbccddeeff")
    assert any("usage_failed" in str(ev.get("note") or "") for ev in ledger.read_events())


def test_p2_atexit_kept_registered_when_teardown_fails(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "atx",
            "gpu_priority": ["T4"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "echo hi"}],
        }
    )

    class _UnverifiedStopOp(RichFakeOperator):
        def stop(self, session: str, **kwargs: Any) -> dict[str, Any]:
            return {"session": session, "stopped": False, "verified": False}

    registered: list[Any] = []
    unregistered: list[Any] = []
    orig_reg = atexit.register
    orig_unreg = atexit.unregister
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=_UnverifiedStopOp(),  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    with patch("colab_ml_runner.stages.atexit.register", side_effect=lambda fn: registered.append(fn)), \
         patch("colab_ml_runner.stages.atexit.unregister", side_effect=lambda fn: unregistered.append(fn)):
        with pytest.raises(RunnerError, match="TEARDOWN FAILED"):
            orch.run(plan)
    assert len(registered) == 1
    assert len(unregistered) == 0


# --- S4: manifest reads io_quiet_verified from persisted marker metadata, never inferred ---
def test_s4_manifest_reads_io_quiet_verified_from_marker(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "s4test",
            "gpu_priority": ["H100"],
            "cu_budget": 10.0,
            "max_gpu_hours": 1.0,
            "steps": [{"id": "bench", "kind": "bench_latency", "io": "quiet", "cmd": "python bench.py"}],
        }
    )
    # Seed remote marker with io_quiet_verified=False even though step.io == "quiet"
    marker_rel = "outputs/s4test-aabbccddeeff/steps/bench.json"
    bridge = RichFakeBridge(
        existing_files={
            marker_rel: json.dumps({"status": "done", "io_quiet_verified": False}),
        }
    )
    uploaded_meta: list[dict[str, Any]] = []
    op = RichFakeOperator(gpu_sequence=["H100"])
    orig_upload = op.upload_text_file

    def _cap_upload(session: str, remote_path: str, content: str, **kw: Any) -> dict[str, Any]:
        if remote_path.endswith("manifest_meta.json"):
            uploaded_meta.append(json.loads(content))
        return orig_upload(session, remote_path, content, **kw)

    op.upload_text_file = _cap_upload  # type: ignore[assignment]
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert len(uploaded_meta) == 1
    assert uploaded_meta[0]["steps"][0]["io_policy"] == "quiet"
    assert uploaded_meta[0]["steps"][0]["io_quiet_verified"] is False


# --- B9 window exhaustion: session gone -> preempted (re-acquires); session alive -> raises TRANSIENT ---
def test_b9_transient_window_exhaustion_distinguishes_preemption_vs_network(tmp_path: Path) -> None:
    plan = parse_plan_dict(
        {
            "task": "b9win",
            "gpu_priority": ["H100", "A100"],
            "cu_budget": 10.0,
            "max_gpu_hours": 6.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python train.py", "resumable": True}],
        }
    )
    t_err = RunnerError(ErrorClass.TRANSIENT, "502 Bad Gateway", exit_code=ExitCode.TRANSIENT, retryable=True)

    # 1. Window exhausted + session gone -> treated as preemption -> re-acquires A100 -> DONE
    clock1, sleep1 = _make_clock()
    op_gone = RichFakeOperator(
        gpu_sequence=["H100", "A100"],
        live_sessions=[],  # session gone!
        progress_script=[t_err, t_err, t_err, {"state": "exited", "exit_code": 0}],
    )
    orch_gone = RunOrchestrator(
        operator=op_gone,  # type: ignore[arg-type]
        bridge=RichFakeBridge(existing_files={"ckpt/b9win-aabbccddeeff": "ckpt"}),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "gone",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        max_transient_s=100.0,
        sleep_fn=sleep1,
        clock_fn=clock1,
    )
    res_gone = orch_gone.run(plan)
    assert res_gone["state"] == "DONE"
    assert res_gone["gpu_history"] == ["H100", "A100"]

    # 2. Window exhausted + session still alive -> P0-2 positive-evidence: long backoff + control_stall warning, recovers cleanly
    clock2, sleep2 = _make_clock()
    op_alive = RichFakeOperator(
        gpu_sequence=["H100"],
        live_sessions=[{"name": "mlr-b9win-a1"}],  # still alive!
        progress_script=[t_err, t_err, t_err, {"state": "exited", "exit_code": 0}],
    )
    alerts: list[str] = []
    orch_alive = RunOrchestrator(
        operator=op_alive,  # type: ignore[arg-type]
        bridge=RichFakeBridge(),  # type: ignore[arg-type]
        git=MockGit(),  # type: ignore[arg-type]
        state_root=tmp_path / "alive",
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        max_transient_s=100.0,
        sleep_fn=sleep2,
        clock_fn=clock2,
        status_callback=alerts.append,
    )
    res_alive = orch_alive.run(plan)
    assert res_alive["state"] == "DONE"
    assert any("control_stall" in a for a in alerts)
