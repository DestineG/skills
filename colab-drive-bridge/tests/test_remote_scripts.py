"""Tests for remote bash script generation, syntax (`bash -n`), and security (B1, B2, B4, B6, B8)."""

from __future__ import annotations

import base64
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from colab_drive_bridge.remote import (
    render_background_job_script,
    render_bootstrap_script,
    render_job_signal_script,
    render_job_stop_script,
    render_pack_script,
    render_transfer_script,
    render_unpack_script,
    render_watch_start_script,
    wrap_bash_in_python,
)


def _find_bash() -> str | None:
    """Locate a fast native bash (Git Bash on Windows, or /bin/bash on POSIX)."""
    git_bin = shutil.which("git")
    if git_bin:
        git_root = Path(git_bin).resolve().parent.parent
        for rel in ("bin/bash.exe", "usr/bin/bash.exe"):
            cand = git_root / rel
            if cand.is_file():
                return str(cand)
    bash = shutil.which("bash")
    if bash and "WindowsApps" not in bash:
        return bash
    return None


BASH_BIN = _find_bash()


def _assert_bash_syntax_ok(script: str) -> None:
    if not BASH_BIN:
        pytest.skip("No native bash available for `bash -n` syntax check")
    proc = subprocess.run(
        [BASH_BIN, "-n"],
        input=script,
        text=True,
        capture_output=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, f"bash -n failed:\n{proc.stderr}\n--- SCRIPT ---\n{script}"


# ---------------------------------------------------------------------------
# B1: Quoting safety with spaces, single quotes, `$`, and Chinese characters
# ---------------------------------------------------------------------------

TRICKY_SRC = "/content/my 'quoted' $HOME 中文 dir"
TRICKY_DEST = "gdrive:colab_hub/outputs/run '1' $USER 中文"


def test_b1_transfer_scripts_pass_bash_n() -> None:
    push_script = render_transfer_script(
        op="copy",
        src=TRICKY_SRC,
        dest=TRICKY_DEST,
        mkdir_dest=False,
        exclude=["*.tmp", "a 'b' $c"],
    )
    _assert_bash_syntax_ok(push_script)
    assert "--drive-chunk-size=128M" in push_script
    assert "--checkers=16" in push_script
    assert "--retries=5" in push_script
    assert "--multi-thread-streams=4" in push_script

    pull_script = render_transfer_script(
        op="copy",
        src=TRICKY_DEST,
        dest=TRICKY_SRC,
        mkdir_dest=True,
        checksum=True,
    )
    _assert_bash_syntax_ok(pull_script)
    assert "mkdir -p" in pull_script
    assert "--checksum" in pull_script


def test_b1_b2_watch_start_and_inner_script_pass_bash_n() -> None:
    script = render_watch_start_script(
        tag="train-01",
        src=TRICKY_SRC,
        target=TRICKY_DEST,
        interval=120,
        exclude=["*.bak"],
    )
    _assert_bash_syntax_ok(script)
    assert "setsid bash" in script
    assert "/tmp/cdb/jobs/train-01" in script

    # Extract base64-encoded inner script (run.sh) and validate it with bash -n too!
    m = re.search(r"printf '%s' ([A-Za-z0-9+/=']+) \| base64 -d > \"\$JOB_DIR/run\.sh\"", script)
    assert m is not None, "Expected base64-encoded inner watch script"
    b64_str = m.group(1).strip("'")
    inner = base64.b64decode(b64_str).decode("utf-8")
    _assert_bash_syntax_ok(inner)
    assert "--exclude=*.tmp" in inner or "'--exclude=*.tmp'" in inner
    assert "--exclude=*.partial" in inner or "'--exclude=*.partial'" in inner
    assert "--exclude=*.lock" in inner or "'--exclude=*.lock'" in inner
    assert "sleep 120" in inner


def test_b2_job_stop_and_signal_scripts_use_process_groups() -> None:
    stop_one = render_job_stop_script(tag="train-01", grace_s=30)
    _assert_bash_syntax_ok(stop_one)
    assert 'kill -TERM -- -"$pgid"' in stop_one
    assert 'kill -KILL -- -"$pgid"' in stop_one

    stop_all = render_job_stop_script(tag=None, only_kind="watch", grace_s=15)
    _assert_bash_syntax_ok(stop_all)
    assert 'kill -TERM -- -"$pgid"' in stop_all

    pause = render_job_signal_script(tag="train-01", sig="STOP")
    _assert_bash_syntax_ok(pause)
    assert 'kill -STOP -- -"$PGID"' in pause
    assert 'touch "$JOB_DIR/paused"' in pause

    resume = render_job_signal_script(tag="train-01", sig="CONT")
    _assert_bash_syntax_ok(resume)
    assert 'kill -CONT -- -"$PGID"' in resume
    assert 'rm -f "$JOB_DIR/paused"' in resume


def test_b1_b4_pack_and_unpack_scripts_pass_bash_n() -> None:
    pack_script = render_pack_script(
        src=TRICKY_SRC,
        name="env-py312",
        snap_dir="gdrive:colab_hub/snapshots/env-py312",
        created_at="2026-12-05T00:00:00Z",
        note="test 'note' $x",
        zstd_level=6,
        stream=False,
    )
    _assert_bash_syntax_ok(pack_script)
    # Atomic upload: copyto .partial -> moveto final
    assert "archive.tar.zst.partial" in pack_script
    assert "rclone moveto" in pack_script
    assert "sha256sum" in pack_script
    assert "meta.json.partial" in pack_script
    # No heredoc for meta.json (uses base64)
    assert "EOF_META" not in pack_script
    assert "base64.b64decode" in pack_script

    pack_stream = render_pack_script(
        src=TRICKY_SRC,
        name="env-py312",
        snap_dir="gdrive:colab_hub/snapshots/env-py312",
        created_at="2026-12-05T00:00:00Z",
        stream=True,
    )
    _assert_bash_syntax_ok(pack_stream)
    assert "rclone rcat" in pack_stream

    unpack_script = render_unpack_script(
        snap_dir="gdrive:colab_hub/snapshots/env-py312",
        dest=TRICKY_SRC,
        verify=True,
        stream=False,
        force=False,
    )
    _assert_bash_syntax_ok(unpack_script)
    assert ".cdb_staging_" in unpack_script
    assert "sha256sum" in unpack_script
    assert "INTEGRITY_ERROR" in unpack_script
    assert "exit 7" in unpack_script
    assert "exit 8" in unpack_script

    unpack_stream = render_unpack_script(
        snap_dir="gdrive:colab_hub/snapshots/env-py312",
        verify=False,
        stream=True,
        force=True,
    )
    _assert_bash_syntax_ok(unpack_stream)
    assert "rclone cat" in unpack_stream


def test_b8_bootstrap_script_has_no_embedded_credentials() -> None:
    full = render_bootstrap_script(
        remote_name="gdrive",
        hub_dirs=["gdrive:colab_hub/snapshots", "gdrive:colab_hub/files"],
        conf_only=False,
    )
    _assert_bash_syntax_ok(full)
    assert "refresh_token" not in full
    assert "chmod 600 /root/.config/rclone/rclone.conf" in full
    assert "mv -f /tmp/cdb_rclone.conf /root/.config/rclone/rclone.conf" in full
    assert "rclone.org/install.sh" in full

    conf_only = render_bootstrap_script(
        remote_name="gdrive",
        hub_dirs=[],
        conf_only=True,
    )
    _assert_bash_syntax_ok(conf_only)
    assert "apt-get" not in conf_only
    assert "rclone.org/install.sh" not in conf_only
    assert "BOOTSTRAP_OK" in conf_only


def test_b6_wrap_bash_in_python_has_popen_streaming_heartbeat_and_rc_sentinel() -> None:
    py_code = wrap_bash_in_python("echo hello\n", heartbeat_s=20)
    # Must be valid Python syntax
    compile(py_code, "<wrap_bash_in_python>", "exec")
    assert "subprocess.Popen" in py_code
    assert "stderr=subprocess.STDOUT" in py_code
    assert "flush=True" in py_code
    assert "[cdb-heartbeat]" in py_code
    assert "hb_interval = 20" in py_code
    assert "__CDB_RC__={rc}" in py_code


def test_bc_job_inspect_prioritizes_done_and_checks_zombie_stat() -> None:
    from colab_drive_bridge.remote import render_job_inspect_python

    py_code = render_job_inspect_python(tag="t1")
    compile(py_code, "<job_inspect>", "exec")
    assert "/proc/{pgid}/stat" in py_code
    assert "startswith('Z')" in py_code
    # `done` check must come before `elif alive:`
    assert py_code.index("(d / 'done').is_file()") < py_code.index("elif alive:")


def test_background_job_script_passes_bash_n() -> None:
    bg = render_background_job_script(
        tag="prefetch-llama",
        inner_script=render_transfer_script(
            op="copy",
            src=TRICKY_DEST,
            dest=TRICKY_SRC,
            mkdir_dest=True,
        ),
        kind="pull",
    )
    _assert_bash_syntax_ok(bg)
    assert "setsid bash" in bg
    assert "/tmp/cdb/jobs/prefetch-llama" in bg


def _extract_watch_inner(script: str) -> str:
    m = re.search(r"printf '%s' ([A-Za-z0-9+/=']+) \| base64 -d > \"\$JOB_DIR/run\.sh\"", script)
    assert m is not None, "Expected base64-encoded inner watch script"
    return base64.b64decode(m.group(1).strip("'")).decode("utf-8")


def test_p0_watch_mirror_mode_and_io_isolation_pass_bash_n() -> None:
    """P0-5 & P0-3: mode='mirror' uses rclone sync + --max-delete + --min-age 30s + --bwlimit + nice/ionice + empty guard."""
    script = render_watch_start_script(
        tag="ckpt-sync",
        src="/content/mlr/ckpt",
        target="gdrive:colab_hub/ckpt/run-01",
        interval=180,
        mode="mirror",
        max_delete=15,
        bwlimit="25M",
    )
    _assert_bash_syntax_ok(script)
    inner = _extract_watch_inner(script)
    _assert_bash_syntax_ok(inner)

    assert "rclone sync" in inner
    assert "--max-delete=15" in inner
    assert "--min-age=30s" in inner
    assert "--bwlimit=25M" in inner
    assert "nice -n 10" in inner
    assert "ionice -c2 -n7" in inner
    assert "command -v ionice" in inner
    assert "skipping mirror sync because source dir" in inner

    # Custom min_age override (e.g. 2m) and explicit empty min_age (disables --min-age)
    custom_inner = _extract_watch_inner(
        render_watch_start_script(
            tag="ckpt-2m",
            src="/content/mlr/ckpt",
            target="gdrive:colab_hub/ckpt/run-01",
            mode="mirror",
            min_age="2m",
        )
    )
    _assert_bash_syntax_ok(custom_inner)
    assert "--min-age=2m" in custom_inner

    no_age_inner = _extract_watch_inner(
        render_watch_start_script(
            tag="ckpt-no-age",
            src="/content/mlr/ckpt",
            target="gdrive:colab_hub/ckpt/run-01",
            mode="mirror",
            min_age="",
        )
    )
    _assert_bash_syntax_ok(no_age_inner)
    assert "--min-age" not in no_age_inner

    # Default copy mode preserves rclone copy without --max-delete, while still applying nice/ionice
    copy_script = render_watch_start_script(
        tag="out-sync",
        src="/content/mlr/out",
        target="gdrive:colab_hub/outputs/run-01",
        interval=120,
    )
    _assert_bash_syntax_ok(copy_script)
    copy_inner = _extract_watch_inner(copy_script)
    _assert_bash_syntax_ok(copy_inner)
    assert "rclone copy" in copy_inner
    assert "--max-delete" not in copy_inner
    assert "--min-age" not in copy_inner
    assert "nice -n 10" in copy_inner
    assert "ionice -c2 -n7" in copy_inner

    with pytest.raises(ValueError):
        render_watch_start_script(tag="bad", src="/content/x", target="gdrive:x", mode="invalid")
    with pytest.raises(ValueError):
        render_watch_start_script(tag="bad", src="/content/x", target="gdrive:x", mode="mirror", max_delete=-1)


def test_p0_watch_mirror_empty_dir_guard_skips_sync_and_protects_remote(tmp_path: Path) -> None:
    """CRITICAL #2: Empty or temp-only src dir must skip rclone sync so remote Drive ckpt/ is never wiped."""
    if not BASH_BIN:
        pytest.skip("No native bash available to execute mirror guard script")

    src_dir = tmp_path / "ckpt"
    src_dir.mkdir()
    src_posix = src_dir.as_posix()
    marker_file = (tmp_path / "rclone_called.txt").as_posix()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    rclone_stub = stub_bin / "rclone"
    rclone_stub.write_text(
        f'#!/usr/bin/env bash\nprintf "RCLONE_CALLED %s\\n" "$*" > "{marker_file}"\n',
        encoding="utf-8",
    )
    rclone_stub.chmod(0o755)

    import os

    script = render_watch_start_script(
        tag="ckpt-guard",
        src=src_posix,
        target="gdrive:colab_hub/ckpt/run-01",
        interval=1,
        mode="mirror",
        max_delete=20,
    )
    inner = _extract_watch_inner(script)
    # Run one iteration by breaking out of the while loop at `sleep 1`, with stubbed rclone on PATH.
    one_shot = inner.replace("  sleep 1\n", "  break\n")
    run_env = dict(os.environ)
    run_env["PATH"] = f"{stub_bin}{os.pathsep}{run_env.get('PATH', '')}"

    # 1) Completely empty directory -> must skip sync
    proc_empty = subprocess.run([BASH_BIN, "-c", one_shot], text=True, capture_output=True, encoding="utf-8", env=run_env)
    assert proc_empty.returncode == 0, proc_empty.stderr
    assert "WARNING: skipping mirror sync" in proc_empty.stdout
    assert not (tmp_path / "rclone_called.txt").exists()

    # 2) Directory with only temporary files (.tmp/.partial/.lock) -> must still skip sync
    (src_dir / "step_100.tmp").write_text("tmp", encoding="utf-8")
    (src_dir / "model.partial").write_text("part", encoding="utf-8")
    (src_dir / "write.lock").write_text("lock", encoding="utf-8")
    proc_tmp = subprocess.run([BASH_BIN, "-c", one_shot], text=True, capture_output=True, encoding="utf-8", env=run_env)
    assert proc_tmp.returncode == 0, proc_tmp.stderr
    assert "WARNING: skipping mirror sync" in proc_tmp.stdout
    assert not (tmp_path / "rclone_called.txt").exists()

    # 3) Directory with a real checkpoint file -> must invoke rclone sync with --max-delete=20 & --min-age=30s
    (src_dir / "model_000500.pt").write_bytes(b"ckpt-data")
    proc_real = subprocess.run([BASH_BIN, "-c", one_shot], text=True, capture_output=True, encoding="utf-8", env=run_env)
    assert proc_real.returncode == 0, proc_real.stderr
    assert "syncing (mirror)" in proc_real.stdout
    assert (tmp_path / "rclone_called.txt").exists(), f"stderr={proc_real.stderr!r}"
    called_args = (tmp_path / "rclone_called.txt").read_text(encoding="utf-8")
    assert "sync " in called_args
    assert "--max-delete=20" in called_args
    assert "--min-age=30s" in called_args


def test_v02_background_job_wrapper_detaches_stdio_and_passes_bash_n() -> None:
    """Skill v0.2: watch/background wrappers must detach stdin/stdout/stderr & disown so colab exec never hangs on pipe EOF."""
    script = render_watch_start_script(
        tag="mlr-ckpt",
        src="/content/mlr/ckpt",
        target="gdrive:colab_hub/ckpt/run-01",
        interval=180,
        mode="mirror",
    )
    _assert_bash_syntax_ok(script)
    assert '</dev/null > "$JOB_DIR/log" 2>&1 &' in script
    assert 'disown "$PGID"' in script

    # Extract base64-encoded wrapper.sh and validate both bash syntax and stdio redirection
    m = re.search(r"printf '%s' ([A-Za-z0-9+/=']+) \| base64 -d > \"\$JOB_DIR/wrapper\.sh\"", script)
    assert m is not None, "Expected base64-encoded wrapper.sh"
    wrapper = base64.b64decode(m.group(1).strip("'")).decode("utf-8")
    _assert_bash_syntax_ok(wrapper)
    assert "trap '' HUP" in wrapper
    assert "exec </dev/null >>" in wrapper
    assert "2>&1" in wrapper

    # Outer Python wrapper must pass stdin=DEVNULL and close_fds=True
    py_wrap = wrap_bash_in_python(script)
    compile(py_wrap, "<wrap_bash_in_python_v02>", "exec")
    assert "stdin=subprocess.DEVNULL" in py_wrap
    assert "close_fds=True" in py_wrap
