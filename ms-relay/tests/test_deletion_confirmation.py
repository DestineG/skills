"""Offline regression checks for ambiguous repository and file deletion results."""

import pytest
from conftest import FIRST, REPO, failed_data
from modelscope_hub.errors import NotExistError, PermissionDeniedError

from ms_relay.errors import (
    ExitCode,
    RelayError,
    classify_error,
    forbidden,
    repo_missing,
)


@pytest.mark.parametrize(
    "message",
    [
        "You do not have access to this dataset.",
        "Access denied",
        "Not authorized",
        "You don't have access.",
        "Your access is denied.",
        "Access has been denied.",
        "You are not permitted to access this dataset.",
        "You do not have sufficient permissions.",
        "You aren't authorised to view this dataset.",
        "Access to this dataset is denied.",
        "Please log in to access this dataset",
        "Sign in to continue.",
        "You need permission to view this dataset.",
        "Authentication is required.",
        "Please authenticate to access this dataset.",
        "Invalid credentials.",
        "Your access token is invalid.",
        "Storage quota exceeded.",
        "You have reached your storage quota.",
    ],
)
def test_access_denial_vetoes_404_even_with_missing_code(message):
    body = {"Code": "ResourceNotFound", "Error": {"Message": message}}
    assert not repo_missing(NotExistError("gone", status_code=404, response_body=body))
    assert not repo_missing(NotExistError(message, status_code=404))


@pytest.mark.parametrize(
    "field", ["status", "status_code", "StatusCode", "http_status", "httpStatusCode"]
)
@pytest.mark.parametrize("status", [401, "403"])
def test_nested_denial_status_vetoes_404(field, status):
    body = {"Code": 404, "errors": [{"details": {field: status}}]}
    denied = NotExistError("gone", status_code=404, response_body=body)
    fallback = NotExistError("gone", status_code=404)
    fallback.__context__ = denied
    assert not repo_missing(denied)
    assert not repo_missing(fallback)


@pytest.mark.parametrize(
    "field,value",
    [
        ("Error-Message", "Access to this dataset is denied."),
        ("Error-Messages", ["Please log in"]),
        ("error_msg", "Please log in to access this dataset"),
        ("ErrorMessage", "Unauthorized"),
        ("ERROR-MSG", "Forbidden"),
        ("errMsg", "Token rejected"),
        ("error_description", "Please sign in"),
        ("Error-Code", "InvalidAuthentication"),
        ("ERROR-CODE", "QuotaLimitExceed"),
    ],
)
def test_nested_error_alias_vetoes_404(field, value):
    body = {"Code": "ResourceNotFound", "errors": [{"errorCode": 404, field: value}]}
    denied = NotExistError("gone", status_code=404, response_body=body)
    assert not repo_missing(denied)


def test_quota_exception_without_code_vetoes_404():
    class StorageQuotaExceededError(Exception):
        status_code = 404

    error = StorageQuotaExceededError("missing")
    assert classify_error(error).exit_code == ExitCode.UNAVAILABLE
    assert not repo_missing(error)


def test_echoed_access_denial_url_does_not_veto_absence():
    url = "https://example.test/access-denied/sign-in/permission?status=401"
    body = {"status": 404, "Message": f"Dataset not found at {url}"}
    assert repo_missing(
        NotExistError(f"Missing {url}", status_code=404, response_body=body)
    )


