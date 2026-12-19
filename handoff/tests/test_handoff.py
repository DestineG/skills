"""Offline CLI and store tests. Each test gets an isolated handoff directory."""

import io
import json
import multiprocessing
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "handoff.py"
sys.path.insert(0, str(SCRIPT.parent))
import handoff as hp

SAVE = ["save", "task", "--project", "项目", "--summary", "新进展"]


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.delenv("HANDOFF_DIR", raising=False)
    monkeypatch.delenv("HANDOFF_LOCK_TIMEOUT", raising=False)
    monkeypatch.setattr(hp, "CONFIG_PATH", tmp_path / ".handoff-config.json")
    monkeypatch.setattr(hp, "configure_stdio", lambda: None)


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    def run(*args, body="", code=0):
        monkeypatch.setattr(sys, "stdin", io.StringIO(body))
        result = hp.main(["--dir", str(tmp_path), *args])
        output = capsys.readouterr()
        assert result == code, output
        return output

    return run


@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_default_dir_uses_home(monkeypatch, platform):
    # Simulate the platform in handoff without changing pathlib's host OS.
    monkeypatch.setattr(hp, "os", SimpleNamespace(name=platform, environ=os.environ))
    assert hp.resolve_handoff_dir(None, {}) == Path.home() / "handoffs"
    assert not re.search(r"(?i)\b[a-z]:[\\/]+Projects", SCRIPT.read_text(encoding="utf-8"))


def test_directory_precedence(tmp_path, monkeypatch, capsys):
    def listed_dir(expected, *args):
        assert hp.main(list(args)) == 0
        assert f"in {expected} (archived:" in capsys.readouterr().out

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    listed_dir(tmp_path / "handoffs", "list")
    hp.CONFIG_PATH.write_text(json.dumps({"handoff_dir": str(tmp_path / "cfg")}), encoding="utf-8")
    listed_dir(tmp_path / "cfg", "list")
    monkeypatch.setenv("HANDOFF_DIR", str(tmp_path / "env"))
    listed_dir(tmp_path / "env", "list")
    listed_dir(tmp_path / "cli", "--dir", str(tmp_path / "cli"), "list")
    listed_dir(tmp_path / "cli", "list", "--dir", str(tmp_path / "cli"))


def test_lock_timeout_precedence(cli, monkeypatch):
    timeouts = []
    store_lock = hp.store_lock

    def observe(base_dir, timeout):
        timeouts.append(timeout)
        return store_lock(base_dir, timeout)

    monkeypatch.setattr(hp, "store_lock", observe)
    cli("reindex")
    hp.CONFIG_PATH.write_text('{"lock_timeout": 3.5}', encoding="utf-8")
    cli("reindex")
    monkeypatch.setenv("HANDOFF_LOCK_TIMEOUT", "2")
    cli("reindex")
    monkeypatch.setenv("HANDOFF_LOCK_TIMEOUT", "invalid")
    cli("--lock-timeout", "1.25", "reindex")
    cli("reindex", "--lock-timeout", "0.5")
    assert timeouts == [10.0, 3.5, 2.0, 1.25, 0.5]


