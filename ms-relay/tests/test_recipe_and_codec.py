import os
import stat
import subprocess
import sys

import pytest
import zstandard
from conftest import REPO, TOKEN, TOKEN_AI
from test_recipes import BASE

from ms_relay.manifest import digest


@pytest.mark.parametrize(
    "expr",
    [
        "$ML_INPUT_DIR",
        "$" + "{ML_INPUT_DIR}",
        "../inputs/*",
        "../inputs/.",
        "'../inputs'",
        '"../inputs/"',
        '"../inputs"/*',
        "../inputs/images/..",
        "../inputs/??*",
    ],
)
def test_prep_forbidden(cli, expr):
    cli(
        "recipe",
        "preprocess-to-ms",
        *BASE[2:],
        "--prep-cmd",
        f"cp -r {expr} payload",
        rc=8,
    )


def test_prep_tokenizer(cli):
    command = cli(
        "recipe",
        "preprocess-to-ms",
        *BASE[2:],
        "--prep-cmd",
        "python3 tokenizer.py ../inputs/images --tokens 512",
        "--ensure-modelscope",
    )["command"]
    assert command[:2] == ["sh", "-c"]
    assert command[2].startswith("PY=$(command -v python3 || command -v python)")
    assert '"$PY" -m pip' in command[2] and 'exec "$PY"' in command[2]


@pytest.mark.parametrize(
    "dest",
    ["/home/alice/work/datasets/demo", r"D:\work\datasets\demo", r"\\share\drive\data"],
)
def test_cross_os_dag(cli, dest):
    args = ["recipe", "colab-to-remote", *BASE[2:], "--pull-dest", dest]
    cli(*args, rc=2)
    dag = cli(*args, "--pull-needs", "A100")
    pull = dag["pull_remote"]
    assert pull["needs"]["preferences"] == ["A100"]
    assert pull["command"][0] == dag["push_colab"]["command"][0] == "python3"
    assert "--require-persistent-dest" in pull["command"] and dest in pull["command"]


@pytest.mark.parametrize(
    "key",
    [
        "ML_WORK_DIR",
        "ML_INPUT_DIR",
        "ML_CODE_DIR",
        "ML_RESUME_DIR",
        "ML_OUTPUT_DIR",
        "ML_CKPT_DIR",
        "ML_STOP_FILE",
        "cwd",
    ],
)
def test_runtime_sandbox(cli, store, tmp_path, monkeypatch, key):
    folder = tmp_path / key
    folder.mkdir()
    if key == "cwd":
        monkeypatch.chdir(folder)
    elif key == "ML_STOP_FILE":
        monkeypatch.setenv(key, str(folder / "STOP"))
    else:
        monkeypatch.setenv(key, str(folder))
    cli("pull", REPO, folder / "dest", "--require-persistent-dest", rc=8)
    store.api.whoami.assert_not_called()
    assert not (folder / "dest").exists()


@pytest.mark.parametrize("layout", ["full", "work_only", "siblings_only"])
def test_whole_sandbox(cli, store, tmp_path, pushed, monkeypatch, layout):
    root = tmp_path / "sandbox"
    for name in (
        "work",
        "ckpt",
        "control",
        "sibling",
        "inputs",
        "code",
        "out",
        "resume",
    ):
        (root / name).mkdir(parents=True)
    monkeypatch.chdir(root / "work")
    if layout != "siblings_only":
        monkeypatch.setenv("ML_WORK_DIR", str(root / "work"))
    if layout != "work_only":
        monkeypatch.setenv("ML_INPUT_DIR", str(root / "inputs"))
        monkeypatch.setenv("ML_CODE_DIR", str(root / "code"))
    if layout == "full":
        monkeypatch.setenv("ML_OUTPUT_DIR", str(root / "out"))
        monkeypatch.setenv("ML_RESUME_DIR", str(root / "resume"))
        monkeypatch.setenv("ML_CKPT_DIR", str(root / "ckpt"))
        monkeypatch.setenv("ML_STOP_FILE", str(root / "control/STOP"))
    store.api.whoami.reset_mock()
    for name in ("ckpt", "control", "sibling"):
        dest = root / name / "data"
        cli("pull", REPO, dest, "--require-persistent-dest", rc=8)
        assert not dest.exists()
    store.api.whoami.assert_not_called()
    dest = tmp_path / "outside/work/data"
    cli("pull", REPO, dest, "--require-persistent-dest")
    assert (dest / "a").read_bytes() == b"alpha"


