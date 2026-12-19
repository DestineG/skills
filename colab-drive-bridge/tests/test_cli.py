"""Comprehensive CLI unit tests for colab-drive-bridge (B2–B8, error classes, --json)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from colab_drive_bridge import cli
from colab_drive_bridge.cli import app
from colab_drive_bridge.results import ExitCode, classify_error
from colab_drive_bridge.runners import CommandError

runner = CliRunner()


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["mock"], returncode=returncode, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# Help & command surface
# ---------------------------------------------------------------------------


def test_cli_help_commands() -> None:
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    for cmd in ("bootstrap", "push", "pull", "pack", "unpack", "finish", "drive", "watch", "jobs", "vm-info"):
        assert cmd in res.stdout

    res_drive = runner.invoke(app, ["drive", "--help"])
    assert res_drive.exit_code == 0
    for sub in ("about", "ls", "size", "snapshots", "rm", "dedupe", "upload", "download", "get", "cat", "exists"):
        assert sub in res_drive.stdout

    res_watch = runner.invoke(app, ["watch", "--help"])
    assert res_watch.exit_code == 0
    for sub in ("start", "stop", "pause", "resume", "status", "list"):
        assert sub in res_watch.stdout

    res_jobs = runner.invoke(app, ["jobs", "--help"])
    assert res_jobs.exit_code == 0
    for sub in ("list", "status", "wait", "stop", "pause", "resume"):
        assert sub in res_jobs.stdout


# ---------------------------------------------------------------------------
# Error classification fixtures (§2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stderr,rc,expected_class,expected_code,expected_retryable",
    [
        ("HTTP 401 Unauthorized", 1, "AUTH", ExitCode.AUTH, False),
        ("Error 403 Forbidden: insufficient permissions", 1, "AUTH", ExitCode.AUTH, False),
        ("oauth2: invalid_grant: Token has been expired or revoked", 1, "AUTH", ExitCode.AUTH, False),
        ("oauth2: unauthorized_client", 1, "AUTH", ExitCode.AUTH, False),
        # Real colab-cli 0.8.0 outputs (S2 / S3)
        (
            "[colab] Session 'mlr-exp-a1' appears to be lost (404/401). Cleaning up.",
            1,
            "NOT_FOUND",
            ExitCode.NOT_FOUND,
            False,
        ),
        ("[colab] Session 'work' not found.", 1, "NOT_FOUND", ExitCode.NOT_FOUND, False),
        ("Connection was lost.", 1, "TRANSIENT", ExitCode.TRANSIENT, True),
        ("Kernel dead/restarting before the code finished", 1, "TRANSIENT", ExitCode.TRANSIENT, True),
        (
            "[colab] Backend rejected accelerator 'H100'. You may not have quota or entitlement "
            "for this accelerator on your account. Try a different one (e.g. --gpu T4) or omit --gpu/--tpu for a CPU runtime.",
            1,
            "UNAVAILABLE",
            ExitCode.UNAVAILABLE,
            False,
        ),
        (
            "[colab] Allocation refused (precondition failed). This can mean too many active sessions, "
            "or a temporary usage or capacity limit for the requested runtime.",
            1,
            "UNAVAILABLE",
            ExitCode.UNAVAILABLE,
            False,
        ),
        (
            "TimeoutError: Timeout waiting for output: no message from the kernel for 60s. "
            "Use --timeout to allow longer silences.",
            1,
            "TRANSIENT",
            ExitCode.TRANSIENT,
            True,
        ),
        # Real rclone / Google Drive 403 rate-limit vs quota errors (S3)
        ("Error 403: User rate limit exceeded (userRateLimitExceeded)", 1, "TRANSIENT", ExitCode.TRANSIENT, True),
        ("googleapi: Error 403: Rate Limit Exceeded, rateLimitExceeded", 1, "TRANSIENT", ExitCode.TRANSIENT, True),
        (
            "googleapi: Error 403: The user's Drive storage quota has been exceeded, storageQuotaExceeded",
            1,
            "UNAVAILABLE",
            ExitCode.UNAVAILABLE,
            False,
        ),
        ("HTTP 429 Too Many Requests: rate limit exceeded", 1, "TRANSIENT", ExitCode.TRANSIENT, True),
        ("503 Service Unavailable", 1, "TRANSIENT", ExitCode.TRANSIENT, True),
        ("requests.exceptions.ProxyError: Cannot connect", 1, "TRANSIENT", ExitCode.TRANSIENT, True),
        ("Command timed out after 30s", 124, "TRANSIENT", ExitCode.TRANSIENT, True),
        ("INTEGRITY_ERROR: sha256 mismatch expected=aaa actual=bbb", 7, "INTEGRITY", ExitCode.INTEGRITY, False),
        ("GUARDRAIL: target already exists", 8, "GUARDRAIL", ExitCode.GUARDRAIL, False),
        # Regression: rclone rc=7 (fatal error) without INTEGRITY_ERROR must NOT map to INTEGRITY (7)
        ("2026/12/05 ERROR : fatal error: failed to copy", 7, "UNKNOWN", ExitCode.UNKNOWN, False),
        # Regression: rclone rc=8 (--max-transfer) without GUARDRAIL: must NOT map to GUARDRAIL (8)
        ("2026/12/05 ERROR : max transfer limit reached", 8, "UNKNOWN", ExitCode.UNKNOWN, False),
        # Regression: rclone progress stats containing 404/429/503 must NOT false-positive as NOT_FOUND/TRANSIENT
        ("Transferred: 404 MiB / 503 MiB, 80%, 429 KiB/s\nFailed to copy: disk full", 1, "UNKNOWN", ExitCode.UNKNOWN, False),
        ("some completely unknown crash", 1, "UNKNOWN", ExitCode.UNKNOWN, False),
    ],
)
def test_error_classification_fixtures(
    stderr: str,
    rc: int,
    expected_class: str,
    expected_code: ExitCode,
    expected_retryable: bool,
) -> None:
    err_class, code, retryable = classify_error(stderr, "", rc)
    assert err_class == expected_class
    assert code == expected_code
    assert retryable is expected_retryable


# ---------------------------------------------------------------------------
# B5: Guardrails via CLI (exit code 8 + structured --json)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_target", ["", ".", "/", "/colab_hub", "gdrive:", "gdrive:colab_hub", "models/../secret"])
def test_b5_drive_rm_guardrails_exit_8(bad_target: str) -> None:
    res = runner.invoke(app, ["drive", "rm", bad_target, "--yes", "--json"])
    assert res.exit_code == int(ExitCode.GUARDRAIL)
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert payload["error"]["class"] == "GUARDRAIL"


def test_b5_push_pull_sync_requires_yes() -> None:
    res_push = runner.invoke(app, ["push", "-s", "work", "/content/out", "run1", "--sync", "--json"])
    assert res_push.exit_code == int(ExitCode.GUARDRAIL)
    assert json.loads(res_push.stdout)["error"]["class"] == "GUARDRAIL"

    res_pull = runner.invoke(app, ["pull", "-s", "work", "models/m1", "/content/m1", "--sync", "--json"])
    assert res_pull.exit_code == int(ExitCode.GUARDRAIL)
    assert json.loads(res_pull.stdout)["error"]["class"] == "GUARDRAIL"


def test_b5_fuse_content_drive_rejected_exit_8() -> None:
    for argv in (
        ["push", "-s", "work", "/content/drive/MyDrive/out", "run1", "--json"],
        ["pull", "-s", "work", "models/m1", "/content/drive/MyDrive/m1", "--json"],
        ["pack", "-s", "work", "/content/drive/MyDrive/venv", "--name", "v1", "--json"],
        ["unpack", "-s", "work", "--name", "v1", "--dest", "/content/drive/MyDrive", "--json"],
        ["watch", "start", "-s", "work", "/content/drive/MyDrive/ckpt", "run1", "--json"],
    ):
        res = runner.invoke(app, argv)
        assert res.exit_code == int(ExitCode.GUARDRAIL), f"Expected GUARDRAIL(8) for {argv}, got {res.exit_code}"
        payload = json.loads(res.stdout)
        assert payload["ok"] is False
        assert payload["error"]["class"] == "GUARDRAIL"


# ---------------------------------------------------------------------------
# B3: `finish` guaranteed stop & `--keep-on-fail` / `--no-stop`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("flags", [[], ["--keep-on-fail"]])
@pytest.mark.parametrize(
    "args,missing",
    [
        (["--src", "/content/out"], "--dest"),
        (["--dest", "run-01"], "--src"),
        (["--pack-src", "/content/env"], "--pack-name"),
        (["--pack-name", "env1"], "--pack-src"),
        (["--src", "/content/out", "--dest", "run-01", "--pack-src", "/content/env"], "--pack-name"),
        (["--pack-src", "/content/env", "--pack-name", "env1", "--dest", "run-01"], "--src"),
        (["--src", "/content/out", "--dest", ""], "--dest"),
        (["--pack-src", "/content/env", "--pack-name", "  "], "--pack-name"),
    ],
)
def test_finish_invalid_plan_never_touches_vm(monkeypatch, args, missing, flags) -> None:
    remote = Mock()
    stop = Mock()
    monkeypatch.setattr(cli, "colab_exec_bash", remote)
    monkeypatch.setattr(cli, "colab_stop", stop)

    res = runner.invoke(app, ["finish", "-s", "work", *args, *flags, "--json"])

    remote.assert_not_called()
    stop.assert_not_called()
    assert res.exit_code == ExitCode.USAGE
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert payload["error"]["class"] == "USAGE"
    assert missing in payload["error"]["message"]


@pytest.mark.parametrize("backend", ["rclone", "drive-api"])
def test_finish_stop_only(monkeypatch, backend) -> None:
    remote = Mock()
    stop = Mock()
    monkeypatch.setattr(cli, "colab_exec_bash", remote)
    monkeypatch.setattr(cli, "colab_stop", stop)
    monkeypatch.setenv("COLAB_BRIDGE_BACKEND", backend)

    res = runner.invoke(app, ["finish", "-s", "work", "--json"])

    assert res.exit_code == ExitCode.OK
    assert json.loads(res.stdout)["data"] == {
        "session": "work", "pushed": False, "packed": False, "stopped": True, "errors": [],
    }
    scripts = [call.args[1] for call in remote.call_args_list]
    assert "stop_one" in scripts[0]
    assert scripts[1:] == ([cli.render_cleanup_oauth_script()] if backend == "drive-api" else [])
    stop.assert_called_once()


@pytest.mark.parametrize("backend", ["rclone", "drive-api"])
@pytest.mark.parametrize(
    "failure,flags,should_stop",
    [
        (None, [], True),
        (None, ["--keep-on-fail"], True),
        (None, ["--no-stop"], False),
        ("push", [], True),
        ("pack", [], True),
        ("push", ["--keep-on-fail"], False),
        ("pack", ["--keep-on-fail"], False),
        ("push", ["--no-stop"], False),
        ("pack", ["--no-stop"], False),
    ],
)
def test_finish_backend_and_stop_policy(monkeypatch, backend, failure, flags, should_stop) -> None:
    calls = []

    def fake_exec(session, script, **kwargs):
        if "stop_one" in script:
            step = "watch_stop"
        elif script == cli.render_cleanup_oauth_script():
            step = "cleanup"
        else:
            step = "pack" if "archive.tar.zst" in script else "push"
            command = "drive_api.py put" if backend == "drive-api" else "rclone copy"
            assert command in script
        calls.append(step)
        if step == failure:
            raise CommandError(["colab", "exec"], 1, "", "503 Service Unavailable")
        return _completed()

    monkeypatch.setattr(cli, "colab_exec_bash", fake_exec)
    monkeypatch.setattr(cli, "colab_stop", lambda *a, **kw: calls.append("stop"))
    res = runner.invoke(
        app,
        [
            "finish", "-s", "work", "--backend", backend, "--retries", "1",
            "--src", "/content/out", "--dest", "run-01",
            "--pack-src", "/content/env", "--pack-name", "env1", *flags, "--json",
        ],
    )

    expected = ["watch_stop", "push", "pack"]
    if should_stop:
        if backend == "drive-api":
            expected.append("cleanup")
        expected.append("stop")
    assert calls == expected
    assert res.exit_code == (ExitCode.TRANSIENT if failure else ExitCode.OK)
    payload = json.loads(res.stdout)
    assert payload["ok"] is (failure is None)
    assert payload["data"]["pushed"] is (failure != "push")
    assert payload["data"]["packed"] is (failure != "pack")
    assert payload["data"]["stopped"] is should_stop


def test_b3_finish_stops_vm_even_when_push_fails(monkeypatch) -> None:
    calls: list[str] = []

    def fake_exec_bash(session: str, script: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "stop_one" in script:
            calls.append("watch_stop")
            return _completed("JOB_STOPPED tag=default pgid=123\n")
        calls.append("push")
        raise CommandError(["colab", "exec"], 1, "", "503 Service Unavailable")

    def fake_stop(session: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append("colab_stop")
        return _completed("Stopped")

    monkeypatch.setattr(cli, "colab_exec_bash", fake_exec_bash)
    monkeypatch.setattr(cli, "colab_stop", fake_stop)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)

    res = runner.invoke(
        app,
        ["finish", "-s", "work", "--src", "/content/out", "--dest", "run-01", "--retries", "2", "--json"],
    )
    assert res.exit_code == int(ExitCode.TRANSIENT)
    assert "colab_stop" in calls
    assert calls.count("push") == 2
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert payload["data"]["pushed"] is False
    assert payload["data"]["stopped"] is True
    assert len(payload["data"]["errors"]) == 2


def test_b3_finish_keep_on_fail_skips_stop(monkeypatch) -> None:
    stopped_called = False

    def fake_exec_bash(session: str, script: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "stop_one" in script:
            return _completed("")
        raise CommandError(["colab", "exec"], 1, "", "network timeout")

    def fake_stop(session: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal stopped_called
        stopped_called = True
        return _completed("")

    monkeypatch.setattr(cli, "colab_exec_bash", fake_exec_bash)
    monkeypatch.setattr(cli, "colab_stop", fake_stop)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)

    res = runner.invoke(
        app,
        [
            "finish",
            "-s",
            "work",
            "--src",
            "/content/out",
            "--dest",
            "run-01",
            "--retries",
            "1",
            "--keep-on-fail",
            "--json",
        ],
    )
    assert res.exit_code != 0
    assert stopped_called is False
    payload = json.loads(res.stdout)
    assert payload["data"]["stopped"] is False


def test_b3_finish_no_stop_succeeds_without_stopping(monkeypatch) -> None:
    stopped_called = False

    monkeypatch.setattr(cli, "colab_exec_bash", lambda *a, **kw: _completed("OK"))

    def fake_stop(*a: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal stopped_called
        stopped_called = True
        return _completed("")

    monkeypatch.setattr(cli, "colab_stop", fake_stop)

    res = runner.invoke(
        app,
        ["finish", "-s", "work", "--src", "/content/out", "--dest", "run-01", "--no-stop", "--json"],
    )
    assert res.exit_code == 0
    assert stopped_called is False
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["data"]["pushed"] is True
    assert payload["data"]["stopped"] is False


# ---------------------------------------------------------------------------
# B4: `pack` / `unpack` atomic metadata & sha256 mismatch -> exit 7
# ---------------------------------------------------------------------------


def test_b4_pack_and_unpack_json_and_integrity_error(monkeypatch) -> None:
    meta_out = {
        "name": "env1",
        "source_path": "/content/.venv",
        "sha256": "a" * 64,
        "bytes": 123456,
        "python_version": "3.12.4",
        "cuda": "550.54",
    }
    monkeypatch.setattr(
        cli,
        "colab_exec_bash",
        lambda *a, **kw: _completed(f"__CDB_PACK_META__{json.dumps(meta_out)}\nPACK_OK\n"),
    )
    res = runner.invoke(app, ["pack", "-s", "work", "/content/.venv", "--name", "env1", "--json"])
    assert res.exit_code == 0
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["data"]["meta"]["sha256"] == "a" * 64
    assert payload["data"]["meta"]["bytes"] == 123456
    assert payload["data"]["meta"]["python_version"] == "3.12.4"

    # Tampered archive -> remote exits 7 -> CLI exits 7 with INTEGRITY
    def fake_unpack_fail(*a: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        raise CommandError(["colab", "exec"], 7, "", "INTEGRITY_ERROR: sha256 mismatch expected=aaa actual=bbb")

    monkeypatch.setattr(cli, "colab_exec_bash", fake_unpack_fail)
    res_bad = runner.invoke(app, ["unpack", "-s", "work", "--name", "env1", "--json"])
    assert res_bad.exit_code == int(ExitCode.INTEGRITY)
    bad_payload = json.loads(res_bad.stdout)
    assert bad_payload["ok"] is False
    assert bad_payload["error"]["class"] == "INTEGRITY"

    # Python mismatch reported in JSON
    unpack_out = {
        "target_parent": "/content",
        "target_path": "/content/.venv",
        "sha256_verified": True,
        "expected_sha256": "a" * 64,
        "actual_sha256": "a" * 64,
        "python_mismatch": True,
        "meta_python": "3.11.9",
        "vm_python": "3.12.4",
    }
    monkeypatch.setattr(
        cli,
        "colab_exec_bash",
        lambda *a, **kw: _completed(f"__CDB_UNPACK_RESULT__{json.dumps(unpack_out)}\nUNPACK_OK\n"),
    )
    res_ok = runner.invoke(app, ["unpack", "-s", "work", "--name", "env1", "--json"])
    assert res_ok.exit_code == 0
    ok_payload = json.loads(res_ok.stdout)
    assert ok_payload["data"]["sha256_verified"] is True
    assert ok_payload["data"]["python_mismatch"] is True


# ---------------------------------------------------------------------------
# B7: Local Drive operations (no VM / no colab calls)
# ---------------------------------------------------------------------------


def test_b7_drive_local_commands_require_no_vm(monkeypatch, tmp_path: Path) -> None:
    fake_conf = tmp_path / "rclone.conf"
    fake_conf.write_text("[gdrive]\ntype = drive\nclient_id = cid\n", encoding="utf-8")
    monkeypatch.setenv("COLAB_BRIDGE_RCLONE_CONF", str(fake_conf))

    # Fail test if colab is ever touched!
    monkeypatch.setattr(cli, "colab_exec_bash", lambda *a, **kw: pytest.fail("Should not call colab"))
    monkeypatch.setattr(cli, "colab_upload", lambda *a, **kw: pytest.fail("Should not call colab"))

    local_file = tmp_path / "plan.toml"
    local_file.write_text("task = 'demo'\n", encoding="utf-8")

    rclone_calls: list[list[str]] = []

    def fake_rclone(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        rclone_calls.append(args)
        if args[0] == "copyto" or args[0] == "copy":
            return _completed("")
        if args[0] == "cat":
            return _completed("task = 'demo'\n")
        if args[0] == "lsjson" and "--stat" in args:
            if "missing" in args[-1]:
                raise CommandError(["rclone"], 3, "", "object not found")
            return _completed(json.dumps({"Name": "plan.toml", "IsDir": False, "Size": 14}))
        if args[0] == "dedupe":
            return _completed("")
        return _completed("{}")

    monkeypatch.setattr(cli, "run_rclone", fake_rclone)

    # upload
    res_up = runner.invoke(app, ["drive", "upload", str(local_file), "runs/exp1/plan.toml", "--json"])
    assert res_up.exit_code == 0
    assert json.loads(res_up.stdout)["data"]["op"] == "copyto"

    # exists (true & false)
    res_ex1 = runner.invoke(app, ["drive", "exists", "runs/exp1/plan.toml", "--json"])
    assert res_ex1.exit_code == 0
    assert json.loads(res_ex1.stdout)["data"]["exists"] is True

    res_ex2 = runner.invoke(app, ["drive", "exists", "runs/exp1/missing.toml", "--json"])
    assert res_ex2.exit_code == 0
    assert json.loads(res_ex2.stdout)["data"]["exists"] is False

    # cat
    res_cat = runner.invoke(app, ["drive", "cat", "runs/exp1/plan.toml", "--json"])
    assert res_cat.exit_code == 0
    assert json.loads(res_cat.stdout)["data"]["content"] == "task = 'demo'\n"

    # download / get
    dl_dest = tmp_path / "out" / "plan.toml"
    res_dl = runner.invoke(app, ["drive", "download", "runs/exp1/plan.toml", str(dl_dest), "--json"])
    assert res_dl.exit_code == 0
    assert json.loads(res_dl.stdout)["data"]["op"] == "copyto"

    res_get = runner.invoke(app, ["drive", "get", "runs/exp1/plan.toml", str(dl_dest), "--json"])
    assert res_get.exit_code == 0
    assert json.loads(res_get.stdout)["cmd"] == "drive.get"

    # dedupe
    res_dd = runner.invoke(app, ["drive", "dedupe", "outputs/run-01", "--mode", "newest", "--json"])
    assert res_dd.exit_code == 0
    assert json.loads(res_dd.stdout)["data"]["mode"] == "newest"


# ---------------------------------------------------------------------------
# B8: Bootstrap uses `colab upload` (no refresh_token in exec) + client_id warning
# ---------------------------------------------------------------------------


def test_b8_bootstrap_uploads_conf_and_warns_without_client_id(monkeypatch, tmp_path: Path) -> None:
    fake_conf = tmp_path / "rclone.conf"
    fake_conf.write_text(
        '[gdrive]\ntype = drive\ntoken = {"refresh_token":"SUPER_SECRET_TOKEN"}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("COLAB_BRIDGE_RCLONE_CONF", str(fake_conf))

    uploaded: list[tuple[str, str, str]] = []
    exec_scripts: list[str] = []

    def fake_upload(session: str, local_path: Any, remote_path: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        uploaded.append((session, str(local_path), remote_path))
        return _completed("OK")

    def fake_exec(session: str, script: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        exec_scripts.append(script)
        return _completed("BOOTSTRAP_OK\n")

    monkeypatch.setattr(cli, "colab_upload", fake_upload)
    monkeypatch.setattr(cli, "colab_exec_bash", fake_exec)

    res = runner.invoke(app, ["bootstrap", "-s", "work", "--conf-only", "--json"])
    assert res.exit_code == 0
    assert uploaded == [("work", str(fake_conf), "/tmp/cdb_rclone.conf")]
    assert len(exec_scripts) == 1
    assert "SUPER_SECRET_TOKEN" not in exec_scripts[0]
    assert "refresh_token" not in exec_scripts[0]
    assert "apt-get" not in exec_scripts[0]

    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["data"]["conf_only"] is True
    assert payload["data"]["custom_client_id"] is False
    assert payload["data"]["warning"] is not None


# ---------------------------------------------------------------------------
# Watch & background jobs + vm-info
# ---------------------------------------------------------------------------


def test_watch_and_jobs_lifecycle_json(monkeypatch) -> None:
    monkeypatch.setattr(
        cli,
        "colab_exec_bash",
        lambda session, script, **kw: _completed("JOB_STARTED tag=t1 pgid=4321 log=/tmp/cdb/jobs/t1/log\n"),
    )
    res_bg = runner.invoke(
        app,
        ["pull", "-s", "work", "models/m1", "/content/m1", "--background", "--tag", "t1", "--json"],
    )
    assert res_bg.exit_code == 0
    bg_data = json.loads(res_bg.stdout)["data"]
    assert bg_data["background"] is True
    assert bg_data["pgid"] == 4321

    monkeypatch.setattr(
        cli,
        "colab_exec_json",
        lambda session, code, **kw: {"tag": "t1", "kind": "pull", "state": "done", "pgid": 4321, "exit_code": 0},
    )
    res_wait = runner.invoke(app, ["jobs", "wait", "-s", "work", "--tag", "t1", "--json"])
    assert res_wait.exit_code == 0
    assert json.loads(res_wait.stdout)["data"]["state"] == "done"

    monkeypatch.setattr(
        cli,
        "colab_exec_json",
        lambda session, code, **kw: {
            "python": "3.12.4",
            "gpu": "NVIDIA H100 80GB HBM3, 81559 MiB, 0 MiB",
            "driver": "550.54.15",
            "cuda": "12.4",
            "disk_total": 100_000,
            "disk_free": 80_000,
        },
    )
    res_vm = runner.invoke(app, ["vm-info", "-s", "work", "--json"])
    assert res_vm.exit_code == 0
    vm_data = json.loads(res_vm.stdout)["data"]
    assert vm_data["cuda"] == "12.4"
    assert vm_data["driver"] == "550.54.15"


# ---------------------------------------------------------------------------
# B-a / S1: `colab exec` rc=0 with `__CDB_RC__` sentinel & tee capture
# ---------------------------------------------------------------------------


def test_ba_colab_exec_bash_parses_rc_sentinel_when_colab_returns_0(monkeypatch) -> None:
    from colab_drive_bridge import runners

    # Case 1: colab returns exit 0, but stdout has INTEGRITY_ERROR and __CDB_RC__=7
    monkeypatch.setattr(
        runners,
        "colab_exec_python",
        lambda *a, **kw: _completed("INTEGRITY_ERROR: sha256 mismatch\n__CDB_RC__=7\n", "", 0),
    )
    res = runner.invoke(app, ["unpack", "-s", "work", "--name", "env1", "--json"])
    assert res.exit_code == int(ExitCode.INTEGRITY)
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert payload["error"]["class"] == "INTEGRITY"

    # Case 2: colab returns exit 0, but stdout is missing __CDB_RC__ sentinel -> must fail non-zero
    monkeypatch.setattr(
        runners,
        "colab_exec_python",
        lambda *a, **kw: _completed("some truncated output without rc marker\n", "", 0),
    )
    res_missing = runner.invoke(app, ["push", "-s", "work", "/content/out", "run1", "--json"])
    assert res_missing.exit_code != 0
    assert json.loads(res_missing.stdout)["ok"] is False


def test_ba_run_local_tee_streams_and_captures_output() -> None:
    import sys
    from colab_drive_bridge.runners import run_local

    proc = run_local(
        [sys.executable, "-c", "print('hello_tee'); print('__CDB_RC__=0')"],
        capture=False,
        stream_to_stderr=True,
    )
    assert "hello_tee" in proc.stdout
    assert "__CDB_RC__=0" in proc.stdout

    with pytest.raises(CommandError) as exc_info:
        run_local(
            [sys.executable, "-c", "import sys; print('err_detail', file=sys.stderr); sys.exit(2)"],
            capture=False,
            stream_to_stderr=True,
        )
    assert exc_info.value.returncode == 2
    assert "err_detail" in exc_info.value.stderr


# ---------------------------------------------------------------------------
# B-c & S3: `jobs wait` on stopped/missing & `drive upload` missing local path -> exit 1 (not 5)
# ---------------------------------------------------------------------------


def test_bc_jobs_wait_exits_immediately_on_stopped_and_missing(monkeypatch) -> None:
    monkeypatch.setattr(
        cli,
        "colab_exec_json",
        lambda session, code, **kw: {"tag": "t1", "kind": "pull", "state": "stopped", "pgid": 123, "exit_code": None},
    )
    res_stopped = runner.invoke(app, ["jobs", "wait", "-s", "work", "--tag", "t1", "--json"])
    assert res_stopped.exit_code == int(ExitCode.UNKNOWN)
    p_stopped = json.loads(res_stopped.stdout)
    assert p_stopped["ok"] is False
    assert p_stopped["data"]["state"] == "stopped"

    monkeypatch.setattr(
        cli,
        "colab_exec_json",
        lambda session, code, **kw: {"tag": "t2", "state": "missing", "pgid": None, "exit_code": None},
    )
    res_missing = runner.invoke(app, ["jobs", "wait", "-s", "work", "--tag", "t2", "--json"])
    assert res_missing.exit_code == int(ExitCode.UNKNOWN)
    p_missing = json.loads(res_missing.stdout)
    assert p_missing["ok"] is False
    assert p_missing["data"]["state"] == "missing"


def test_s3_drive_upload_missing_local_path_exits_1_not_5(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.bin"
    res = runner.invoke(app, ["drive", "upload", str(missing), "runs/x/f.bin", "--json"])
    assert res.exit_code == int(ExitCode.UNKNOWN)
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert payload["data"]["state"] == "missing"


# ---------------------------------------------------------------------------
# P0-5, P0-3, P1-3: watch mirror/bwlimit + --hub-rel on push/pull/watch
# ---------------------------------------------------------------------------


def test_p0_watch_start_mirror_bwlimit_and_hub_rel(monkeypatch) -> None:
    captured_scripts: list[str] = []

    def fake_exec(session: str, script: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        captured_scripts.append(script)
        return _completed("JOB_STARTED tag=ckpt pgid=4321 log=/tmp/cdb/jobs/ckpt/log\n")

    monkeypatch.setattr(cli, "colab_exec_bash", fake_exec)

    res = runner.invoke(
        app,
        [
            "watch",
            "start",
            "-s",
            "work",
            "/content/mlr/ckpt",
            "ckpt/run-01",
            "--tag",
            "ckpt",
            "--mode",
            "mirror",
            "--max-delete",
            "12",
            "--min-age",
            "3m",
            "--bwlimit",
            "25M",
            "--hub-rel",
            "--json",
        ],
    )
    assert res.exit_code == 0
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["data"]["target"] == "gdrive:colab_hub/ckpt/run-01"
    assert payload["data"]["mode"] == "mirror"
    assert payload["data"]["bwlimit"] == "25M"

    # Invalid mode exits USAGE (2)
    res_bad = runner.invoke(
        app,
        ["watch", "start", "-s", "work", "/content/mlr/ckpt", "ckpt/run-01", "--mode", "bogus", "--json"],
    )
    assert res_bad.exit_code == int(ExitCode.USAGE)
    assert json.loads(res_bad.stdout)["error"]["class"] == "USAGE"


def test_p1_3_push_and_pull_hub_rel_option(monkeypatch) -> None:
    monkeypatch.setattr(cli, "colab_exec_bash", lambda *a, **kw: _completed("OK\n"))

    # Default push remains under colab_hub/files/
    res_default = runner.invoke(
        app, ["push", "-s", "work", "/content/out", "ckpt/run-01", "--json"]
    )
    assert res_default.exit_code == 0
    assert json.loads(res_default.stdout)["data"]["target"] == "gdrive:colab_hub/files/ckpt/run-01"

    # With --hub-rel, push writes directly under colab_hub/
    res_hub = runner.invoke(
        app, ["push", "-s", "work", "/content/out", "ckpt/run-01", "--hub-rel", "--json"]
    )
    assert res_hub.exit_code == 0
    assert json.loads(res_hub.stdout)["data"]["target"] == "gdrive:colab_hub/ckpt/run-01"

    # With --hub-rel, pull reads directly under colab_hub/
    res_pull = runner.invoke(
        app, ["pull", "-s", "work", "ckpt/run-01", "/content/ckpt", "--hub-rel", "--json"]
    )
    assert res_pull.exit_code == 0
    assert json.loads(res_pull.stdout)["data"]["source"] == "gdrive:colab_hub/ckpt/run-01"


# ---------------------------------------------------------------------------
# Skill v0.2: watch.start / watch.stop tighten exec timeout to 45s (fail fast)
# ---------------------------------------------------------------------------


def test_v02_watch_start_and_stop_tighten_exec_timeout_to_45s(monkeypatch) -> None:
    from colab_drive_bridge import runners

    calls: list[dict[str, Any]] = []

    def fake_exec(session: str, script: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(dict(kw))
        if "stop_one" in script:
            return _completed("JOB_STOPPED tag=mlr-ckpt pgid=123\n")
        return _completed("JOB_STARTED tag=mlr-ckpt pgid=123 log=/tmp/cdb/jobs/mlr-ckpt/log\n")

    monkeypatch.setattr(cli, "colab_exec_bash", fake_exec)

    r_start = runner.invoke(
        app, ["watch", "start", "-s", "work", "/content/mlr/ckpt", "ckpt/r1", "--tag", "mlr-ckpt", "--json"]
    )
    assert r_start.exit_code == 0
    assert calls[-1]["timeout"] == 45
    assert calls[-1]["local_timeout"] == 45

    r_stop = runner.invoke(app, ["watch", "stop", "-s", "work", "--tag", "mlr-ckpt", "--grace", "30", "--json"])
    assert r_stop.exit_code == 0
    assert calls[-1]["timeout"] == 45
    assert calls[-1]["local_timeout"] == 45

    r_stop_long = runner.invoke(app, ["watch", "stop", "-s", "work", "--tag", "mlr-ckpt", "--grace", "60", "--json"])
    assert r_stop_long.exit_code == 0
    assert calls[-1]["timeout"] == 75
    assert calls[-1]["local_timeout"] == 75

    # Verify colab_exec_python honors explicit local_timeout=45 and does not inflate short timeout<=60 to 120s
    seen_local_timeouts: list[int | None] = []
    monkeypatch.setattr(runners, "colab_cmd_prefix", lambda cfg=None: ["colab"])

    def fake_run_local(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen_local_timeouts.append(kw.get("timeout"))
        return _completed("OK\n")

    monkeypatch.setattr(runners, "run_local", fake_run_local)
    runners.colab_exec_python("work", "print(1)", timeout=45, local_timeout=45)
    runners.colab_exec_python("work", "print(1)", timeout=45)
    runners.colab_exec_python("work", "print(1)", timeout=300)
    assert seen_local_timeouts == [45, 55, 360]
