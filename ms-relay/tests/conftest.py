"""Strict in-memory dataset service. No network or host credentials in tests."""

import json
import socket
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from modelscope_hub.api import HubApi

from ms_relay.config import SITES
from ms_relay.manifest import digest
from ms_relay.standalone_entry import main

TOKEN = "ms_TEST-secret+abc/123"
REPO = "alice/ms-relay-demo"


class HTTP(Exception):
    def __init__(self, status, msg=""):
        self.status_code = status
        super().__init__(msg)


class Store:
    def __init__(self):
        self.data = {}
        self.events = []
        self.dirs = []
        self.fail = None
        self.lock = threading.Lock()
        self.api = create_autospec(HubApi, instance=True, spec_set=True)
        self.api.whoami.return_value = SimpleNamespace(username="alice")
        self.api.get_repo.side_effect = lambda repo_id, repo_type: SimpleNamespace(
            repo_id=repo_id, visibility="private"
        )
        self.api.uploader._create_repo_fn = object()
        self.api.upload_file.side_effect = self.upload
        self.api.download_file.side_effect = self.download
        self.api.list_repo_files.side_effect = self.files
        self.api.delete_files.side_effect = self.delete
        self.api.delete_repo.side_effect = self.drop

    def upload(
        self, *, repo_id, repo_type, path_or_fileobj, path_in_repo, disable_tqdm
    ):
        assert repo_type == "dataset" and self.api.uploader._create_repo_fn is None
        if self.fail == path_in_repo:
            raise HTTP(403)
        raw = (
            path_or_fileobj
            if isinstance(path_or_fileobj, bytes)
            else path_or_fileobj.read_bytes()
        )
        self.events.append(("upload", path_in_repo))
        self.data[path_in_repo] = raw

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
    ):
        assert repo_type == "dataset" and force
        assert Path(cache_dir).parent == Path(local_dir)
        if file_path not in self.data:
            raise HTTP(404)
        with self.lock:
            self.dirs.append(str(local_dir))
            self.events.append(("download", file_path))
        path = Path(local_dir) / "payload"
        path.write_bytes(self.data[file_path])
        return path

    def files(self, *, repo_id, repo_type, recursive):
        assert repo_type == "dataset" and recursive
        return [
            SimpleNamespace(path=n, size=len(v), sha256=digest(v), type="blob")
            for n, v in self.data.items()
        ]

    def drop(self, *, repo_id, repo_type):
        assert repo_type == "dataset" and repo_id == REPO
        self.data.clear()

    def delete(self, *, repo_id, repo_type, file_paths):
        assert repo_type == "dataset" and 0 < len(file_paths) <= 100
        for name in file_paths:
            del self.data[name]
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
    # Concurrent interpreter runs reuse demo IDs but have independent mock hubs.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("MODELSCOPE_API_TOKEN", TOKEN)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in (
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

    def factory(*, token, endpoint):
        assert token == TOKEN and endpoint in SITES.values()
        return s.api

    monkeypatch.setattr("modelscope_hub.api.HubApi", factory)
    return s


@pytest.fixture
def cli(store, capsys):
    def invoke(*args, rc=0):
        code = main([str(v) for v in args] + ["--json"])
        out, err = capsys.readouterr()
        assert TOKEN not in out + err
        assert len(out.splitlines()) == 1, (out, err)
        payload = json.loads(out)
        assert code == rc, (code, payload, err)
        assert payload["ok"] == (rc == 0)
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