def test_host_paths(cli, store, tmp_path, pushed, monkeypatch):
    cwd = tmp_path / "run_cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    for path in (
        "relative",
        "../work/data",
        "/mnt/linux" if os.name == "nt" else r"D:\data\demo",
    ):
        cli("pull", REPO, path, "--require-persistent-dest", rc=8)
    dest = tmp_path / "work/datasets"
    cli("pull", REPO, dest, "--require-persistent-dest")
    assert (dest / "a").is_file()


def test_readonly_multi_consume(cli, store, tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    inputs = tmp_path / "inputs"
    monkeypatch.chdir(work)
    monkeypatch.setenv("ML_INPUT_DIR", str(inputs))
    modes = {}
    for name in ("images", "labels"):
        folder = inputs / name / "sub"
        folder.mkdir(parents=True)
        (folder / "f").write_bytes(b"data")
        for path in (folder / "f", folder, folder.parent):
            path.chmod(0o555 if path.is_dir() else 0o444)
            modes[path] = path.stat().st_mode
    (inputs / "auth.txt").write_text(TOKEN)
    cmd = cli(*BASE, "--input-root", "store://data/labels", "--consume")["command"]
    assert cmd[0] == cmd[6] == "python3"
    subprocess.run(
        [sys.executable, *cmd[1:6], sys.executable, "-c", "pass"], check=True
    )
    for path in (work / "payload").rglob("*"):
        assert path.stat().st_mode & stat.S_IWUSR
    assert len(cli(*cmd[8:])["consumed_files"]) == 2
    assert not list((work / "payload").rglob("f"))
    assert all(p.stat().st_mode == mode for p, mode in modes.items())
    assert (inputs / "images/sub/f").read_bytes() == b"data"


@pytest.mark.parametrize(
    "backend,network", [("module", "direct"), ("cli", "direct"), ("cli", "env")]
)
def test_zstd_real_frame_and_damaged_archive(
    cli, store, tmp_path, src, monkeypatch, backend, network
):
    from ms_relay import packer

    monkeypatch.setenv("MODELSCOPE_API_TOKEN", TOKEN)
    monkeypatch.setenv("MODELSCOPE_API_TOKEN_AI", TOKEN_AI)
    common = ["--endpoint", "cn", "--network", network]
    if backend == "module":
        monkeypatch.setattr(packer, "zstd_backend", lambda: zstandard)
    else:
        popen = subprocess.Popen

        def simulate(argv, **kwargs):
            assert argv[:2] == ["zstd", "-q"]
            operation = (
                "ZstdCompressor().compress"
                if argv[2] == "-c"
                else "ZstdDecompressor().decompress"
            )
            program = (
                "import sys,os,zstandard as z\n"
                "assert not any(k.startswith('MODELSCOPE_API_TOKEN') for k in os.environ)\n"
                f"sys.stdout.buffer.write(z.{operation}(sys.stdin.buffer.read()))"
            )
            return popen([sys.executable, "-c", program], **kwargs)

        monkeypatch.setattr(packer, "zstd_backend", lambda: "zstd")
        monkeypatch.setattr(subprocess, "Popen", simulate)
    cli(
        "push",
        src,
        "--transfer-id",
        "demo",
        "--mode",
        "pack",
        "--compress",
        "zstd",
        *common,
    )
    m = store.manifest
    part = m["parts"][0]
    path = part["remote_path"]
    raw = store.data[path]
    assert raw.startswith(bytes.fromhex("28b52ffd")) and digest(raw) == part["sha256"]
    cli("pull", REPO, tmp_path / "good", *common)
    assert (tmp_path / "good/a").read_bytes() == b"alpha"
    damaged = b"\0" * 4 + raw[4:]
    store.data[path] = damaged
    part["sha256"] = digest(damaged)
    store.alter(m)
    cli("pull", REPO, tmp_path / "bad", *common, rc=7)
    assert os.environ["MODELSCOPE_API_TOKEN_AI"] == TOKEN_AI
    assert (
        os.environ["MODELSCOPE_API_TOKEN"]
        == os.environ["MODELSCOPE_API_TOKEN_CN"]
        == TOKEN
    )
    assert not (tmp_path / "bad/a").exists()