@pytest.mark.parametrize(
    "body",
    [
        {"Code": 404, "Message": "You do not have access to this dataset."},
        {"Code": "ResourceNotFound", "Error": {"httpStatus": 403}},
        {"Message": "Access to this dataset is denied."},
        {"Message": "Please log in to access this dataset"},
    ],
)
def test_ambiguous_404_stops_next_site_deletion(dual_store, mirror, capsys, body):
    def deny_confirmation(**kw):
        dual_store.api.get_repo.side_effect = NotExistError(
            "missing", status_code=404, response_body=body
        )

    dual_store.api.delete_repo.side_effect = deny_confirmation
    result = failed_data(
        capsys, "clean", "--from-receipt", mirror, "--yes", "--site", "all", rc=5
    )
    cn = result["sites"]["cn"]
    assert cn["deletion_unconfirmed"] and not cn["repo_deleted"]
    assert not cn["deleted_count"] and result["skipped_sites"] == ["ai"]
    dual_store.api.delete_repo.assert_called_once()
    dual_store.api.delete_files.assert_not_called()
    dual_store.apis["ai"].delete_repo.assert_not_called()
    dual_store.apis["ai"].delete_files.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {"Error": "NotStorageQuotaExceeded"},
        {"Error": "https://example.test/StorageQuotaExceeded"},
        {"Message": "StorageQuotaExceeded"},
        {"Error": {"Error-Code": "NotQuotaLimitExceed"}},
        {"Error": {"Error-Code": "https://example.test/QuotaLimitExceed"}},
        {"Error-Message": "QuotaLimitExceed"},
    ],
)
def test_quota_requires_exact_business_code(body):
    error = PermissionDeniedError("denied", status_code=403, response_body=body)
    assert classify_error(error).exit_code == ExitCode.AUTH
    assert forbidden(error, structured_only=True)


def test_auth_wrapper_cannot_override_chained_quota():
    error = RelayError(ExitCode.AUTH, "Forbidden")
    error.status_code = 403
    error.__cause__ = PermissionDeniedError(
        "denied", status_code=403, response_body={"Error": "StorageQuotaExceeded"}
    )
    assert classify_error(error).exit_code == ExitCode.AUTH
    assert not forbidden(error, structured_only=True)


@pytest.mark.parametrize(
    "body,code",
    [
        ({"Error": "StorageQuotaExceeded"}, ExitCode.UNAVAILABLE),
        ({"details": [{"error": "E3027"}]}, ExitCode.UNAVAILABLE),
        ({"Error": {"Error-Code": "QuotaLimitExceed"}}, ExitCode.UNAVAILABLE),
        ({"errors": [{"ERROR_CODE": "E3027"}]}, ExitCode.UNAVAILABLE),
        ("QuotaLimitExceeded", ExitCode.UNAVAILABLE),
        (None, ExitCode.INTEGRITY),
    ],
)
def test_non_auth_403_cannot_trigger_file_fallback(store, pushed, capsys, body, code):
    error = PermissionDeniedError("denied", status_code=403, response_body=body)
    if body is None:
        error.__cause__ = EOFError()
    assert classify_error(error).exit_code == code
    assert not forbidden(error, structured_only=True)
    store.api.delete_repo.side_effect = error
    before = store.data.copy()
    result = failed_data(capsys, "clean", REPO, "--yes", rc=code)
    assert not result["degraded"] and not result["files_deleted"]
    assert result["deletion_unconfirmed"] and not result["repo_deleted"]
    assert store.data == before
    store.api.delete_repo.assert_called_once()
    store.api.delete_files.assert_not_called()


def test_orphan_reappearing_after_empty_listing_invalidates_completion(store, capsys):
    store.data[FIRST] = b"original"

    def listing(**kw):
        items = store.files(**kw)
        if not items:
            # The confirmation sees no files. Final verification sees a replacement.
            store.data[FIRST] = b"replacement"
        return items

    store.api.list_repo_files.side_effect = listing
    result = failed_data(
        capsys, "clean", REPO, "--force-no-manifest", "--endpoint", "cn", "--yes", rc=8
    )
    assert not result["files_deleted"] and result["partial_deletion"]
    assert result["deleted_count"] == 1 and result["deleted_paths"] == [FIRST]
    assert store.data == {FIRST: b"replacement"}
    store.api.delete_files.assert_called_once()
    store.api.delete_repo.assert_not_called()