@pytest.mark.parametrize("source", ["--lock-timeout", "HANDOFF_LOCK_TIMEOUT", "lock_timeout"])
@pytest.mark.parametrize("value", [0, -1, "bad", "nan", "inf", True, None])
def test_invalid_lock_timeout(source, value, tmp_path, monkeypatch, capsys):
    args = ["--dir", str(tmp_path), "reindex"]
    if source == "--lock-timeout":
        args.extend([source, str(value)])
    elif source == "HANDOFF_LOCK_TIMEOUT":
        monkeypatch.setenv(source, str(value))
    else:
        hp.CONFIG_PATH.write_text(json.dumps({source: value}), encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        hp.main(args)
    assert error.value.code == 2
    assert f"{source} must be" in capsys.readouterr().err
    assert not (tmp_path / ".handoff.lock").exists()


def _competing_writer(store, args, waiting):
    """Report a real failed OS lock attempt, independent of process startup speed."""
    try_lock = hp._try_lock

    def observe(lock):
        acquired = try_lock(lock)
        if not acquired:
            waiting.set()
        return acquired

    hp._try_lock = observe
    hp.CONFIG_PATH = store / "missing.json"
    sys.stdin = io.StringIO("新的内容\n")
    raise SystemExit(hp.main(["--dir", str(store), *args]))


@pytest.mark.parametrize(
    "first, second",
    [
        (["archive", "task"], SAVE),
        (["reindex"], SAVE),
        (SAVE, ["reindex", "--stale-days", "7"]),
        (["reindex"], ["reindex", "--stale-days", "7"]),
    ],
)
def test_overlapping_writers(cli, tmp_path, monkeypatch, first, second):
    cli(*SAVE[:-1], "旧进展", body="原始内容")
    ctx = multiprocessing.get_context("spawn")
    waiting = ctx.Event()
    writer = ctx.Process(target=_competing_writer, args=(tmp_path, second, waiting))
    write = hp.atomic_write

    def interleave(path, content):
        if first[0] == "archive" and path.name != "INDEX.md":
            write(path, content)  # Archive published, active file still present.
            writer.start()
            assert waiting.wait(10)
            assert (tmp_path / "active/task.md").is_file()
            return
        if first[0] != "archive" and path.name == "INDEX.md":
            # A stale index snapshot must not overwrite the second writer's index.
            writer.start()
            assert waiting.wait(10)
        write(path, content)

    monkeypatch.setattr(hp, "atomic_write", interleave)
    try:
        cli(*first, body="首次更新")
    finally:
        if writer.pid is not None:
            writer.join(15)
            if writer.is_alive():
                writer.terminate()
                writer.join()
    assert writer.exitcode == 0
    index = (tmp_path / "INDEX.md").read_text(encoding="utf-8")
    assert index.count("[task](active/task.md)") == 1
    if first[0] == "archive":
        snapshot = hp.find_archived_slug(tmp_path, "task")
        assert hp.parse_frontmatter(snapshot.read_text(encoding="utf-8"))[1] == "原始内容"
        assert "Active: 1 | Archived: 1" in index
    if second[0] == "save":
        assert cli("show", "task").out == "新的内容\n"
        assert "新进展" in index and "旧进展" not in index
    else:
        assert "Stale threshold: 7d" in index


@pytest.mark.parametrize("command", [SAVE, ["archive", "task"], ["reindex"]])
def test_contention_times_out_without_mutations(cli, tmp_path, command):
    cli(*SAVE, body="original")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    with hp.store_lock(tmp_path):
        error = cli(*command, "--lock-timeout", "0.05", body="overwrite", code=1).err
        assert "timed out waiting for handoff store lock" in error
        assert {p: p.read_bytes() for p in tmp_path.rglob("*.md")} == before
    assert hp.rebuild_index(tmp_path, 14) == (1, 0)


@pytest.mark.parametrize("edit", ["content", "replace", "mtime"])
def test_uncoordinated_edit_before_unlink(cli, tmp_path, monkeypatch, edit):
    cli(*SAVE, body="old")
    src = tmp_path / "active/task.md"
    original = src.read_bytes()
    write = hp.atomic_write

    def write_then_edit(path, content):
        write(path, content)
        if path.name == "INDEX.md":
            return
        stat = src.stat()
        mtime = stat.st_mtime_ns
        if edit == "content":
            src.write_bytes(original.replace(b"old", b"new"))
        elif edit == "replace":
            write(src, original.decode("utf-8"))
        else:
            mtime += 5_000_000_000
        os.utime(src, ns=(stat.st_atime_ns, mtime))

    monkeypatch.setattr(hp, "atomic_write", write_then_edit)
    result = cli("archive", "task", code=1)
    assert "changed during archive" in result.err
    assert cli("show", "task").out == ("new\n" if edit == "content" else "old\n")
    assert "Active: 1 | Archived: 1" in (tmp_path / "INDEX.md").read_text(encoding="utf-8")


def test_repeated_archives_numeric_order_and_active_precedence(cli, tmp_path):
    for i in range(1, 11):
        cli(*SAVE, body=f"version {i}")
        assert cli("show", "task").out == f"version {i}\n"
        cli("archive", "task", "--note", "完成")
    latest = cli("show", "task")
    assert latest.out == "version 10\n"
    assert "task--10.md" in latest.err
    assert cli("show", "task--2.md").out == "version 2\n"
    raw = cli("show", "task", "--raw").out
    assert "archive_note: 完成\n" in raw
    assert "status: done\n" in raw
    month = hp.find_archived_slug(tmp_path, "task").parent
    (month / "task--2.md").unlink()
    cli(*SAVE, body="after gap")
    cli("archive", "task")
    assert "task--11.md" in cli("show", "task").err


def test_legacy_archives_month_order_and_exact_slug(cli, tmp_path):
    for name, text in {
        "2024-12/task.md": "old",
        "2024-12/task--42.md": "earlier",
        "2025-01/task.md": "\ufeff---\r\nproject: '旧项目'\r\n---\r\n\r\n内容\r\n",
        "2025-01/task--3.md": "\ufeff无元数据\r\n第二行",
        "2025-02/task--3a.md": "unrelated",
        "2025-02/task--extra.md": "unrelated",
        "2025-02/tasks.md": "unrelated",
    }.items():
        path = tmp_path / "archive" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    assert cli("show", "task").out == "无元数据\n第二行\n"
    assert cli("show", "task--42").out == "earlier\n"
    (tmp_path / "archive/2025-01/task--3.md").unlink()
    assert cli("show", "task").out == "内容\n"


def test_numeric_task_slug_with_own_id_is_not_a_revision(cli):
    cli(*SAVE, body="original")
    cli("archive", "task")
    cli("save", "task--2025", *SAVE[2:], body="different task")
    cli("archive", "task--2025")
    assert cli("show", "task").out == "original\n"
    assert cli("show", "task--2025").out == "different task\n"


def test_real_cli_utf8_bom_crlf(tmp_path):
    command = [sys.executable, str(SCRIPT), "--dir", str(tmp_path / "存档")]
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    body = "\ufeff\r\n# 进度\r\n第二行 ✅\r\n"
    subprocess.run(command + SAVE, input=body.encode("utf-8"), check=True, env=env)
    saved = (tmp_path / "存档/active/task.md").read_bytes()
    assert not saved.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in saved
    shown = subprocess.check_output(command + ["show", "task"], env=env)
    assert shown.decode("utf-8").replace("\r\n", "\n") == "# 进度\n第二行 ✅\n"


def test_legacy_active_metadata_and_plain_markdown(cli, tmp_path):
    active = tmp_path / "active"
    active.mkdir()
    (active / "plain.md").write_bytes("\ufeff# 普通文档\r\n正文".encode("utf-8"))
    (active / "task.md").write_bytes(
        "\ufeff---\r\nproject: '项目'\r\ncustom: 保留\r\n---\r\n旧正文".encode("utf-8")
    )
    entries = json.loads(cli("list", "--format", "json").out)
    assert {e["id"]: e["summary"] for e in entries} == {"plain": "普通文档", "task": "旧正文"}
    cli("archive", "plain")
    cli("archive", "task")
    assert cli("show", "plain").out == "# 普通文档\n正文\n"
    assert "custom: 保留\n" in cli("show", "task", "--raw").out


def test_secret_locations_are_relative_to_input(cli, tmp_path):
    result = cli(
        *SAVE, "--source", "token=example_only",
        body="\ufeff\r\n正文\r\npassword=example_only\r\n", code=1,
    )
    assert "stdin line 3" in result.err
    assert "--source line 1" in result.err
    assert "example_only" not in result.err
    assert not list(tmp_path.rglob("*.md"))


@pytest.mark.parametrize("failure", ["active", "archive", "index"])
def test_replace_failure_preserves_data_and_releases_lock(cli, tmp_path, monkeypatch, failure):
    cli(*SAVE, body="previous")
    index = tmp_path / "INDEX.md"
    previous_index = index.read_bytes()
    replace = os.replace

    def fail_replace(src, dest):
        target = "index" if dest == index else dest.relative_to(tmp_path).parts[0]
        if target == failure:
            raise OSError("simulated replace failure")
        replace(src, dest)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        command = SAVE if failure == "active" else ["archive", "task"]
        assert "simulated replace failure" in cli(*command, body="new", code=1).err
    assert not list(tmp_path.rglob("*.tmp.*"))
    assert index.read_bytes() == previous_index
    assert cli("show", "task").out == "previous\n"
    expected = (0, 1) if failure == "index" else (1, 0)
    assert hp.rebuild_index(tmp_path, 14) == expected


def test_unlink_failure_keeps_both_copies(cli, tmp_path, monkeypatch):
    cli(*SAVE, body="safe")
    src = tmp_path / "active/task.md"
    unlink = Path.unlink

    def fail_unlink(path, *args, **kwargs):
        if path == src:
            raise PermissionError("simulated unlink failure")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_unlink)
        assert "simulated unlink failure" in cli("archive", "task", code=1).err
    assert cli("show", "task").out == "safe\n"
    assert hp.rebuild_index(tmp_path, 14) == (1, 1)
    cli("archive", "task")
    assert hp.rebuild_index(tmp_path, 14) == (0, 2)


def test_invalid_utf8_is_not_lossily_archived(cli, tmp_path):
    src = tmp_path / "active/task.md"
    src.parent.mkdir()
    src.write_bytes(b"invalid \xff")
    cli("archive", "task", code=1)
    assert src.read_bytes() == b"invalid \xff"
    assert hp.find_archived_slug(tmp_path, "task") is None
