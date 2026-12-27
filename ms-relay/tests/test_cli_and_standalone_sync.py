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
REPLICATE = ["replicate", "--from-receipt", "locator", "--to", "ai"]


def test_cli_normalizes_grouped_interrupt_before_hub_selection(cli, monkeypatch):
    def stop(*args):
        raise BaseExceptionGroup("SDK", [KeyboardInterrupt(), TimeoutError()])

    monkeypatch.setattr(standalone_entry, "_select_hub", stop)
    error = cli("doctor", rc=1)
    assert error == {
        "class": "UNKNOWN",
        "message": "KeyboardInterrupt",
        "retryable": False,
    }


def test_mirror_docs_match_recovery_protocol():
    skill = (ROOT / "SKILL.md").read_text(encoding="utf8")
    assert len(skill.splitlines()) <= 90
    for text in (skill, (ROOT / "README.md").read_text(encoding="utf8")):
        for key in (
            "--from-receipt",
            "--receipt-out",
            "--site",
            "unverified_parts",
            "deletion_unconfirmed",
            "unconfirmed_paths",
            "partial_site_cleanup",
            "skipped_sites",
            "close_errors",
            "cleanup_error",
            "data.receipt",
        ):
            assert key in text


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
            if node.module == "unittest":
                assert all(alias.name != "mock" for alias in node.names)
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
        (["doctor", "--token-file", "", "--endpoint", "cn"], 2),
        (["doctor", "--token-file-cn="], 2),
        (["doctor", "--token-file-ai", ""], 2),
        (["doctor", "--config="], 2),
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
        (["replicate", "--from-receipt", "locator"], 2),
        (["replicate", "--to", "ai"], 2),
        ([*REPLICATE, "--consume"], 2),
        ([*REPLICATE, "--endpoint", "auto"], 2),
        (["--endpoint", "cn", *REPLICATE], 2),
        ([*REPLICATE, "--repo", "bob/shared", "--namespace", "bob"], 2),
        ([*REPLICATE, "--workers", "0"], 2),
        ([*REPLICATE, "--retries", "11"], 2),
        ([*REPLICATE, "--stall-timeout", "inf"], 2),
        (["clean", REPO, "--site", "all"], 2),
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
    if rc == 6 or (rc == 0 and "--token-file-ai" in args):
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
            if rc == 0 and "--token-file-ai" in args:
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


