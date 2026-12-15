"""Tests for VM-side background job lifecycle (Acceptance O6 & Audit S3/O-5/O-6/O-7)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import pytest

from colab_operator.colab import ColabResult
from colab_operator.errors import ErrorClass, ExitCode, OperatorError
from colab_operator.jobs import (
    MAX_PROGRESS_TIMEOUT_S,
    job_kill,
    job_progress,
    job_wait,
    launch_job,
    parse_env_file,
    render_run_script,
)


def test_render_run_script_venv_path_stop_file_and_no_secrets() -> None:
    """O6 & O-7: Venv injects PATH (no `source activate`), exports MLR_JOB_DIR & MLR_STOP_FILE, no secrets in run.sh."""
    script = render_run_script(
        job_dir="/content/mlr/jobs/train",
        cmd="python train.py --epochs 3",
        cwd="/content/mlr/code",
        venv="/content/.venv",
        has_env_file=True,
    )
    assert 'export PATH=/content/.venv/bin:"$PATH"' in script
    assert "export MLR_VENV_PYTHON=/content/.venv/bin/python" in script
    assert 'export MLR_JOB_DIR="$JOB_DIR"' in script
    assert 'export MLR_STOP_FILE="$JOB_DIR/STOP"' in script
    assert "source activate" not in script
    assert '. "$JOB_DIR/env"' in script
    assert 'mv -f "$JOB_DIR/exit_code.tmp" "$JOB_DIR/exit_code"' in script


def test_launch_job_uploads_secrets_via_colab_upload_and_cleans_local_tmp() -> None:
    """Audit O-5: Secrets uploaded via `colab upload` (never `colab exec --env`), local temp file deleted."""
    secret_val = "hf_SUPER_SECRET_TOKEN_99999"
    uploaded_local_paths: list[str] = []
    uploaded_contents: list[str] = []
    exec_calls: list[dict[str, Any]] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "upload":
            local_p = args[3]
            uploaded_local_paths.append(local_p)
            uploaded_contents.append(Path(local_p).read_text(encoding="utf-8"))
            return ColabResult(args, 0, "Uploaded\n", "", 0.1, 1)
        if args[0] == "exec":
            exec_calls.append({"args": list(args), "input_text": kwargs.get("input_text", "")})
            payload = {
                "job": "train",
                "session": "mlr-exp-a1",
                "pid": 4321,
                "pgid": 4321,
                "log": "/content/mlr/jobs/train/log",
                "job_dir": "/content/mlr/jobs/train",
            }
            return ColabResult(args, 0, f"COLAB_OP_JOB_LAUNCH::{json.dumps(payload)}\n", "", 0.2, 1)
        raise AssertionError(f"Unexpected call: {args}")

    res = launch_job(
        session="mlr-exp-a1",
        job="train",
        cmd="python train.py",
        venv="/content/.venv",
        env_vars={"HF_TOKEN": secret_val, "HF_HUB_OFFLINE": "1"},
        run_fn=fake_run,
    )
    assert res["pid"] == 4321
    assert len(uploaded_local_paths) == 1
    assert secret_val in uploaded_contents[0]
    # Local temp file must be cleaned up in finally.
    assert not os.path.exists(uploaded_local_paths[0])

    # Secret must NEVER appear in `colab exec` args (`--env`) or launcher code.
    assert len(exec_calls) == 1
    assert "--env" not in exec_calls[0]["args"]
    assert secret_val not in exec_calls[0]["input_text"]
    assert "start_new_session=True" in exec_calls[0]["input_text"]
    assert "0o600" in exec_calls[0]["input_text"]


def test_launch_job_rejects_duplicate_running_job() -> None:
    """Audit O-6: Launching an already-running job name raises GUARDRAIL (exit 8)."""

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        return ColabResult(
            args,
            0,
            'COLAB_OP_JOB_ALREADY_RUNNING::{"job": "train", "pid": 999}\n',
            "",
            0.1,
            1,
        )

    with pytest.raises(OperatorError) as exc_info:
        launch_job(session="mlr-exp-a1", job="train", cmd="python train.py", run_fn=fake_run)
    assert exc_info.value.error_class == ErrorClass.GUARDRAIL
    assert exc_info.value.exit_code == ExitCode.GUARDRAIL


def test_job_progress_clamps_timeout_to_60s_and_checks_proc_stat_zombie() -> None:
    """O6 & Audit O-6: Progress clamps <= 60s, inspects /proc/<pid>/stat for 'Z', and detects exit 75."""
    observed_timeouts: list[float] = []
    observed_script: list[str] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        idx = args.index("--timeout")
        observed_timeouts.append(float(args[idx + 1]))
        observed_script.append(kwargs.get("input_text", ""))
        assert kwargs["timeout_s"] <= MAX_PROGRESS_TIMEOUT_S
        payload = {
            "job": "train",
            "session": "mlr-exp-a1",
            "state": "exited",
            "exit_code": 75,
            "stopped_gracefully": True,
            "lost": False,
            "heartbeat_age_s": 3.2,
            "log_tail": "Saved checkpoint, exiting 75\n",
            "gpu": {"util": 0.0, "mem_used": 512.0},
        }
        return ColabResult(args, 0, f"COLAB_OP_JOB_PROGRESS::{json.dumps(payload)}\n", "", 0.3, 1)

    res = job_progress("mlr-exp-a1", "train", timeout_s=300.0, run_fn=fake_run)
    assert observed_timeouts == [60.0]
    assert "/proc/{pid}/stat" in observed_script[0]
    assert '"Z"' in observed_script[0]
    assert res["state"] == "exited"
    assert res["exit_code"] == 75
    assert res["stopped_gracefully"] is True
    assert res["lost"] is False


def test_job_wait_exits_5_on_preemption_and_1_on_missing_job() -> None:
    """Audit S3: Exit 5 ONLY for session preemption; missing job dir exits 1 with state='missing'."""
    # Case 1: Session preempted -> exit 5 (NOT_FOUND).
    calls = 0

    def fake_preempt(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            payload = {
                "job": "train",
                "session": "mlr-exp-a1",
                "state": "running",
                "exit_code": None,
                "lost": False,
                "heartbeat_age_s": 5.0,
                "log_tail": "step 10\n",
                "gpu": {"util": 98.0, "mem_used": 40000.0},
            }
            return ColabResult(args, 0, f"COLAB_OP_JOB_PROGRESS::{json.dumps(payload)}\n", "", 0.2, 1)
        raise OperatorError(ErrorClass.NOT_FOUND, "Session 'mlr-exp-a1' appears to be lost (404/401).", exit_code=ExitCode.NOT_FOUND)

    now = [0.0]
    with pytest.raises(OperatorError) as exc_preempt:
        job_wait(
            "mlr-exp-a1",
            "train",
            poll_s=60,
            report_every_s=60,
            run_fn=fake_preempt,
            sleep_fn=lambda s: now.__setitem__(0, now[0] + s),
            clock_fn=lambda: now[0],
            stderr_stream=io.StringIO(),
        )
    assert exc_preempt.value.error_class == ErrorClass.NOT_FOUND
    assert exc_preempt.value.exit_code == ExitCode.NOT_FOUND

    # Case 2: Job directory missing -> exit 1 (UNKNOWN) with details={'state': 'missing'}.
    def fake_missing(args: list[str], **kwargs: Any) -> ColabResult:
        payload = {
            "job": "ghost",
            "session": "mlr-exp-a1",
            "state": "missing",
            "exit_code": None,
            "lost": False,
            "heartbeat_age_s": None,
            "log_tail": "",
            "gpu": None,
        }
        return ColabResult(args, 0, f"COLAB_OP_JOB_PROGRESS::{json.dumps(payload)}\n", "", 0.1, 1)

    with pytest.raises(OperatorError) as exc_missing:
        job_wait("mlr-exp-a1", "ghost", run_fn=fake_missing, stderr_stream=io.StringIO())
    assert exc_missing.value.exit_code == ExitCode.UNKNOWN
    assert exc_missing.value.details["state"] == "missing"


def test_job_kill_touches_stop_and_detects_graceful_exit_75() -> None:
    call_idx = 0

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return ColabResult(
                args,
                0,
                'COLAB_OP_JOB_KILL::{"stop_touched": true, "stop_path": "/content/mlr/jobs/train/STOP"}\n',
                "",
                0.1,
                1,
            )
        payload = {
            "job": "train",
            "session": "mlr-exp-a1",
            "state": "exited",
            "exit_code": 75,
            "lost": False,
            "heartbeat_age_s": 1.0,
            "log_tail": "clean stop\n",
            "gpu": None,
        }
        return ColabResult(args, 0, f"COLAB_OP_JOB_PROGRESS::{json.dumps(payload)}\n", "", 0.1, 1)

    res = job_kill("mlr-exp-a1", "train", grace_s=30.0, run_fn=fake_run, sleep_fn=lambda _: None)
    assert res["killed"] is True
    assert res["signal_used"] == "STOP"
    assert res["exit_code"] == 75
    assert res["stopped_gracefully"] is True


def test_parse_env_file_formats_comments_and_bom(tmp_path: Path) -> None:
    """P1-4: parse_env_file handles blank lines, # comments, export prefixes, quotes, and UTF-8 BOM."""
    env_path = tmp_path / "secrets.env"
    env_path.write_text(
        "\n"
        "  # leading comment\n"
        "# full comment\n"
        "HF_TOKEN=hf_raw_token_123\n"
        "export WANDB_API_KEY=wandb_key_456\n"
        "export   SPACED_KEY='hello world'\n"
        "DOUBLE_QUOTED=\"foo bar\"\n"
        "ESCAPED_SINGLE='it'\\''s_a_secret'\n"
        "WITH_EQUALS=a=b=c\n"
        "EMPTY_VAL=\n"
        "export_prefixed_key=still_valid\n",
        encoding="utf-8-sig",
    )
    parsed = parse_env_file(env_path)
    assert parsed == {
        "HF_TOKEN": "hf_raw_token_123",
        "WANDB_API_KEY": "wandb_key_456",
        "SPACED_KEY": "hello world",
        "DOUBLE_QUOTED": "foo bar",
        "ESCAPED_SINGLE": "it's_a_secret",
        "WITH_EQUALS": "a=b=c",
        "EMPTY_VAL": "",
        "export_prefixed_key": "still_valid",
    }


