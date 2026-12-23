import ast
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest
from conftest import TOKEN

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "standalone/ms_relay_standalone.py"


def test_sync():
    build = runpy.run_path(str(ROOT / "scripts/build_standalone.py"))["build"]
    assert SCRIPT.read_bytes() == build()
    for node in ast.walk(ast.parse(SCRIPT.read_bytes())):
        if isinstance(node, ast.ImportFrom):
            assert not node.level and node.module.split(".")[0] not in (
                "typer",
                "rich",
                "ms_relay",
            )
        if isinstance(node, ast.Import):
            assert not any(
                i.name.split(".")[0] in ("typer", "rich", "ms_relay")
                for i in node.names
            )


BOOT = """
import sys,runpy,types,os,urllib.parse
script=sys.argv.pop(1)
if script:
    sys.modules.update(typer=None,rich=None,ms_relay=None)
class HubApi:
    def __init__(self,*,token,endpoint):
        self.openapi=self.legacy=types.SimpleNamespace()
        self.username="tester"
        print("SDK noise",token,urllib.parse.quote(token,safe=""))
    def whoami(self):
        if os.getenv("FAIL"):
            raise TimeoutError(os.environ["MODELSCOPE_API_TOKEN"])
        return self
sdk=types.ModuleType("modelscope_hub.api")
sdk.HubApi=HubApi
sys.modules["modelscope_hub.api"]=sdk
if script:
    runpy.run_path(script,run_name="__main__")
else:
    from ms_relay.cli import app
    app()
"""


@pytest.mark.parametrize(
    "args,rc",
    [
        (["doctor"], 0),
        (["doctor", "--verbose"], 6),
        (["push", "--token", TOKEN], 2),
        (["status", "alice/data", "--from-receipt", "r"], 2),
        (["pull", "abc", "out", "--clean"], 8),
        (["pull", "a", "b", "--workers", "17"], 2),
        (["push", "missing", "--mode", "raw", "--compress", "gzip"], 2),
        (
            [
                "recipe",
                "drive-to-ms",
                "--token-uri",
                "store://secure/key",
                "--input-root",
                "store://data/images",
                "--transfer-id",
                "demo",
            ],
            0,
        ),
        (["recipe", "drive-to-ms", "--token-uri", "plain"], 8),
        (["unknown"], 2),
    ],
)
def test_parity(args, rc, tmp_path):
    env = os.environ.copy()
    if rc == 6:
        env["FAIL"] = "1"
    results = []
    for script in ("", str(SCRIPT)):
        proc = subprocess.run(
            [sys.executable, "-c", BOOT, script, "--json", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == rc, (proc.stdout, proc.stderr)
        assert (
            TOKEN not in proc.stdout + proc.stderr
            and quote(TOKEN, safe="") not in proc.stdout + proc.stderr
        )
        assert len(proc.stdout.splitlines()) == 1
        if args[0] == "doctor":
            assert "SDK noise" in proc.stderr
        payload = json.loads(proc.stdout)
        payload.pop("duration_s", None)
        assert payload["ok"] == (rc == 0)
        results.append(payload)
    assert results[0] == results[1]