# Spawn imports a fresh SDK. Give both interpreters the same offline files.
OFFLINE_SDK = """
import multiprocessing, os, sys, threading, urllib.request, socket
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
root = Path(__file__).parent.parent

def offline(*args, **kwargs):
    raise AssertionError("Network forbidden")
socket.socket.connect = socket.getaddrinfo = offline

class NotExistError(Exception):
    pass

def interrupt_pair(site, path):
    primary = root / 'primary'
    if path.name == 'manifest.json':
        if not primary.exists():
            primary.write_text(site)
        else:
            assert site != primary.read_text()
            assert not multiprocessing.active_children()
            assert (root / 'sibling-failed').exists()
            assert not Path((root / 'active-path').read_text()).exists()
            (root / 'peer-started').touch()
        return
    if site != primary.read_text():
        return
    if path.name == '000000.part':
        with path.open('wb') as out:
            out.write(b'x')
            out.flush()
            (root / 'active-path').write_text(str(path))
            threading.Event().wait(15)
            raise AssertionError('sibling should have cancelled this download')
    for _ in range(100):
        if (root / 'active-path').exists():
            (root / 'sibling-failed').touch()
            raise TimeoutError()
        threading.Event().wait(0.1)
    raise AssertionError('blocked worker never started')

class HubApi:
    def __init__(self, *, token, endpoint):
        assert not any(k.startswith('MODELSCOPE_API_TOKEN') for k in os.environ)
        self.site = endpoint.rsplit('.', 1)[-1]
        assert endpoint == 'https://www.modelscope.' + self.site
        assert token == (root / (self.site + '-key')).read_text()
        assert token not in repr(sys.argv)
        assert not urllib.request.getproxies()
        self.openapi = self.legacy = SimpleNamespace()
        self.uploader = SimpleNamespace(_create_repo_fn=object())
        self.username = {'cn': 'alice', 'ai': 'bob'}[self.site]
        print('SDK noise', token)

    def whoami(self):
        return self

    def repo(self, repo_id, repo_type):
        assert repo_type == 'dataset'
        assert repo_id in ('alice/ms-relay-demo', 'bob/ms-relay-copy')
        return root / 'remote' / self.site / repo_id

    def create_repo(self, *, repo_id, repo_type, visibility, exist_ok):
        assert self.site == 'ai' and visibility == 'private' and not exist_ok
        repo = self.repo(repo_id, repo_type)
        repo.mkdir(parents=True)
        (repo / 'README.md').write_bytes(b'target boilerplate')

    def get_repo(self, *, repo_id, repo_type):
        if not self.repo(repo_id, repo_type).is_dir():
            raise NotExistError()
        return SimpleNamespace(repo_id=repo_id, visibility='private')

    def list_repo_files(self, *, repo_id, repo_type, recursive):
        assert recursive
        repo = self.repo(repo_id, repo_type)
        if not repo.is_dir():
            raise NotExistError()
        items = []
        for path in repo.rglob('*'):
            if path.is_file():
                name = path.relative_to(repo).as_posix()
                # Force a real readback in the target worker.
                missing = (self.site == 'ai' and name.endswith('.part')
                           and not (root / 'list-hashes').exists())
                sha = None if missing else sha256(path.read_bytes()).hexdigest()
                items.append(SimpleNamespace(
                    path=name, type='blob', size=path.stat().st_size, sha256=sha,
                ))
        return items

    def upload_file(self, *, repo_id, repo_type, path_or_fileobj, path_in_repo, disable_tqdm):
        assert self.site == 'ai' and self.uploader._create_repo_fn is None
        target = self.repo(repo_id, repo_type) / path_in_repo
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = path_or_fileobj
        target.write_bytes(raw if isinstance(raw, bytes) else raw.read_bytes())

    def delete_files(self, *, repo_id, repo_type, file_paths):
        repo = self.repo(repo_id, repo_type)
        assert 0 < len(file_paths) <= 100
        for name in file_paths:
            assert name.startswith('data/parts/') or name == 'manifest.json'
            (repo / name).unlink()
        return {'failed_files': []}

    def download_file(self, *, repo_id, repo_type, file_path, local_dir, **kw):
        repo = self.repo(repo_id, repo_type)
        if file_path == 'manifest.json' and (root / 'fail-first').exists():
            (root / 'fail-first').rename(root / ('failed-' + self.site))
            raise TimeoutError()
        path = Path(local_dir) / file_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if (root / 'cancel-pair').exists():
            interrupt_pair(self.site, path)
        if file_path.endswith('.part'):
            assert self.legacy._timeout == (60, 60)
            assert kw['expected_sha256'] and kw['file_size']
            if (root / 'replicating').exists():
                assert os.getenv('MODELSCOPE_DOWNLOAD_PARALLEL_WORKERS') == '2'
            if (root / 'stall').exists():
                (root / 'stall').rename(root / 'started')
                with path.open('wb') as out:
                    out.write(b'x')
                    out.flush()
                    threading.Event().wait(30)
                raise AssertionError('worker was not terminated')
            if (root / 'offline').exists():
                raise TimeoutError()
            if self.site == 'ai':
                (root / ('read-' + path.name)).touch()
        path.write_bytes((repo / file_path).read_bytes())
        return path
"""


@pytest.fixture
def offline_sdk(tmp_path_factory, store, monkeypatch, cli, src):
    # Keep the full staging path usable on Windows hosts with MAX_PATH limits.
    tmp_path = tmp_path_factory.mktemp("hub")
    cli("push", src, "--transfer-id", "demo", "--receipt-out", tmp_path / "cn.json")
    monkeypatch.setenv("MODELSCOPE_API_TOKEN_AI", TOKEN_AI)
    (src / "a").write_bytes(b"beta")
    cli(
        "push", src, "--namespace", "alice", "--transfer-id", "demo", "--endpoint", "ai"
    )
    sdk = tmp_path / "modelscope_hub"
    sdk.mkdir()
    (sdk / "__init__.py").touch()
    (sdk / "api.py").write_text(OFFLINE_SDK, encoding="utf8")
    for site, token in TOKENS.items():
        (tmp_path / (site + "-key")).write_text(token)
        for name, content in store.repos[site, REPO].items():
            path = tmp_path / "remote" / site / REPO / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    return tmp_path