def test_parse_env_file_missing_and_invalid_no_secret_leak(tmp_path: Path) -> None:
    """P1-4: Missing file or malformed lines raise USAGE without leaking secret values."""
    missing = tmp_path / "does_not_exist.env"
    with pytest.raises(OperatorError) as exc_missing:
        parse_env_file(missing)
    assert exc_missing.value.error_class == ErrorClass.USAGE
    assert exc_missing.value.exit_code == ExitCode.USAGE

    # Directory instead of file
    with pytest.raises(OperatorError) as exc_dir:
        parse_env_file(tmp_path)
    assert exc_dir.value.error_class == ErrorClass.USAGE

    # Missing '=' must not echo the line value in the error message
    bad_line = tmp_path / "bad_line.env"
    bad_line.write_text("SECRET_VALUE_NO_EQUALS_999\n", encoding="utf-8")
    with pytest.raises(OperatorError) as exc_bad:
        parse_env_file(bad_line)
    assert exc_bad.value.error_class == ErrorClass.USAGE
    assert "SECRET_VALUE_NO_EQUALS_999" not in exc_bad.value.message

    # Invalid key name must not echo the secret value
    bad_key = tmp_path / "bad_key.env"
    bad_key.write_text("123BAD=SUPER_SECRET_VALUE_888\n", encoding="utf-8")
    with pytest.raises(OperatorError) as exc_key:
        parse_env_file(bad_key)
    assert exc_key.value.error_class == ErrorClass.USAGE
    assert "SUPER_SECRET_VALUE_888" not in exc_key.value.message


