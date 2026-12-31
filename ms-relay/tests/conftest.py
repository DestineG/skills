"""Strict in-memory dataset service. No network or host credentials in tests."""

import json
import socket
import sys
import tempfile
import threading
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec
from urllib.parse import quote

import pytest
from modelscope_hub.api import HubApi

from ms_relay.config import SITES, Config, SiteProfile
from ms_relay.manifest import digest
from ms_relay.standalone_entry import main

_TOKEN_CN_PARTS = ("ms_TEST-", "secret+abc/123")
TOKEN = "".join(_TOKEN_CN_PARTS)
TOKEN_AI = "ms_OTHER-secret+xyz/456"
TOKENS = {"cn": TOKEN, "ai": TOKEN_AI}
REPO = "alice/ms-relay-demo"
CN = ("cn", REPO)
AI = ("ai", "bob/ms-relay-demo")
FIRST = "data/parts/000000.part"
SECOND = "data/parts/000001.part"


class HTTP(Exception):
    def __init__(self, status, msg=""):
        self.status_code = status
        super().__init__(msg)


class Store:
    def __init__(self):
        self.repos = {}
        self.dropped = set()
        self.calls = []
        self.site_events = {site: [] for site in SITES}
        self.dirs = []
        self.fail = None
        self.lock = threading.Lock()
        self.apis = {
            "cn": self._api("cn", "alice"),
            "ai": self._api("ai", "bob"),
        }
        self.api = self.apis["cn"]
        self.events = self.site_events["cn"]

    def _api(self, site, username):
        api = create_autospec(HubApi, instance=True, spec_set=True)
        api.whoami.return_value = SimpleNamespace(username=username)

        def lookup(repo_id, repo_type):
            if (site, repo_id) in self.dropped:
                raise HTTP(404)
            return SimpleNamespace(repo_id=repo_id, visibility="private")

        api.get_repo.side_effect = lookup
        api.create_repo.side_effect = lambda repo_id, **kw: self.dropped.discard(
            (site, repo_id)
        )
        api.uploader._create_repo_fn = object()
        api.upload_file.side_effect = partial(self.upload, site=site)
        api.download_file.side_effect = partial(self.download, site=site)
        api.list_repo_files.side_effect = partial(self.files, site=site)
        api.delete_files.side_effect = partial(self.delete, site=site)
        api.delete_repo.side_effect = partial(self.drop, site=site)
        return api

    def factory(self, *, token, endpoint):
        site = {url: name for name, url in SITES.items()}[endpoint]
        self.calls.append((site, token))
        assert token == TOKENS[site]
        return self.apis[site]

    @property
    def data(self):
        """Convenience view for tests using a single CN repository."""
        cn = [key for key in self.repos if key[0] == "cn"]
        assert len(cn) <= 1, "Use store.repos[site, repo_id] for multi-repo tests"
        return self.repos.setdefault(cn[0] if cn else ("cn", REPO), {})

    @data.setter
    def data(self, value):
        self.repos["cn", REPO] = value

    def upload(
        self,
        *,
        repo_id,
        repo_type,
        path_or_fileobj,
        path_in_repo,
        disable_tqdm,
        site="cn",
    ):
        assert (
            repo_type == "dataset" and self.apis[site].uploader._create_repo_fn is None
        )
        if site == "cn" and self.fail == path_in_repo:
            raise HTTP(403)
        raw = (
            path_or_fileobj
            if isinstance(path_or_fileobj, bytes)
            else path_or_fileobj.read_bytes()
        )
        self.site_events[site].append(("upload", path_in_repo))
        self.repos.setdefault((site, repo_id), {})[path_in_repo] = raw

    def download(
        self,
        *,
        repo_id,
        repo_type,
        file_path,
        local_dir,
        cache_dir,
        force,
        expected_sha256=None,
        file_size=None,
        site="cn",
    ):
        assert repo_type == "dataset" and force
        assert Path(cache_dir).parent == Path(local_dir)
        data = self.repos.get((site, repo_id), {})
        if file_path not in data:
            raise HTTP(404)
        with self.lock:
            self.dirs.append(str(local_dir))
            self.site_events[site].append(("download", file_path))
        path = Path(local_dir) / "payload"
        path.write_bytes(data[file_path])
        return path

    def files(self, *, repo_id, repo_type, recursive, site="cn"):
        assert repo_type == "dataset" and recursive
        return [
            SimpleNamespace(path=n, size=len(v), sha256=digest(v), type="blob")
            for n, v in self.repos.get((site, repo_id), {}).items()
        ]

    def drop(self, *, repo_id, repo_type, site="cn"):
        assert repo_type == "dataset" and (site, repo_id) in self.repos
        del self.repos[site, repo_id]
        self.dropped.add((site, repo_id))

    def delete(self, *, repo_id, repo_type, file_paths, site="cn"):
        assert repo_type == "dataset" and 0 < len(file_paths) <= 100
        for name in file_paths:
            del self.repos[site, repo_id][name]
        return {"failed_files": []}

    @property
    def manifest(self):
        return json.loads(self.data["manifest.json"])

    def alter(self, m):
        self.data["manifest.json"] = json.dumps(m).encode()


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    def offline(*a, **kw):
        raise AssertionError("Network forbidden")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    # Concurrent interpreter runs reuse demo IDs but have independent mock hubs.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("MODELSCOPE_API_TOKEN_CN", TOKEN)
    monkeypatch.setenv("MODELSCOPE_HOME", str(tmp_path / "modelscope"))
    monkeypatch.setenv("MODELSCOPE_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr("modelscope_hub.config._default_config", None)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in (
        "MODELSCOPE_API_TOKEN",
        "MODELSCOPE_API_TOKEN_AI",
        "MODELSCOPE_ENDPOINT",
        "MODELSCOPE_DOMAIN",
        "MODELSCOPE_PREFER_AI_SITE",
        "MS_RELAY_ENDPOINT",
        "MS_RELAY_NETWORK",
        "ML_INPUT_DIR",
        "ML_RESUME_DIR",
        "ML_CODE_DIR",
        "ML_CKPT_DIR",
        "ML_STOP_FILE",
        "ML_WORK_DIR",
        "ML_OUTPUT_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("time.sleep", lambda seconds: None)


@pytest.fixture
def store(monkeypatch):
    s = Store()
    monkeypatch.setattr("modelscope_hub.api.HubApi", s.factory)
    return s


@pytest.fixture
def dual_store(store, monkeypatch):
    monkeypatch.setenv("MODELSCOPE_API_TOKEN_AI", TOKEN_AI)
    return store


def assert_no_tokens(text):
    for token in TOKENS.values():
        assert (
            token not in text
            and quote(token) not in text
            and quote(token, safe="") not in text
        )


def _cli_report(capsys, args, rc):
    code = main([*map(str, args), "--json"])
    out, err = capsys.readouterr()
    assert_no_tokens(out + err)
    assert len(out.splitlines()) == 1, (out, err)
    payload = json.loads(out)
    assert code == rc, (code, payload, err)
    assert payload["ok"] == (rc == 0)
    return payload


@pytest.fixture
def cli(store, capsys):
    def invoke(*args, rc=0):
        payload = _cli_report(capsys, args, rc)
        return payload["error"] if rc else payload["data"]

    return invoke


@pytest.fixture
def src(tmp_path):
    p = tmp_path / "source"
    p.mkdir()
    (p / "a").write_bytes(b"alpha")
    (p / "manifest.json").write_bytes(b"user payload")
    return p


@pytest.fixture
def pushed(cli, src):
    return cli("push", src, "--transfer-id", "demo")


def reset_history(store):
    store.calls.clear()
    for site, api in store.apis.items():
        api.reset_mock()
        store.site_events[site].clear()


def failure(capsys, *args, rc):
    assert rc
    return _cli_report(capsys, args, rc)


def failed_data(capsys, *args, rc):
    return failure(capsys, *args, rc=rc)["data"]


def assert_no_deletion(store):
    for api in store.apis.values():
        api.delete_repo.assert_not_called()
        api.delete_files.assert_not_called()


def push_receipt(cli, store, src, tmp_path, site, *extra):
    path = tmp_path / "original.json"
    cli(
        "push",
        src,
        "--endpoint",
        site,
        "--transfer-id",
        "demo",
        "--receipt-out",
        path,
        *extra,
    )
    reset_history(store)
    return path


@pytest.fixture
def original(cli, dual_store, src, tmp_path):
    return push_receipt(cli, dual_store, src, tmp_path, "cn")


def make_mirror(cli, dual_store, original, tmp_path, *extra):
    path = tmp_path / "mirror.json"
    cli(
        "replicate",
        "--from-receipt",
        original,
        "--to",
        "ai",
        "--receipt-out",
        path,
        *extra,
    )
    reset_history(dual_store)
    return path


@pytest.fixture
def mirror(cli, dual_store, original, tmp_path):
    return make_mirror(cli, dual_store, original, tmp_path)


@pytest.fixture
def different_ids(cli, dual_store, original, tmp_path):
    return make_mirror(cli, dual_store, original, tmp_path, "--transfer-id=copy")


def assert_sessions_closed(api, count=1):
    for client in (api.openapi, api.legacy):
        assert client._session.close.call_count == count
        assert client._read_session.close.call_count == count


@pytest.fixture
def automatic_config():
    profiles = {site: SiteProfile(token, "test") for site, token in TOKENS.items()}
    return Config("auto", "direct", profiles)


OFFLINE_GUARD = """
import socket

def offline(*args, **kwargs):
    raise AssertionError("Network forbidden")
socket.socket.connect = socket.getaddrinfo = offline
"""


def install_probe_sdk(tmp_path, monkeypatch, source):
    sdk = tmp_path / "modelscope_hub"
    sdk.mkdir()
    (sdk / "__init__.py").touch()
    (sdk / "api.py").write_text(source)
    (tmp_path / "sitecustomize.py").write_text(OFFLINE_GUARD)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "modelscope_hub.api")
    monkeypatch.delitem(sys.modules, "modelscope_hub")
    return sdk
