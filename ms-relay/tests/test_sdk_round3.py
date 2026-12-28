"""Offline SDK regressions for listing, download and deletion boundaries."""

import json
from contextlib import closing
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from conftest import CN, FIRST, REPO, TOKEN, TOKEN_AI, failed_data
from modelscope_hub import _download
from modelscope_hub.api import HubApi
from modelscope_hub.errors import (
    APIError,
    AuthenticationError,
    FileIntegrityError,
    FileSizeMismatchError,
    NotExistError,
    PermissionDeniedError,
    RequestTimeoutError,
)

from ms_relay.config import ResolvedSite
from ms_relay.errors import (
    RelayError,
    classify_error,
    integrity_failure,
    is_interrupted,
    repo_missing,
)
from ms_relay.hub import Hub, retry
from ms_relay.manifest import digest


@pytest.fixture
def sdk(monkeypatch):
    # Keep the installed SDK inside the test process, below the HTTP adapter.
    send = Mock()
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(_download, "_file_lock_enabled", lambda: False)
    with monkeypatch.context() as patch:
        patch.setattr("modelscope_hub.api.HubApi", HubApi)
        client = Hub(ResolvedSite("cn", TOKEN, "direct"), 10)
    client.worker = None
    with closing(client):
        yield client, send


def _response(request, body, status=200):
    response = requests.Response()
    response.request = request
    response.url = request.url
    response.status_code = status
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    response._content_consumed = True
    response.headers["Content-Length"] = str(len(response._content))
    return response


@pytest.mark.parametrize(
    "bad",
    [
        {"Success": False, "Code": 503, "Data": None},
        {"Success": False, "Data": []},
        {"Error": "OperationNotAllowed", "Data": []},
        {"ErrorCode": 10020301011, "Data": {"Files": []}},
        {"success": True, "error_code": "QuotaLimitExceed", "data": []},
        {"Success": True, "Error": {"Code": "Unavailable"}, "Data": []},
        {"success": True, "code": "503", "data": {"files": []}},
        {"Success": True, "Code": 200, "Data": None},
        {"Data": {}},
        {"Data": {"Files": None}},
        {"Data": {"Files": {}}},
        {"Data": [None]},
        {"Code": 200},
        b"not-json",
    ],
)
def test_failed_second_page_never_returns_a_partial_listing(sdk, bad):
    client, send = sdk
    pages = []

    def reply(request, **kwargs):
        url = urlsplit(request.url)
        assert url.path == f"/api/v1/datasets/{REPO}/repo/tree"
        params = parse_qs(url.query)
        pages.append(params["PageNumber"][0])
        if pages == ["1"]:
            files = [{"Path": str(i)} for i in range(int(params["PageSize"][0]))]
            return _response(request, {"Success": True, "Code": "200", "Data": files})
        return _response(request, bad)

    send.side_effect = reply
    with pytest.raises(RelayError) as caught:
        client.files(REPO)
    assert caught.value.exit_code == 6
    assert pages == ["1", "2"]


@pytest.mark.parametrize(
    "failure,rc",
    [
        ({"ErrorCode": "OperationNotAllowed"}, 6),
        ({"error_code": "StorageQuotaExceeded"}, 6),
        ({"Error": {"Code": "Unavailable"}}, 6),
        ({"Success": False}, 6),
        ({"Code": 503}, 6),
        ({"Code": "403"}, 3),
    ],
)
def test_nested_listing_failure_cannot_prove_absence(sdk, failure, rc):
    client, send = sdk
    body = {"Success": True, "Code": 200, "Data": {"Files": [], **failure}}
    send.side_effect = lambda request, **kwargs: _response(request, body)
    with pytest.raises(RelayError) as caught:
        client.files(REPO)
    assert caught.value.exit_code == rc
    send.assert_called_once()


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "metadata",
    [
        {"Errors": [{"Code": 403}]},
        {"errors": ["unavailable"]},
        {"TotalCount": 1},
        {"HasMore": True},
    ],
)
def test_empty_listing_rejects_errors_and_incomplete_pagination(sdk, nested, metadata):
    client, send = sdk
    body = {"Code": 200, "Data": {"Files": []}}
    (body["Data"] if nested else body).update(metadata)
    send.side_effect = lambda request, **kw: _response(request, body)
    with pytest.raises(RelayError) as caught:
        client.files(REPO)
    assert caught.value.exit_code == 6
    send.assert_called_once()


@pytest.mark.parametrize(
    "first,last,valid",
    [
        ({"TotalCount": 202}, {}, False),
        ({}, {"total_count": "202"}, False),
        ({}, {"has-more": True}, False),
        ({"TotalCount": 201}, {"TotalCount": 202}, False),
        ({"HasMore": True}, {"TotalCount": 201, "HasMore": False}, True),
    ],
)
def test_short_listing_page_reconciles_all_collected_entries(sdk, first, last, valid):
    client, send = sdk

    def reply(request, **kw):
        page = parse_qs(urlsplit(request.url).query)["PageNumber"][0]
        indices = range(200) if page == "1" else [200]
        data = {"Files": [{"Path": str(i)} for i in indices], "Errors": []}
        data.update(first if page == "1" else last)
        return _response(request, {"Code": 200, "Data": data, "Errors": []})

    send.side_effect = reply
    if valid:
        assert len(client.files(REPO)) == 201
    else:
        with pytest.raises(RelayError) as caught:
            client.files(REPO)
        assert caught.value.exit_code == 6
    assert send.call_count == 2