@pytest.fixture(params=["package", "standalone"])
def mirror_cli(offline_sdk, request):
    env = offline_env(offline_sdk)
    env.update(TMP=str(offline_sdk), TEMP=str(offline_sdk), TMPDIR=str(offline_sdk))
    if request.param == "standalone":
        entry = [str(SCRIPT)]
        env["PYTHONPATH"] = str(offline_sdk)
    else:
        entry = ["-c", "from ms_relay.cli import app; app()"]

    def invoke(*args, rc=0):
        proc = subprocess.run(
            [sys.executable, *entry, *args, "--json"],
            cwd=offline_sdk,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert_no_tokens(proc.stderr + proc.stdout)
        assert proc.returncode == rc, (proc.stdout, proc.stderr)
        assert len(proc.stdout.splitlines()) == 1
        result = json.loads(proc.stdout)
        assert result["cmd"] == args[0] and result["ok"] == (rc == 0)
        return result["error"] if rc else result["data"]

    return invoke


def check_mirror_rejections(invoke, both):
    invoke("clean", "--from-receipt", "cn.json", "--site", "cn", rc=2)
    invoke("clean", *both, "--site", "cn", "--endpoint", "cn", rc=2)
    invoke("clean", *both, "--yes", rc=2)
    invoke("clean", *both, "--endpoint", "ai", "--force-no-manifest", "--yes", rc=2)
    invoke("pull", "dest", *both, "--clean", "--yes", rc=2)
    invoke("replicate", *both, "--to", "ai", rc=2)
    invoke("push", "missing", "--resume-from", "both.json", rc=8)


COPY_CN_TO_AI = (
    "replicate",
    "--from-receipt=cn.json",
    "--to=ai",
    "--namespace=bob",
    "--transfer-id=copy",
    "--receipt-out=both.json",
    "--workers=2",
    "--stall-timeout=15",
    "--retries=0",
    "--tmp-dir=tmp",
)


def test_mirror_failover_reaps_spawned_sibling(offline_sdk, mirror_cli):
    mirror_cli(*COPY_CN_TO_AI)
    (offline_sdk / "cancel-pair").touch()
    result = mirror_cli(
        "pull",
        "dest",
        "--from-receipt=both.json",
        "--workers=2",
        "--retries=0",
        "--stall-timeout=60",
    )
    assert (offline_sdk / "peer-started").exists()
    assert result["failover"]["from"] == (offline_sdk / "primary").read_text()
    assert result["failover"]["error"]["class"] == "TRANSIENT"
    assert result["restored"] == 2
    assert (offline_sdk / "dest" / "a").read_bytes() == b"alpha"


def test_mirror_execution_parity(offline_sdk, mirror_cli):
    base = offline_sdk
    source = base / "remote" / "cn" / REPO
    target = base / "remote" / "ai" / "bob/ms-relay-copy"
    original = (base / "cn.json").read_bytes()
    preview = mirror_cli(*COPY_CN_TO_AI, "--dry-run")
    assert preview["dry_run"] and preview["total_parts"] == 2
    assert not target.exists() and not (base / "both.json").exists()
    (base / "replicating").touch()
    receipt = mirror_cli(*COPY_CN_TO_AI)
    (base / "replicating").unlink()
    saved = (base / "both.json").read_text(encoding="utf8")
    assert_no_tokens(saved)
    assert json.loads(saved) == receipt
    assert receipt["schema_version"] == 2
    assert receipt["content_sha256"] == preview["content_sha256"]
    assert receipt["endpoints"]["cn"] == json.loads(original)
    assert (base / "cn.json").read_bytes() == original
    assert receipt["endpoints"]["ai"]["repo_id"] == "bob/ms-relay-copy"
    manifest = json.loads((target / "manifest.json").read_bytes())
    assert manifest["initial_boilerplate"][0]["path"] == "README.md"
    for part in manifest["parts"]:
        path = Path(part["remote_path"])
        assert (base / ("read-" + path.name)).exists()
        assert (target / path).read_bytes() == (source / path).read_bytes()

    both = ["--from-receipt", "both.json", "--retries", "0"]
    check_mirror_rejections(mirror_cli, both)
    assert not (base / "dest").exists()
    status = mirror_cli("status", *both)
    assert not status["all_complete"] and status["any_complete"]
    assert status["sites"]["cn"]["complete"]
    assert not status["sites"]["ai"]["complete"]
    assert status["sites"]["ai"]["unverified_parts"] == [0, 1]
    (base / "list-hashes").touch()
    status = mirror_cli("status", *both)
    (base / "list-hashes").unlink()
    assert status["all_complete"] and status["any_complete"]
    assert set(status["sites"]) == {"cn", "ai"}
    # Fail the first selected site, independent of RTT and scheduling.
    (base / "fail-first").touch()
    result = mirror_cli("pull", "dest", *both)
    switched = result["failover"]
    assert (base / ("failed-" + switched["from"])).exists()
    assert switched["to"] == result["site"] != switched["from"]
    assert switched["error"]["class"] == "TRANSIENT"
    assert result["restored"] == 2
    assert (base / "dest" / "a").read_bytes() == b"alpha"
    assert (base / "dest" / "manifest.json").read_bytes() == b"user payload"

    plan = mirror_cli("clean", *both, "--files-only")
    assert set(plan["sites"]) == {"cn", "ai"}
    assert all((repo / "manifest.json").exists() for repo in (source, target))
    done = mirror_cli("clean", *both, "--files-only", "--site", "all", "--yes")
    assert done["deleted_count"] == 6 and not done["partial_site_cleanup"]
    assert all(not (repo / "manifest.json").exists() for repo in (source, target))
    assert all(not list(repo.rglob("*.part")) for repo in (source, target))
    assert (target / "README.md").read_bytes() == b"target boilerplate"
    assert (base / "remote" / "ai" / REPO / "manifest.json").is_file()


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
