"""Run the installed SDK and its retry machinery without opening a socket."""

import json
from contextlib import closing
from io import BytesIO

import pytest
import requests
from conftest import REPO, TOKEN
from modelscope_hub.errors import NetworkError, ServerError
from urllib3 import HTTPResponse, Retry
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ProtocolError

from ms_relay.config import SITES, ResolvedSite
from ms_relay.errors import RelayError
from ms_relay.hub import Hub
from ms_relay.transfer import tree_snapshot

PART = "data/parts/000000.part"


@pytest.fixture
def hub():
    with closing(Hub(ResolvedSite("cn", TOKEN, "direct"), 10)) as client:
        yield client


def _response(status=200, **headers):
    return HTTPResponse(
        status=status,
        headers=headers,
        body=BytesIO(b'{"Success":true,"Data":{}}'),
        preload_content=False,
    )


@pytest.mark.parametrize("method", ["POST", "DELETE"])
@pytest.mark.parametrize(
    "failure,expected",
    [
        ("lost_ack", NetworkError),
        ("unavailable", ServerError),
        ("redirect", requests.TooManyRedirects),
    ],
)
def test_no_replay_after_replacement(hub, monkeypatch, method, failure, expected):
    session = hub.api.legacy._session
    adapter = session.get_adapter(SITES["cn"])
    # The SDK allows POST to be opted into transport retries via the environment.
    if failure == "unavailable":
        adapter.max_retries = Retry(
            total=2, allowed_methods={"POST", "DELETE"}, status_forcelist=[503]
        )
    policy, redirects = adapter.max_retries, session.max_redirects
    target = PART if method == "POST" else REPO
    remote = {target: "original"}
    removed = []

    def send(pool, connection, verb, url, **kwargs):
        assert verb == method
        if method == "POST":
            assert url == f"/api/v1/repos/datasets/{REPO}/commit/master"
            actions = json.loads(kwargs["body"])["actions"]
            assert [(a["action"], a["path"]) for a in actions] == [("delete", PART)]
        else:
            assert url == f"/api/v1/datasets/{REPO}"
        removed.append(remote.pop(target))
        if len(removed) > 1:
            return _response()
        remote[target] = "replacement"
        if failure == "lost_ack":
            raise ProtocolError("response lost after deletion")
        if failure == "unavailable":
            return _response(503)
        return _response(307, Location=url)

    # Intercept below urllib3's retry loop, including the real requests adapter.
    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", send)
    with pytest.raises(expected):
        if method == "POST":
            hub.delete_files(REPO, [PART])
        else:
            hub.delete_repo(REPO)
    assert removed == ["original"]
    assert remote == {target: "replacement"}
    assert adapter.max_retries is policy and session.max_redirects == redirects


def test_successful_delete_is_a_single_commit(hub, monkeypatch):
    paths = [f"data/parts/{index:06d}.part" for index in range(100)]
    batches = []

    def send(pool, connection, method, url, **kwargs):
        assert method == "POST"
        assert kwargs["retries"].total == 0
        batches.append([a["path"] for a in json.loads(kwargs["body"])["actions"]])
        return _response()

    monkeypatch.setattr(HTTPSConnectionPool, "_make_request", send)
    monkeypatch.setattr("modelscope_hub._upload.COMMIT_MAX_ACTIONS_PER_REQUEST", 5)
    with pytest.raises(RelayError, match="Invalid deletion batch"):
        hub.delete_files(REPO, paths + ["one-too-many"])
    result = hub.delete_files(REPO, paths)
    assert result["deleted_files"] == paths and not result["failed_files"]
    assert batches == [paths]


def _raw_listing(hub, monkeypatch, entries):
    def page(url, params, **kwargs):
        assert url == f"datasets/{REPO}/repo/tree"
        assert params["Recursive"] == "True" and params["Revision"] == "master"
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"Data": {"Files": entries}}).encode()
        return response

    monkeypatch.setattr(hub.api.legacy, "_request_repo_tree", page)


@pytest.mark.parametrize("field", ["ETag", "Oid", "Revision", "CommitId", "VersionId"])
def test_preserve_raw_identity_before_sdk_normalization(hub, monkeypatch, field):
    raw = {
        "Path": PART,
        "Type": "blob",
        "Size": "5",
        "BlobId": "blob",
        "Sha256": "a" * 64,
        "Lfs": {"Oid": "large", "Size": 5},
        field: "original",
    }
    _raw_listing(hub, monkeypatch, [{"Path": "data", "Type": "tree"}, raw])
    normalized = hub.api.list_repo_files(REPO, "dataset")[-1]
    assert normalized.path == PART and not hasattr(normalized, "etag")
    tree = hub.files(REPO)
    assert list(tree) == [PART]
    item = tree[PART]
    assert item.size == 5 and item.blob_id == "blob" and item.sha256 == "a" * 64
    assert item.lfs["oid"] == "large"
    raw[field] = "replacement"
    assert tree_snapshot(tree, "") != tree_snapshot(hub.files(REPO), "")


def test_lowercase_listing_keeps_independent_identities(hub, monkeypatch):
    raw = {
        "path": PART,
        "size": 5,
        "blob_id": "one",
        "etag": "two",
        "oid": "three",
        "lfs": {"oid": "four"},
        "revision": "five",
    }
    _raw_listing(hub, monkeypatch, [raw])
    item = hub.files(REPO)[PART]
    assert (item.blob_id, item.etag, item.oid) == ("one", "two", "three")
    assert item.lfs["oid"] == "four" and item.revision == "five"
    assert item.sha256 is None
    raw["ETag"] = "contradictory"
    with pytest.raises(RelayError, match="Ambiguous"):
        hub.files(REPO)