@pytest.mark.parametrize(
    "status,body,partial",
    [
        (206, {"Data": []}, True),
        (206, {"Data": []}, False),
        (200, {"Data": []}, True),
        (200, b'{"Success":false,"Success":true,"Data":[]}', False),
        (200, {"Success": 1, "success": True, "Data": []}, False),
        (200, b'{"Data":{"Files":[{}],"Files":[]}}', False),
        (200, {"Data": [{"Type": "tree"}]}, False),
        (200, {"Data": [{"Type": "blob", "Name": "manifest.json"}]}, False),
        (200, {"Data": [{"Type": "tree", "Name": "data"}]}, False),
        (200, {"Data": [{"Type": "tree", "Path": 42}]}, False),
        (200, {"Data": [{"Type": "tree", "Path": " "}]}, False),
        (200, {"Data": [{"Type": "blob", "Path": []}]}, False),
    ],
)
def test_incomplete_or_ambiguous_listing_cannot_prove_absence(
    sdk, status, body, partial
):
    client, send = sdk

    def reply(request, **kwargs):
        response = _response(request, body, status)
        if partial:
            response.headers["Content-Range"] = "bytes 0-10/42"
        return response

    send.side_effect = reply
    with pytest.raises(RelayError) as caught:
        client.files(REPO)
    assert caught.value.exit_code == 6
    send.assert_called_once()


@pytest.mark.parametrize("code", [0, "0", "OK"])
def test_recursive_listing_uses_full_path_with_success_fields(sdk, code):
    client, send = sdk
    entry = {"Name": "000000.part", "Path": FIRST, "Size": 5}
    body = {"Error": "", "ErrorCode": code, "Data": {"Files": [entry]}}
    send.side_effect = lambda request, **kwargs: _response(request, body)
    assert list(client.files(REPO)) == [FIRST]


def test_tree_and_file_cannot_claim_the_same_path(sdk):
    client, send = sdk
    entries = [{"Path": FIRST, "Type": kind} for kind in ("tree", "blob")]
    send.side_effect = lambda request, **kw: _response(request, {"Data": entries})
    with pytest.raises(RelayError, match="Ambiguous repository listing"):
        client.files(REPO)


@pytest.mark.parametrize("files_only", [False, True])
def test_sdk_failure_does_not_confirm_deletion_or_touch_peer(
    mirror, dual_store, sdk, capsys, files_only
):
    client, send = sdk
    api = dual_store.api

    def deny_confirmation(**kwargs):
        if files_only:
            api.list_repo_files.side_effect = lambda **kw: client.files(kw["repo_id"])
        else:
            api.get_repo.side_effect = client.api.get_repo

    def reply(request, **kwargs):
        if files_only:
            return _response(request, {"Success": False, "Code": 503, "Data": None})
        return _response(request, {"code": "OperationNotAllowed"}, status=404)

    send.side_effect = reply
    mutation = api.delete_files if files_only else api.delete_repo
    mutation.side_effect = deny_confirmation
    flags = ["--files-only"] if files_only else []
    report = failed_data(
        capsys,
        "clean",
        "--from-receipt",
        mirror,
        "--yes",
        "--site",
        "all",
        "--retries",
        0,
        *flags,
        rc=6 if files_only else 5,
    )
    assert report["deletion_unconfirmed"] and report["skipped_sites"] == ["ai"]
    cn = report["sites"]["cn"]
    assert cn["confirmation_error"] and cn["unconfirmed_paths"]
    assert not cn["repo_deleted"] and not cn["deleted_count"]
    mutation.assert_called_once()
    send.assert_called_once()
    dual_store.apis["ai"].delete_repo.assert_not_called()
    dual_store.apis["ai"].delete_files.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        PermissionDeniedError("denied", status_code=404),
        AuthenticationError("invalid", status_code=404),
        APIError(
            "denied", status_code=404, response_body={"code": "OperationNotAllowed"}
        ),
        NotExistError("denied", status_code=404, response_body={"Code": 10020301011}),
        NotExistError(
            "invalid", status_code=404, response_body={"Code": "InvalidAuthentication"}
        ),
        NotExistError("conflict", status_code=403),
    ],
)
def test_conflicting_structured_errors_are_not_absence(error):
    assert not repo_missing(error)
    gone = NotExistError(
        "gone", status_code=404, response_body={"code": "ResourceNotFound"}
    )
    assert repo_missing(gone)
    gone.__cause__ = error
    assert not repo_missing(gone)


def test_interrupted_lookup_cannot_confirm_a_404():
    gone = NotExistError("gone", status_code=404)
    gone.__context__ = KeyboardInterrupt()
    assert not repo_missing(gone)


