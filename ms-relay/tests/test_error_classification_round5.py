"""Offline regression checks for repository absence and cleanup diagnostics."""

import pytest
from conftest import REPO
from modelscope_hub.errors import APIError, NotExistError, PermissionDeniedError

from ms_relay.errors import (
    RelayError,
    classify_error,
    error_details,
    forbidden,
    repo_missing,
)


@pytest.mark.parametrize(
    "body",
    [
        "OperationNotAllowed",
        {"Message": "User not logged in."},
        {"Error": {"Message": "用户未登录"}},
        {"Error": {"Code": "QuotaLimitExceed"}},
        {"errors": [{"detail": {"errorCode": "InvalidAuthentication"}}]},
    ],
)
def test_response_body_vetoes_absence_across_lookups(body):
    ambiguous = NotExistError("missing", status_code=404, response_body=body)
    assert not repo_missing(ambiguous)
    fallback = NotExistError("missing", status_code=404)
    fallback.__cause__ = ambiguous
    ambiguous.__context__ = fallback
    assert not repo_missing(fallback)


def test_request_urls_are_not_denials_or_business_codes():
    url = "https://example.test/OperationNotAllowed/StorageQuotaExceeded?status=403"
    body = {
        "Error": {"Code": "ResourceNotFound", "URL": url},
        "Message": f"Resource not found at {url}",
    }
    assert repo_missing(
        NotExistError("missing", status_code=404, response_body=body, url=url)
    )
    assert not forbidden(APIError("request failed", url=url))
    assert forbidden(PermissionDeniedError("denied", status_code=403, url=url))


@pytest.mark.parametrize("wrapped", [False, True])
def test_nested_quota_blocks_file_deletion(cli, store, pushed, wrapped):
    error = PermissionDeniedError(
        "denied",
        status_code=403,
        response_body={"Error": {"Code": "StorageQuotaExceeded"}},
    )
    if wrapped:
        wrapper = PermissionDeniedError("denied", status_code=403)
        wrapper.__context__ = error
        error = wrapper
    assert not forbidden(error) and not forbidden(error, structured_only=True)
    assert classify_error(error).exit_code == 4
    assert classify_error(error, chained=False).exit_code == (3 if wrapped else 4)
    store.api.delete_repo.side_effect = error
    result = cli("clean", REPO, "--yes", rc=4)
    assert result["retryable"]
    store.api.delete_files.assert_not_called()


@pytest.mark.parametrize("rollback", [False, True])
def test_only_unresolved_teardown_blocks_retry_in_nested_reports(rollback):
    report = {"confirmation_error": error_details(RelayError(3, "Denied"))}
    data = {"rollback": report} if rollback else {"clean": {"sites": {"cn": report}}}
    error = RelayError(6, "Timeout", data=data)
    assert error.retryable and not error.unresolved_cleanup
    cleanup = RelayError(6, "Timeout", data={"unreaped": True})
    report["confirmation_error"] = error_details(cleanup)
    assert error.unresolved_cleanup and not error.retryable
