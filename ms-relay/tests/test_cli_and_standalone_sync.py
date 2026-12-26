import ast
import json
import multiprocessing
import os
import runpy
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from conftest import REPO, TOKEN, TOKEN_AI, TOKENS, assert_no_tokens

from ms_relay import standalone_entry, transfer
from ms_relay.config import ResolvedSite
from ms_relay.hub import Hub
from ms_relay.manifest import location

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "standalone/ms_relay_standalone.py"


def offline_env(*paths):
    keys = (
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "HOME",
        "USERPROFILE",
        "TMP",
        "TEMP",
        "TMPDIR",
        "MODELSCOPE_HOME",
        "MODELSCOPE_CACHE",
        "MODELSCOPE_API_TOKEN_CN",
        "MODELSCOPE_API_TOKEN_AI",
    )
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env["PYTHONPATH"] = os.pathsep.join(map(str, (*paths, ROOT / "src")))
    env["PYTHONNOUSERSITE"] = "1"
    return env


def test_sync():
    build = runpy.run_path(str(ROOT / "scripts/build_standalone.py"))["build"]
    assert SCRIPT.read_bytes() == build()
    assert b"unittest.mock" not in SCRIPT.read_bytes()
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
import sys,runpy,types,os,urllib.parse,socket
from pathlib import Path
def offline(*args, **kwargs):
    raise AssertionError("Network forbidden")
socket.socket.connect=socket.getaddrinfo=offline
script=sys.argv.pop(1)
if script:
    sys.modules.update(typer=None,rich=None,ms_relay=None)