@pytest.mark.parametrize("case", ["size", "hash", "parallel", "manifest"])
def test_sdk_mismatch_survives_close_timeout_without_retry_or_failover(
    mirror, dual_store, sdk, monkeypatch, capsys, tmp_path, case
):
    client, send = sdk
    peer = Hub(ResolvedSite("ai", TOKEN_AI, "direct"), 10)
    seen = []

    def candidates(*args):
        return [client, peer], {"sites": {"cn": {}, "ai": {}}}

    def reply(request, **kwargs):
        name = parse_qs(urlsplit(request.url).query)["FilePath"][0]
        seen.append((name, request.headers.get("Range")))
        body = dual_store.repos[CN][name]
        if name == "manifest.json" and case != "manifest":
            return _response(request, body)
        if len(seen) > 2:
            raise requests.Timeout("SDK retried a damaged file")
        if case == "parallel":
            raise ExceptionGroup(
                "range failures",
                [requests.Timeout(), FileSizeMismatchError("sibling range mismatch")],
            )
        bad = body + b"x" if case == "size" else b"x" * len(body)
        response = _response(request, bad)
        response.close = Mock(side_effect=requests.Timeout("closing response"))
        return response

    send.side_effect = reply
    monkeypatch.setattr("ms_relay.mirror.probe_ranked", candidates)
    monkeypatch.setattr(_download, "DOWNLOAD_RETRY_TIMES", 4)
    monkeypatch.setattr(_download, "DOWNLOAD_PARALLELS", 4)
    monkeypatch.setattr(_download, "DOWNLOAD_PARALLEL_THRESHOLD", 1)
    monkeypatch.setattr(_download, "DOWNLOAD_PART_SIZE", 2)
    dest = tmp_path / "out"
    report = failed_data(
        capsys,
        "pull",
        dest,
        "--from-receipt",
        mirror,
        "--workers",
        1,
        "--retries",
        2,
        rc=7,
    )
    assert report["sites"]["cn"]["error"]["class"] == "INTEGRITY"
    assert "failover" not in report and not (dest / "a").exists()
    expected = [("manifest.json", None)]
    if case != "manifest":
        expected.append((FIRST, None))
    assert seen == expected
    dual_store.apis["ai"].download_file.assert_not_called()
    assert _download.DOWNLOAD_RETRY_TIMES == _download.DOWNLOAD_PARALLELS == 4


def test_sdk_timeout_leaves_retries_to_caller(sdk, tmp_path):
    client, send = sdk
    send.side_effect = requests.Timeout("offline")
    with pytest.raises(RequestTimeoutError) as caught:
        client.download(REPO, FIRST, tmp_path)
    assert classify_error(caught.value).exit_code == 6
    send.assert_called_once()


def test_sdk_complete_file_is_published_only_after_close(sdk, tmp_path):
    client, send = sdk
    target = tmp_path / FIRST
    partial = _download._incomplete_path(target)
    body = b"verified content"
    part = {"size_bytes": len(body), "sha256": digest(body)}

    def close():
        assert not target.exists() and partial.read_bytes() == body

    def reply(request, **kwargs):
        assert kwargs["stream"] and "Range" not in request.headers
        response = _response(request, body)
        response.close = close
        return response

    send.side_effect = reply
    assert client.download(REPO, FIRST, tmp_path, part) == target
    assert target.read_bytes() == body and not partial.exists()
    send.assert_called_once()


@pytest.mark.parametrize(
    "failure",
    [FileIntegrityError("hash"), FileSizeMismatchError("size"), RelayError(7, "bad")],
)
def test_integrity_in_a_cyclic_exception_graph_wins_before_retry(failure):
    outer = RelayError(6, "timeout", data={"site": "cn"})
    inner = TimeoutError()
    outer.__cause__ = inner
    inner.__context__ = outer
    inner.__cause__ = ExceptionGroup("workers", [TimeoutError(), failure])
    operation = Mock(side_effect=outer)
    with pytest.raises(RelayError) as caught:
        retry(operation, count=2)
    error = classify_error(caught.value)
    assert integrity_failure(outer) and not is_interrupted(outer)
    assert error.exit_code == 7 and error.data == {"site": "cn"}
    operation.assert_called_once()


@pytest.mark.parametrize("chain", ["__context__", "__cause__"])
def test_wrapped_interrupt_prevents_even_the_first_retry(
    mirror, dual_store, capsys, tmp_path, chain
):
    outer = RelayError(6, "transient")
    inner = TimeoutError()
    setattr(outer, chain, inner)
    inner.__context__ = outer
    inner.__cause__ = KeyboardInterrupt()
    assert is_interrupted(outer)
    dual_store.api.download_file.side_effect = outer
    report = failed_data(
        capsys,
        "pull",
        tmp_path / "out",
        "--from-receipt",
        mirror,
        "--endpoint",
        "cn",
        "--retries",
        2,
        rc=1,
    )
    assert report["sites"]["cn"]["error"]["class"] == "UNKNOWN"
    dual_store.api.download_file.assert_called_once()
    dual_store.apis["ai"].download_file.assert_not_called()
