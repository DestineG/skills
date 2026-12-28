"""Exercise rollback through the installed SDK, without a live repository."""

from base64 import b64decode
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest
from conftest import CN, FIRST, HTTP, TOKEN_AI, failed_data
from modelscope_hub.api import HubApi
from modelscope_hub.errors import APIError

from ms_relay.config import ResolvedSite
from ms_relay.hub import Hub


@contextmanager
def _native_upload(monkeypatch, api, commit):
    # Destination writes go through the SDK. Reads and deletes use the store.
    with monkeypatch.context() as patch:
        patch.setattr("modelscope_hub.api.HubApi", HubApi)
        dst = Hub(ResolvedSite("ai", TOKEN_AI, "direct"), 10)
    with closing(dst):
        monkeypatch.setattr(dst.api, "get_repo", api.get_repo)
        monkeypatch.setattr(dst.api.legacy, "_request", commit)
        monkeypatch.setattr(Hub, "upload", dst.upload)
        yield


@pytest.mark.parametrize("failure", ["hash_denied", "lost_ack"])
def test_sdk_shard_rollback_starts_at_commit(
    dual_store, original, capsys, monkeypatch, failure
):
    repo = "bob/shared"
    shard, control = "relays/demo/" + FIRST, "relays/demo/manifest.json"
    remote = dual_store.repos["ai", repo] = {}
    api = dual_store.apis["ai"]
    api.create_repo.side_effect = HTTP(409)
    commits = []

    def deny_hash(path, algorithm):
        # An independent writer puts identical bytes at the target before our
        # local read fails. No operation for the shard has reached the service.
        remote[shard] = path.read_bytes()
        raise PermissionError("local hash read")

    def commit(method, path, *, json_body):
        assert method == "POST" and path == f"repos/datasets/{repo}/commit/master"
        (action,) = json_body["actions"]
        name = action["path"]
        commits.append(name)
        remote[name] = b64decode(action["content"])
        if name == shard:
            raise TimeoutError("commit acknowledgement lost")
        return SimpleNamespace(json=dict)

    with _native_upload(monkeypatch, api, commit):
        if failure == "hash_denied":
            monkeypatch.setattr("modelscope_hub._upload.compute_hash", deny_hash)
        args = ["replicate", "--from-receipt", original, "--to", "ai", "--repo", repo]
        data = failed_data(
            capsys, *args, "--retries", 0, rc=8 if failure == "hash_denied" else 6
        )
    deleted = data["rollback"]["deleted_paths"]
    api.delete_repo.assert_not_called()
    if failure == "hash_denied":
        assert commits == [control]
        assert remote == {shard: dual_store.repos[CN][FIRST]}
        assert deleted == [control]
        api.delete_files.assert_called_once_with(
            repo_id=repo, repo_type="dataset", file_paths=[control]
        )
    else:
        assert shard in commits
        assert deleted == [shard, control]
        assert not remote


@pytest.mark.parametrize("flag, rc", [(None, 3), ("Success", 1), ("success", 1)])
@pytest.mark.parametrize("target", [FIRST, "manifest.json"])
@pytest.mark.parametrize("prior_attempt", [None, "sdk", "relay"])
def test_sdk_rejection_preserves_only_prior_rollback_ownership(
    dual_store, original, capsys, monkeypatch, target, prior_attempt, flag, rc
):
    repo = "bob/shared"
    rejected = "relays/demo/" + target
    control = "relays/demo/manifest.json"
    remote = dual_store.repos["ai", repo] = {}
    api = dual_store.apis["ai"]
    api.create_repo.side_effect = HTTP(409)
    attempts = []

    def commit(method, path, *, json_body):
        (action,) = json_body["actions"]
        name = action["path"]
        raw = b64decode(action["content"])
        if name != rejected:
            remote[name] = raw
            return SimpleNamespace(json=dict)
        attempts.append(raw)
        # Identical bytes can be a concurrent writer's or our own lost ACK.
        remote.setdefault(name, raw)
        body = {flag: False} if flag else None
        if len(attempts) == 1 and prior_attempt:
            if prior_attempt == "sdk":
                raise TimeoutError("commit acknowledgement lost")
            raise APIError("server error", status_code=503, response_body=body)
        if body is not None:
            # Let the SDK parse the rejection and raise its own APIError.
            return SimpleNamespace(status_code=200, url=path, json=lambda: body)
        raise APIError("commit denied", status_code=403)

    args = ["replicate", "--from-receipt", original, "--to", "ai", "--repo", repo]
    with _native_upload(monkeypatch, api, commit):
        data = failed_data(capsys, *args, "--retries", 1, rc=rc)
    deleted = data["rollback"].get("deleted_paths", [])
    api.delete_repo.assert_not_called()
    if prior_attempt:
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        assert rejected in deleted and not remote
    else:
        assert len(attempts) == 1 and remote == {rejected: attempts[0]}
        assert deleted == ([control] if target == FIRST else [])
        if target == "manifest.json":
            api.delete_files.assert_not_called()


@pytest.mark.parametrize(
    "body,cause",
    [
        (None, None),
        ({}, None),
        ({"Success": 0}, None),
        ({"Success": "false"}, None),
        ({"Success": False}, TimeoutError()),
    ],
)
def test_http_200_requires_explicit_rejection_without_transport_failure(body, cause):
    error = APIError("commit failed", status_code=200, response_body=body)
    error.__cause__ = cause
    assert not Hub._definitive_rejection(error)


def test_sdk_lfs_dispatch_once_after_blob_staging_and_governor(monkeypatch):
    repo = "bob/shared"
    events = []

    def validate_blobs(**kwargs):
        events.append("blob")
        return {}  # The service already has the LFS blob.

    def commit(**kwargs):
        assert kwargs["operations"][0]["type"] == "lfs"
        events.append("commit")
        if events.count("commit") == 1:
            raise TimeoutError("try again")
        return {}

    with closing(Hub(ResolvedSite("ai", TOKEN_AI, "direct"), 10)) as dst:
        info = SimpleNamespace(repo_id=repo, visibility="private")
        monkeypatch.setattr(dst.api, "get_repo", lambda **kw: info)
        client = dst.api.legacy
        governor = dst.api.uploader._commit_governor
        monkeypatch.setattr(client, "validate_blobs", validate_blobs)
        monkeypatch.setattr(client, "create_commit", commit)
        monkeypatch.setattr(governor, "acquire", lambda: events.append("acquire"))
        dst.upload(
            repo,
            "shard.bin",
            b"payload",
            "private",
            on_dispatch=lambda: events.append("dispatch"),
        )
        assert client.create_commit is commit
        assert dst.api.uploader._client is client
    assert events == ["blob", "acquire", "dispatch", "commit", "acquire", "commit"]