expected={"cn":os.environ["MODELSCOPE_API_TOKEN_CN"],"ai":Path("ai-key").read_text()}
class HubApi:
    def __init__(self,*,token,endpoint):
        assert not any(k.startswith("MODELSCOPE_API_TOKEN") for k in os.environ)
        self.site=endpoint.rsplit(".",1)[-1]
        assert endpoint=="https://www.modelscope."+self.site
        assert token==expected[self.site]
        self.openapi=self.legacy=types.SimpleNamespace()
        self.username={"cn":"alice","ai":"bob"}[self.site]
        print("SDK noise",token,urllib.parse.quote(token,safe=""))
    def whoami(self):
        if os.getenv("INTERRUPT"):
            raise KeyboardInterrupt()
        if os.getenv("FAIL")==self.site:
            raise TimeoutError(expected[self.site])
        return self
    def list_repo_files(self, **kwargs):
        return []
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
        (["doctor", "--token-file-ai", "ai-key", "--endpoint", "auto"], 0),
        (["doctor", "--token-file", "ai-key", "--endpoint", "ai"], 0),
        (["doctor", "--token-file", "ai-key", "--endpoint", "auto"], 2),
        (["ls", "--all-sites", "--repo", "alice/shared", "--config", "dual.toml"], 0),
        (
            [
                "push",
                "input",
                "--token-file-ai",
                "ai-key",
                "--transfer-id",
                "demo",
                "--no-resume",
                "--dry-run",
            ],
            0,
        ),
        (["push", "input", "--config", "dual.toml", "--transfer-id", "demo"], 2),
        (
            [
                "push",
                "input",
                "--config",
                "dual.toml",
                "--resume-from",
                "locator",
                "--endpoint",
                "cn",
            ],
            8,
        ),
        (["push", "input", "--resume-from", "locator"], 3),
        (["status", "--from-receipt", "locator"], 8),
        (
            [
                "push",
                "input",
                "--namespace",
                "alice",
                "--transfer-id",
                "demo",
                "--endpoint",
                "cn",
            ],
            1,
        ),
        (["push", "--token", TOKEN], 2),
        (["status", "alice/data", "--from-receipt", "r"], 2),
        (["pull", "abc", "out", "--clean"], 8),
        (["pull", "a", "b", "--workers", "17"], 2),
        (["pull", "a", "b", "--stall-timeout", "nan"], 2),
        (["clean", REPO, "--retries", "-1"], 2),
        (
            [
                "recipe",
                "ms-to-drive",
                "--endpoint",
                "cn",
                "--namespace",
                "alice",
                "--token-uri",
                "store://secure/key",
                "--transfer-id",
                "demo",
                "--workers",
                "2",
                "--stall-timeout",
                "12.5",
                "--merge",
            ],
            0,
        ),
        (["push", "missing", "--mode", "raw", "--compress", "gzip"], 2),
        (
            [
                "recipe",
                "drive-to-ms",
                "--endpoint",
                "ai",
                "--token-uri-cn",
                "store://secure/key-cn",
                "--token-uri-ai",
                "store://secure/key-ai",
                "--input-root",
                "store://data/images",
                "--transfer-id",
                "demo",
            ],
            0,
        ),
        (["recipe", "drive-to-ms", "--endpoint", "cn", "--token-uri", "plain"], 8),
        (["unknown"], 2),
    ],
)
def test_parity(args, rc, tmp_path):
    env = offline_env()
    (tmp_path / "ai-key").write_text(TOKEN_AI)
    (tmp_path / "input").write_bytes(b"payload")
    (tmp_path / "dual.toml").write_text('[sites.ai]\ntoken_file="ai-key"')
    (tmp_path / "locator").write_text(
        json.dumps(dict(location("ai", REPO, "demo", False), state="in_progress"))
    )
    if rc == 6 or "--token-file-ai" in args:
        env["FAIL"] = "cn"
    if rc == 1:
        env["INTERRUPT"] = "1"
    results = []
    for script in ("", str(SCRIPT)):
        proc = subprocess.run(
            [sys.executable, "-c", BOOT, script, "--json", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert proc.returncode == rc, (proc.stdout, proc.stderr)
        assert_no_tokens(proc.stdout + proc.stderr)
        assert len(proc.stdout.splitlines()) == 1
        payload = json.loads(proc.stdout)
        for details in payload.get("data", {}).get("sites", {}).values():
            details.pop("rtt_ms", None)
        if "--dry-run" in args:
            assert payload["data"]["site"] == "ai" and payload["data"]["dry_run"]
        if "--all-sites" in args:
            assert set(payload["data"]["sites"]) == {"cn", "ai"}
        if "--resume-from" in args or "--from-receipt" in args:
            assert "SDK noise" not in proc.stderr
        if args[0] == "doctor":
            assert ("SDK noise" in proc.stderr) == (rc != 2)
            if "--token-file-ai" in args:
                assert payload["data"]["site"] == "ai"
                assert payload["data"]["selection_reason"] == "fallback_only_healthy"
        if "--token-uri-ai" in args:
            assert "store://secure/key-cn" not in proc.stdout
            assert "store://secure/key-ai" in proc.stdout
        if rc == 1:
            assert payload["data"]["repo_id"] == REPO
            assert "--resume --transfer-id demo" in payload["data"]["resume_hint"]
        payload.pop("duration_s", None)
        assert payload["ok"] == (rc == 0)
        results.append(payload)
    assert results[0] == results[1]


@pytest.fixture
def offline_sdk(tmp_path_factory, pushed, store, monkeypatch, cli, src):
    # Spawn imports a fresh SDK. Give both interpreters the same offline files.
    # Keep the full staging path usable on Windows hosts with MAX_PATH limits.
    tmp_path = tmp_path_factory.mktemp("hub")
    monkeypatch.setenv("MODELSCOPE_API_TOKEN_AI", TOKEN_AI)
    (src / "a").write_bytes(b"beta")
    cli(
        "push", src, "--namespace", "alice", "--transfer-id", "demo", "--endpoint", "ai"
    )
    sdk = tmp_path / "modelscope_hub"
    sdk.mkdir()
    (sdk / "__init__.py").touch()
    (sdk / "api.py").write_text(
        """
import os, sys, threading, urllib.request, socket
from pathlib import Path
from types import SimpleNamespace
root = Path(__file__).parent.parent

def offline(*args, **kwargs):
    raise AssertionError("Network forbidden")
socket.socket.connect = socket.getaddrinfo = offline

class HubApi:
    def __init__(self, *, token, endpoint):
        assert not any(k.startswith('MODELSCOPE_API_TOKEN') for k in os.environ)
        self.site = endpoint.rsplit('.', 1)[-1]
        assert endpoint == 'https://www.modelscope.' + self.site
        assert token == (root / (self.site + '-key')).read_text()
        assert token not in repr(sys.argv)
        assert not urllib.request.getproxies()
        self.openapi = self.legacy = SimpleNamespace()
        self.username = {'cn': 'alice', 'ai': 'bob'}[self.site]
        print('SDK noise', token)

    def whoami(self):
        return self

    def download_file(self, *, file_path, local_dir, **kw):
        path = Path(local_dir) / file_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if file_path.endswith('.part'):
            assert self.legacy._timeout == (60, 60)
            assert kw['expected_sha256'] and kw['file_size']
            if (root / 'stall').exists():
                (root / 'stall').rename(root / 'started')
                with path.open('wb') as out:
                    out.write(b'x')
                    out.flush()
                    threading.Event().wait(30)
                raise AssertionError('worker was not terminated')
            if (root / 'offline').exists():
                raise TimeoutError()
        path.write_bytes((root / 'remote' / self.site / file_path).read_bytes())
        return path
""",
        encoding="utf8",
    )
    for site, token in TOKENS.items():
        (tmp_path / (site + "-key")).write_text(token)
        for name, content in store.repos[site, REPO].items():
            path = tmp_path / "remote" / site / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    return tmp_path


def test_real_worker_reaped_before_cleanup_and_retry(cli, offline_sdk, monkeypatch):
    base = offline_sdk
    (base / "stall").touch()
    hub = Hub(ResolvedSite("cn", TOKEN, "direct"), 60)
    hub.user = "alice"
    hub.worker = ("direct", "cn", TOKEN, 60)
    monkeypatch.setattr(standalone_entry, "connect", lambda *args, **kwargs: hub)
    context = multiprocessing.get_context("spawn")
    spawn = context.Process
    rmtree = transfer.shutil.rmtree
    events = []
    processes = []
    threads = set(threading.enumerate())

    def process(**kwargs):
        obj = spawn(**kwargs)
        processes.append(obj)
        events.append("start")
        return obj

    def cleanup(path, *args, **kwargs):
        if processes:
            assert not multiprocessing.active_children()
            with pytest.raises(ValueError, match="closed"):
                processes[-1].is_alive()
            events.append("cleanup")
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(context, "Process", process)
    monkeypatch.setattr(transfer.shutil, "rmtree", cleanup)
    dest = base / "dest"
    result = cli(
        "pull",
        REPO,
        dest,
        "--endpoint",
        "cn",
        "--workers",
        1,
        "--retries",
        1,
        "--stall-timeout",
        2,
    )
    assert (base / "started").exists()
    assert result["restored"] == 2 and (dest / "a").read_bytes() == b"alpha"
    assert events == ["start", "cleanup"] * 3
    assert not set(threading.enumerate()) - threads


@pytest.mark.parametrize("site", ["cn", "ai"])
def test_pull_execution_parity(offline_sdk, site):
    results = []
    for name, cmd in (
        ("package", ["-c", "from ms_relay.cli import app; app()"]),
        ("standalone", [str(SCRIPT)]),
    ):
        dest = offline_sdk / name
        dest.mkdir()
        (dest / "foreign").write_bytes(b"preserve")

        def pull(rc, *args, cmd=cmd, dest=dest):
            proc = subprocess.run(
                [
                    sys.executable,
                    *cmd,
                    "--json",
                    "pull",
                    REPO,
                    str(dest),
                    "--endpoint",
                    site,
                    "--workers",
                    "1",
                    "--retries",
                    "0",
                    *args,
                ],
                cwd=offline_sdk,
                env=offline_env(offline_sdk),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert proc.returncode == rc, (proc.stdout, proc.stderr)
            assert_no_tokens(proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            payload.pop("duration_s", None)
            return payload

        denied = pull(8)
        assert "--merge" in denied["error"]["message"]
        (offline_sdk / "offline").touch()
        transient = pull(6, "--merge")
        (offline_sdk / "offline").unlink()
        restored = pull(0, "--merge")
        assert (dest / "foreign").read_bytes() == b"preserve"
        assert (dest / "a").read_bytes() == (b"alpha" if site == "cn" else b"beta")
        (dest / "foreign").unlink()
        skipped = pull(0)
        assert skipped["data"]["skipped"] == 2
        results.append([denied, transient, restored, skipped])
    assert results[0] == results[1]
