"""Exercise rollback through the installed SDK, without a live repository."""

from base64 import b64decode
from contextlib import closing
from types import SimpleNamespace

import pytest
from conftest import CN, FIRST, HTTP, TOKEN_AI, failed_data
from modelscope_hub.api import HubApi

from ms_relay.config import ResolvedSite
from ms_relay.hub import Hub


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

    # Use the native uploader for destination writes, keeping reads and deletes
    # on the same in-memory store as the rest of the replication tests.
    with monkeypatch.context() as patch:
        patch.setattr("modelscope_hub.api.HubApi", HubApi)
        dst = Hub(ResolvedSite("ai", TOKEN_AI, "direct"), 10)
    with closing(dst):
        monkeypatch.setattr(dst.api, "get_repo", api.get_repo)
        monkeypatch.setattr(dst.api.legacy, "_request", commit)
        monkeypatch.setattr(Hub, "upload", dst.upload)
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