def test_launch_job_env_file_merges_with_env_vars_and_no_secret_leakage(tmp_path: Path) -> None:
    """P1-4: env_file merges with env_vars (env_vars wins), uploads via chmod 600, never leaks in exec."""
    secret_val = "hf_FROM_ENV_FILE_SECRET_777"
    env_path = tmp_path / "job.env"
    env_path.write_text(
        f"# job secrets\nexport HF_TOKEN={secret_val}\nSHARED_KEY=from_file\n",
        encoding="utf-8",
    )

    uploaded_local_paths: list[str] = []
    uploaded_contents: list[str] = []
    exec_calls: list[dict[str, Any]] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        if args[0] == "upload":
            local_p = args[3]
            uploaded_local_paths.append(local_p)
            uploaded_contents.append(Path(local_p).read_text(encoding="utf-8"))
            return ColabResult(args, 0, "Uploaded\n", "", 0.1, 1)
        if args[0] == "exec":
            exec_calls.append({"args": list(args), "input_text": kwargs.get("input_text", "")})
            payload = {
                "job": "train",
                "session": "mlr-exp-a1",
                "pid": 5678,
                "pgid": 5678,
                "log": "/content/mlr/jobs/train/log",
                "job_dir": "/content/mlr/jobs/train",
            }
            return ColabResult(args, 0, f"COLAB_OP_JOB_LAUNCH::{json.dumps(payload)}\n", "", 0.2, 1)
        raise AssertionError(f"Unexpected call: {args}")

    res = launch_job(
        session="mlr-exp-a1",
        job="train",
        cmd="python train.py",
        env_file=env_path,
        env_vars={"SHARED_KEY": "from_cli", "EXTRA_KEY": "1"},
        run_fn=fake_run,
    )
    assert res["pid"] == 5678
    assert len(uploaded_local_paths) == 1
    assert not os.path.exists(uploaded_local_paths[0])

    env_blob = uploaded_contents[0]
    assert f"export HF_TOKEN={secret_val}" in env_blob
    assert "export SHARED_KEY=from_cli" in env_blob
    assert "from_file" not in env_blob
    assert "export EXTRA_KEY=1" in env_blob

    assert len(exec_calls) == 1
    assert "--env" not in exec_calls[0]["args"]
    assert secret_val not in " ".join(exec_calls[0]["args"])
    assert secret_val not in exec_calls[0]["input_text"]
    assert "0o600" in exec_calls[0]["input_text"]


