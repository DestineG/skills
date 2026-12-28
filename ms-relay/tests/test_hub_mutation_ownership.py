"""Exercise SDK 0.7.3 mutations below the HTTP adapter with in-memory responses."""

import json
from base64 import b64decode
from contextlib import closing, contextmanager
from io import BytesIO

import pytest
from conftest import AI, FIRST, HTTP, SECOND, TOKEN_AI, failed_data
from modelscope_hub.api import HubApi
from modelscope_hub.errors import ServerError
from urllib3 import HTTPResponse, Retry
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ProtocolError

from ms_relay.config import SITES, ResolvedSite
from ms_relay.hub import Hub


@contextmanager
def _destination(monkeypatch, api):
    with monkeypatch.context() as patch:
        patch.setattr("modelscope_hub.api.HubApi", HubApi)
        hub = Hub(ResolvedSite("ai", TOKEN_AI, "direct"), 10)
    with closing(hub):
        monkeypatch.setattr(hub.api, "get_repo", api.get_repo)
        yield hub


def _response(status, body):
    return HTTPResponse(
        status=status, body=BytesIO(json.dumps(body).encode()), preload_content=False
    )


@pytest.mark.parametrize(
    "body,created",
    [
        ({"Success": True, "Code": 200, "Data": {}}, True),
        (
            {
                "Success": True,
                "Code": 200,
                "Data": {"Id": 42, "Owner": "bob", "Name": "ms-relay-demo"},
            },
            True,
        ),
        ({"success": True, "code": "200", "data": {}}, True),
        ({"Success": False, "Code": 10020101001, "Data": None}, False),
        ({"success": False, "code": "DuplicateEntity", "data": None}, False),
        ({"Success": True, "Code": 10010202004, "Data": {}}, False),
        ({"Success": True, "Data": {"Success": False}}, False),
        ({"Code": 200, "Data": {}}, False),
        ({}, False),
    ],
)
def test_native_creation_requires_positive_ack(dual_store, monkeypatch, body, created):
    def send(pool, connection, method, url, **kwargs):
        assert method == "POST" and url == "/api/v1/datasets"
        return _response(200, body)

    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", send)
    with _destination(monkeypatch, dual_store.apis["ai"]) as dst:
        assert dst.prepare(AI[1], "private") is created
        assert "_request" not in vars(dst.api.legacy)


def test_native_duplicate_dataset_preserves_existing_readme(
    dual_store, original, capsys, monkeypatch
):
    api = dual_store.apis["ai"]
    remote = dual_store.repos[AI] = {"README.md": b"pre-existing"}
    upload = api.upload_file.side_effect
    requests = []

    def duplicate(pool, connection, method, url, **kwargs):
        requests.append((method, url))
        return _response(200, {"Success": False, "Code": 10020101001, "Data": None})

    def fail_second(**kwargs):
        if kwargs["path_in_repo"] == SECOND:
            raise TimeoutError()
        upload(**kwargs)

    api.upload_file.side_effect = fail_second
    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", duplicate)
    with _destination(monkeypatch, api) as dst:
        monkeypatch.setattr(Hub, "prepare", dst.prepare)
        data = failed_data(
            capsys,
            "replicate",
            "--from-receipt",
            original,
            "--to",
            "ai",
            "--retries",
            0,
            rc=6,
        )
    assert requests == [("POST", "/api/v1/datasets")]
    api.delete_repo.assert_not_called()
    assert data["rollback"]["deleted_paths"] == [FIRST, "manifest.json"]
    assert dual_store.repos[AI] == remote == {"README.md": b"pre-existing"}


@pytest.mark.parametrize("status", [200, 409, 412, 413])
@pytest.mark.parametrize("lost_ack", [False, True])
@pytest.mark.parametrize("target", ["manifest.json", FIRST])
def test_tracked_post_rejection_only_withdraws_first_attempt(
    dual_store, original, capsys, monkeypatch, status, lost_ack, target
):
    api = dual_store.apis["ai"]
    api.create_repo.side_effect = HTTP(409)
    remote = dual_store.repos[AI] = {}
    attempts = []
    policies = []

    def send(pool, connection, method, url, **kwargs):
        assert (
            method == "POST" and url == f"/api/v1/repos/datasets/{AI[1]}/commit/master"
        )
        (action,) = json.loads(kwargs["body"])["actions"]
        if action["path"] != target:
            assert action["path"] == "manifest.json"
            remote[action["path"]] = b64decode(action["content"])
            return _response(200, {"Success": True, "Data": {}})
        attempts.append(b64decode(action["content"]))
        # A concurrent writer can publish identical bytes before the rejection.
        remote.setdefault(action["path"], attempts[-1])
        policy = kwargs["retries"]
        policies.append((policy.total, policy.read, session.max_redirects))
        if lost_ack and len(attempts) == 1:
            raise ProtocolError("commit applied but acknowledgement lost")
        return _response(status, {"Success": False})

    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", send)
    with _destination(monkeypatch, api) as dst:
        monkeypatch.setattr(Hub, "upload", dst.upload)
        session = dst.api.legacy._session
        adapter = session.get_adapter(SITES["ai"])
        policy = adapter.max_retries = Retry(total=2, allowed_methods={"POST"})
        redirects = session.max_redirects
        data = failed_data(
            capsys,
            "replicate",
            "--from-receipt",
            original,
            "--to",
            "ai",
            "--retries",
            1,
            rc=1 if status == 200 else 4,
        )
        assert adapter.max_retries is policy and session.max_redirects == redirects
    api.delete_repo.assert_not_called()
    assert policies == [(0, False, 0)] * (2 if lost_ack else 1)
    deleted = data["rollback"].get("deleted_paths", [])
    if lost_ack:
        assert attempts[0] == attempts[1]
        assert target in deleted
        assert not remote
    else:
        assert deleted == (["manifest.json"] if target == FIRST else [])
        if target == "manifest.json":
            api.delete_files.assert_not_called()
        assert remote == {target: attempts[0]}


def test_retryable_commit_conflict_is_not_definitive():
    assert not Hub._definitive_rejection(ServerError("branch race", status_code=409))


@pytest.mark.parametrize("status", [409, 412, 413])
def test_injected_upload_rejection_does_not_own_foreign_shard(
    dual_store, original, capsys, status
):
    api = dual_store.apis["ai"]
    api.create_repo.side_effect = HTTP(409)
    remote = dual_store.repos[AI] = {}
    upload = api.upload_file.side_effect

    def reject(**kwargs):
        if kwargs["path_in_repo"] == FIRST:
            remote[FIRST] = kwargs["path_or_fileobj"].read_bytes()
            raise HTTP(status)
        upload(**kwargs)

    api.upload_file.side_effect = reject
    result = failed_data(
        capsys, "replicate", "--from-receipt", original, "--to", "ai", rc=4
    )
    assert result["rollback"]["deleted_paths"] == ["manifest.json"]
    assert remote == {FIRST: b"alpha"}
    api.delete_repo.assert_not_called()
