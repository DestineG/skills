import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from conftest import TOKEN

BASE = [
    "recipe",
    "drive-to-ms",
    "--token-uri",
    "store://private/auth.txt",
    "--input-root",
    "store://data/images",
    "--transfer-id",
    "demo",
]
ORCH = Path("D:/Projects/tools/ml-orchestrator-v2/src")


def make(cli, kind, *extra):
    if kind == "ms-to-drive":
        return cli(
            "recipe",
            kind,
            "--token-uri",
            BASE[3],
            "--namespace",
            "alice",
            "--transfer-id",
            "demo",
            *extra,
        )
    return cli(
        "recipe",
        kind,
        *BASE[2:],
        *extra,
        *(
            ["--prep-cmd", "python prepare.py", "--consume"]
            if kind == "preprocess-to-ms"
            else ["--pull-dest", "/mnt/datasets/demo", "--pull-needs", "A100"]
            if kind == "colab-to-remote"
            else []
        ),
    )


@pytest.mark.parametrize(
    "kind", ["drive-to-ms", "preprocess-to-ms", "ms-to-drive", "colab-to-remote"]
)
@pytest.mark.parametrize("interpreter", [None, "python"])
def test_contract(cli, kind, monkeypatch, interpreter):
    doc = make(cli, kind, *(["--python", interpreter] if interpreter else []))
    dag = kind == "colab-to-remote"
    nodes = doc if dag else {"task": doc}
    for node in nodes.values():
        if kind == "preprocess-to-ms":
            if interpreter:
                assert node["command"][2].startswith("PY=python && ")
        else:
            assert node["command"][0] == (interpreter or "python3")
        expected = "A100" if dag and node is doc["pull_remote"] else "CPU"
        assert node["needs"] == dict(preferences=[expected], ram_gb=12, disk_gb=60)
        assert (
            node["env"] == {}
            and node["input_cache"] == "off"
            and BASE[3] in node["inputs"]
        )
        assert "../inputs" not in node["command"]
        assert TOKEN not in json.dumps(node)
    if dag:
        assert doc["pull_remote"]["deps"] == ["push_colab"]
        assert doc["pull_remote"]["inputs"] == [
            "@push_colab/relay_receipt.json",
            BASE[3],
        ]
        assert "/mnt/datasets/demo" in doc["pull_remote"]["command"]
        assert doc["push_colab"]["required_outputs"] == ["relay_receipt.json"]
    elif kind == "ms-to-drive":
        assert (
            doc["required_outputs"] == ["payload.tar"]
            and "../out/payload.tar" in doc["command"]
        )
    else:
        assert doc["required_outputs"] == ["relay_receipt.json"]
        assert (
            "../inputs/images" in doc["command"]
            if kind == "drive-to-ms"
            else "../work/payload" in doc["command"][-1]
        )
    # ml-orchestrator-v2 itself requires Python 3.12 (PEP 695 type aliases).
    if ORCH.is_dir() and sys.version_info >= (3, 12):
        monkeypatch.setattr(sys, "dont_write_bytecode", True)
        monkeypatch.syspath_prepend(str(ORCH))
        from ml_orch_v2 import workflow
        from ml_orch_v2.types import TaskSpec

        workflow.validate(nodes)
        for task in nodes.values():
            TaskSpec.parse({k: v for k, v in task.items() if k != "deps"})


def test_sandbox(cli, store, tmp_path, monkeypatch):
    work = tmp_path / "work"
    for name in ("work", "out", "inputs/images", "code"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "inputs/auth.txt").write_text(TOKEN)
    (tmp_path / "inputs/images/a").write_bytes(b"image")
    monkeypatch.chdir(work)
    push = make(cli, "drive-to-ms")
    cli(*push["command"][2:])
    assert (tmp_path / "out/relay_receipt.json").is_file()
    assert list(store.data.values()).count(
        b"image"
    ) == 1 and TOKEN.encode() not in b"".join(store.data.values())
    pull = make(cli, "ms-to-drive")
    argv = pull["command"]
    cli(*argv[6:])
    subprocess.run(
        [sys.executable, "-c", argv[2], argv[3], sys.executable, "-c", "pass"],
        check=True,
    )
    with tarfile.open(tmp_path / "out/payload.tar") as tar:
        assert tar.extractfile("./a").read() == b"image"


def test_multi_root(cli):
    spec = cli(*BASE, "--input-root", "store://data/labels", "--ensure-modelscope")
    assert "images" in spec["command"][-1] and "labels" in spec["command"][-1]
    assert spec["input_roots"] == ["store://data/images", "store://data/labels"]


@pytest.mark.parametrize(
    "bad",
    [
        "plaintext",
        "store://dir/../token",
        "store://secret@user/file",
        "store://x/images",
        "store://data/images/key",
        "store://dir/relay_receipt.json",
    ],
)
def test_no_secret(cli, bad):
    cli(*BASE[:3], bad, *BASE[4:], rc=8)


def test_guards(cli):
    cli(*BASE, "--consume", rc=8)
    for dest in ("", "../work", "/tmp/dest", "/mnt/../work"):
        cli("recipe", "colab-to-remote", *BASE[2:], "--pull-dest", dest, rc=8)
    cli(
        "recipe",
        "ms-to-drive",
        "--token-uri",
        BASE[3],
        "--repo",
        "alice/shared",
        "--transfer-id",
        "demo",
        "--output-archive",
        "../file",
        rc=8,
    )