def test_job_wait_sends_keepalive_pings_during_long_poll_intervals() -> None:
    """Long --poll intervals (300s) emit lightweight 60s keepalive pings between progress polls."""
    now = [0.0]
    progress_times: list[float] = []
    keepalive_times: list[float] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        code = kwargs.get("input_text", "")
        if "COLAB_OP_KEEPALIVE::OK" in code:
            keepalive_times.append(now[0])
            return ColabResult(args, 0, "COLAB_OP_KEEPALIVE::OK\n", "", 0.05, 1)
        progress_times.append(now[0])
        done = len(progress_times) >= 2
        payload = {
            "job": "long-job",
            "session": "mlr-ka-a1",
            "state": "exited" if done else "running",
            "exit_code": 0 if done else None,
            "lost": False,
            "heartbeat_age_s": 2.0,
            "log_tail": "done\n" if done else "working\n",
            "gpu": {"util": 82.0, "mem_used": 12000.0},
        }
        return ColabResult(args, 0, f"COLAB_OP_JOB_PROGRESS::{json.dumps(payload)}\n", "", 0.1, 1)

    res = job_wait(
        "mlr-ka-a1",
        "long-job",
        poll_s=300.0,
        keepalive_s=60.0,
        report_every_s=900.0,
        run_fn=fake_run,
        sleep_fn=lambda s: now.__setitem__(0, now[0] + s),
        clock_fn=lambda: now[0],
        stderr_stream=io.StringIO(),
    )
    assert res["state"] == "exited"
    assert res["exit_code"] == 0
    assert res["keepalive_pings"] == 4
    assert keepalive_times == [60.0, 120.0, 180.0, 240.0]
    assert progress_times == [0.0, 300.0]


def test_job_wait_keepalive_detects_disconnect_early_and_fast_fails_on_2x_404_401() -> None:
    """Keepalive 404/401 breaks out of 300s poll sleep early and fast-fails on 2nd consecutive 404/401."""
    now = [0.0]
    err_buf = io.StringIO()
    events: list[tuple[float, str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> ColabResult:
        code = kwargs.get("input_text", "")
        if "COLAB_OP_KEEPALIVE::OK" in code:
            events.append((now[0], "keepalive"))
            raise OperatorError(
                ErrorClass.NOT_FOUND,
                "[colab] Session 'mlr-drop-a1' appears to be lost (404/401). Cleaning up.",
                exit_code=ExitCode.NOT_FOUND,
            )
        events.append((now[0], "progress"))
        if len(events) == 1:
            payload = {
                "job": "train",
                "session": "mlr-drop-a1",
                "state": "running",
                "exit_code": None,
                "lost": False,
                "heartbeat_age_s": 1.0,
                "log_tail": "running\n",
                "gpu": None,
            }
            return ColabResult(args, 0, f"COLAB_OP_JOB_PROGRESS::{json.dumps(payload)}\n", "", 0.1, 1)
        raise OperatorError(
            ErrorClass.NOT_FOUND,
            "[colab] Session 'mlr-drop-a1' appears to be lost (404/401). Cleaning up.",
            exit_code=ExitCode.NOT_FOUND,
        )

    with pytest.raises(OperatorError) as exc_info:
        job_wait(
            "mlr-drop-a1",
            "train",
            poll_s=300.0,
            keepalive_s=60.0,
            disconnect_threshold=2,
            run_fn=fake_run,
            sleep_fn=lambda s: now.__setitem__(0, now[0] + s),
            clock_fn=lambda: now[0],
            stderr_stream=err_buf,
        )

    assert exc_info.value.error_class == ErrorClass.NOT_FOUND
    assert exc_info.value.exit_code == ExitCode.NOT_FOUND
    assert exc_info.value.details["disconnect_fast_fail"] is True
    assert exc_info.value.details["consecutive_disconnects"] == 2
    # Detected at t=60s via keepalive, confirmed 5s later at t=65s (NOT spinning until t=300s!).
    assert events == [(0.0, "progress"), (60.0, "keepalive"), (65.0, "progress")]
    assert now[0] == 65.0
    stderr_text = err_buf.getvalue()
    assert "ALERT" in stderr_text
    assert "FAST-FAIL" in stderr_text


def test_job_wait_single_404_glitch_recovers_and_2x_auth_fast_fails() -> None:
    """Single 404 recovers cleanly on confirmation probe; 2x consecutive AUTH (401) fast-fails."""
    # 1. Single 404 glitch -> confirmed alive 5s later -> completes cleanly.
    now = [0.0]
    calls = 0

    def fake_glitch(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperatorError(ErrorClass.NOT_FOUND, "transient 404 glitch", exit_code=ExitCode.NOT_FOUND)
        payload = {
            "job": "train",
            "session": "mlr-glitch-a1",
            "state": "exited",
            "exit_code": 0,
            "lost": False,
            "heartbeat_age_s": 0.5,
            "log_tail": "ok\n",
            "gpu": None,
        }
        return ColabResult(args, 0, f"COLAB_OP_JOB_PROGRESS::{json.dumps(payload)}\n", "", 0.1, 1)

    res = job_wait(
        "mlr-glitch-a1",
        "train",
        poll_s=60.0,
        disconnect_threshold=2,
        run_fn=fake_glitch,
        sleep_fn=lambda s: now.__setitem__(0, now[0] + s),
        clock_fn=lambda: now[0],
        stderr_stream=io.StringIO(),
    )
    assert res["state"] == "exited"
    assert res["exit_code"] == 0
    assert calls == 2
    assert now[0] == 5.0

    # 2. Two consecutive AUTH (401) errors -> immediate fast-fail with exit code 3.
    auth_calls = 0
    now2 = [0.0]

    def fake_auth(args: list[str], **kwargs: Any) -> ColabResult:
        nonlocal auth_calls
        auth_calls += 1
        raise OperatorError(ErrorClass.AUTH, "HTTP 401 Unauthorized", exit_code=ExitCode.AUTH)

    with pytest.raises(OperatorError) as exc_auth:
        job_wait(
            "mlr-auth-a1",
            "train",
            poll_s=300.0,
            disconnect_threshold=2,
            run_fn=fake_auth,
            sleep_fn=lambda s: now2.__setitem__(0, now2[0] + s),
            clock_fn=lambda: now2[0],
            stderr_stream=io.StringIO(),
        )
    assert exc_auth.value.error_class == ErrorClass.AUTH
    assert exc_auth.value.exit_code == ExitCode.AUTH
    assert exc_auth.value.details["disconnect_fast_fail"] is True
    assert exc_auth.value.details["consecutive_disconnects"] == 2
    assert auth_calls == 2
    assert now2[0] == 5.0


def test_job_progress_zero_rpc_telemetry_script_and_progress_file(tmp_path: Path) -> None:
    """Line 2: render_run_script exports MLR_PROGRESS_FILE; job_progress inspects log_bytes, progress.json, RAM & proc tree."""
    script = render_run_script(
        job_dir="/content/mlr/jobs/eval-a1",
        cmd="python eval.py",
        cwd="/content/mlr/code",
    )
    assert 'export MLR_PROGRESS_FILE="$JOB_DIR/progress.json"' in script

    # Launch script cleans stale progress.json before start
    captured_launch: list[str] = []

    def fake_launch(args: list[str], **kwargs: Any) -> ColabResult:
        captured_launch.append(kwargs.get("input_text", ""))
        payload = {"job": "eval-a1", "session": "s1", "pid": 100, "pgid": 100, "log": "/tmp/l", "job_dir": "/tmp"}
        return ColabResult(args, 0, f"COLAB_OP_JOB_LAUNCH::{json.dumps(payload)}\n", "", 0.1, 1)

    launch_job("s1", "eval-a1", "python eval.py", run_fn=fake_launch)
    assert '"progress.json"' in captured_launch[0]

    # Execute the actual rendered py_inspect script locally against a synthetic job_dir
    job_dir = tmp_path / "eval-a1"
    job_dir.mkdir()
    (job_dir / "log").write_bytes(b"line1\nline2\n")
    (job_dir / "heartbeat").write_text("", encoding="utf-8")
    (job_dir / "exit_code").write_text("0\n", encoding="utf-8")
    (job_dir / "progress.json").write_text(
        json.dumps({"phase": "eval.protoB", "done": 128, "total": 2552}), encoding="utf-8"
    )

    rendered_scripts: list[str] = []

    def exec_rendered_locally(args: list[str], **kwargs: Any) -> ColabResult:
        code = kwargs["input_text"]
        rendered_scripts.append(code)
        # Compile & execute the rendered inspect snippet in an isolated namespace capturing stdout
        buf = io.StringIO()
        import contextlib

        ns: dict[str, Any] = {}
        with contextlib.redirect_stdout(buf):
            exec(compile(code, "<job_progress>", "exec"), ns, ns)
        return ColabResult(args, 0, buf.getvalue(), "", 0.05, 1)

    res = job_progress("s1", "eval-a1", base_dir=str(tmp_path), run_fn=exec_rendered_locally)
    assert res["state"] == "exited"
    assert res["exit_code"] == 0
    assert res["log_bytes"] == len("line1\nline2\n".encode("utf-8"))
    assert res["log_mtime_age_s"] is not None and res["log_mtime_age_s"] >= 0.0
    assert res["progress"] == {"phase": "eval.protoB", "done": 128, "total": 2552}
    assert res["progress_mtime_age_s"] is not None and res["progress_mtime_age_s"] >= 0.0
    assert isinstance(res["sample_mono_s"], float)
    assert "pg_cpu_s" in res and "pg_rss_mb" in res and "host_ram" in res

    # Verify missing job dir also emits the uniform telemetry keys
    res_missing = job_progress("s1", "missing-job", base_dir=str(tmp_path), run_fn=exec_rendered_locally)
    assert res_missing["state"] == "missing"
    assert res_missing["log_bytes"] == 0
    assert res_missing["progress"] is None
    assert isinstance(res_missing["sample_mono_s"], float)

    # Verify the rendered helper collects full descendant tree (including start_new_session child)
    assert "_collect_host_ram" in rendered_scripts[0]
    assert "_collect_proc_tree_metrics" in rendered_scripts[0]
    assert "shm_used_mb" in rendered_scripts[0]
    assert "tree_pgrps" in rendered_scripts[0]

