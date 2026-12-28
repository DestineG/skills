"""Offline SDK and mirror regressions for ambiguous 404s and conflicting 403s."""

import json

import pytest
import requests
from conftest import failed_data
from modelscope_hub.errors import (
    AlreadyExistsError,
    APIError,
    InvalidParameter,
    NotExistError,
    PermissionDeniedError,
    QuotaExceededError,
    RateLimitError,
    raise_for_status,
)

from ms_relay.errors import (
    ExitCode,
    RelayError,
    classify_error,
    forbidden,
    repo_missing,
)


def _sdk_error(status, body, *, url="https://example.test/dataset"):
    response = requests.Response()
    response.request = requests.Request("GET", url).prepare()
    response.status_code = status
    response._content = json.dumps(body).encode()
    with pytest.raises(APIError) as caught:
        raise_for_status(response)
    return caught.value


def _assert_cleanup_stops(store, mirror, capsys, code):
    before = {key: data.copy() for key, data in store.repos.items()}
    result = failed_data(
        capsys, "clean", "--from-receipt", mirror, "--yes", "--site", "all", rc=code
    )
    cn = result["sites"]["cn"]
    assert cn["error"]["class"] == code.name
    assert cn["deletion_unconfirmed"] and cn["unconfirmed_paths"]
    assert not cn["degraded"] and not cn["repo_deleted"] and not cn["files_deleted"]
    assert not cn["deleted_count"] and not result["deleted_count"]
    assert result["deletion_unconfirmed"] and result["skipped_sites"] == ["ai"]
    store.api.delete_repo.assert_called_once()
    store.api.delete_files.assert_not_called()
    store.apis["ai"].delete_repo.assert_not_called()
    store.apis["ai"].delete_files.assert_not_called()
    assert store.repos == before


@pytest.mark.parametrize(
    "message",
    [
        "You must be logged in to access this dataset.",
        "You must be signed in to view this repository.",
        "Access to this private dataset is restricted.",
    ],
)
def test_denied_404_cannot_confirm_deletion(dual_store, mirror, capsys, message):
    assert not repo_missing(NotExistError(message, status_code=404))
    error = _sdk_error(404, {"code": "ResourceNotFound", "error": {"message": message}})
    assert not repo_missing(error)
    # The SDK retries a missing dataset on the legacy API inside its except block.
    fallback = _sdk_error(404, {"Message": "Dataset not found"})
    assert repo_missing(fallback)
    fallback.__context__ = error

    def deny_confirmation(**kwargs):
        dual_store.api.get_repo.side_effect = fallback

    dual_store.api.delete_repo.side_effect = deny_confirmation
    _assert_cleanup_stops(dual_store, mirror, capsys, ExitCode.NOT_FOUND)


@pytest.mark.parametrize(
    "detail",
    [
        {"code": "LoginRequired"},
        {"errorCode": "SIGN_IN_REQUIRED"},
        {"error": "LoginRequired"},
        {"reason": "SignInRequired"},
        {"type": "LoginRequired"},
        {"error_type": "LOGIN_REQUIRED"},
        {"loginRequired": True},
        {"need_login": 1},
        {"sign-in-required": "true"},
        {"accessRestricted": True},
        {"isLoggedIn": False},
    ],
)
def test_structured_denial_vetoes_fallback_404(detail):
    error = _sdk_error(404, {"code": "ResourceNotFound", "errors": [detail]})
    fallback = NotExistError("gone", status_code=404)
    fallback.__context__ = error
    assert not repo_missing(error) and not repo_missing(fallback)


def test_missing_private_dataset_and_echoed_url_are_not_denials():
    url = "https://example.test/LoginRequired/sign-in-required/access-restricted"
    body = {
        "code": "ResourceNotFound",
        "message": f"Private dataset not found at {url}",
        "loginRequired": False,
        "access_restricted": "false",
        "isLoggedIn": True,
    }
    assert repo_missing(_sdk_error(404, body))
    assert repo_missing(_sdk_error(404, {"code": "ResourceNotFound"}, url=url))


_NON_AUTH = [
    ("RateLimitExceed", RateLimitError, ExitCode.TRANSIENT),
    ("ResourceNotFound", NotExistError, ExitCode.NOT_FOUND),
    ("InputParameterError", InvalidParameter, ExitCode.UNAVAILABLE),
    ("QuotaLimitExceed", QuotaExceededError, ExitCode.UNAVAILABLE),
    ("DuplicateEntity", AlreadyExistsError, ExitCode.UNAVAILABLE),
]


@pytest.mark.parametrize("business,kind,code", _NON_AUTH)
def test_sdk_non_auth_403_stops_cleanup(
    dual_store, mirror, capsys, business, kind, code
):
    error = _sdk_error(403, {"code": business})
    assert type(error) is kind
    assert classify_error(error).exit_code == code
    assert not forbidden(error) and not forbidden(error, structured_only=True)
    dual_store.api.delete_repo.side_effect = error
    _assert_cleanup_stops(dual_store, mirror, capsys, code)


@pytest.mark.parametrize("business,kind,code", _NON_AUTH)
def test_non_auth_signals_override_permission_wrapper(business, kind, code):
    for error in (
        kind("request failed", status_code=403),
        _sdk_error(403, {"errors": [{"error_code": business}]}),
        _sdk_error(403, {"Error": business}),
    ):
        wrapper = PermissionDeniedError("denied", status_code=403)
        wrapper.__cause__ = error
        assert classify_error(error).exit_code == code
        assert classify_error(wrapper).exit_code == code
        assert classify_error(wrapper, chained=False).exit_code == ExitCode.AUTH
        assert not forbidden(error) and not forbidden(wrapper, structured_only=True)
        relay = RelayError(ExitCode.AUTH, "denied")
        relay.status_code = 403
        relay.__cause__ = error
        assert not forbidden(relay, structured_only=True)


@pytest.mark.parametrize(
    "status,business", [(403, "OperationNotAllowed"), (400, 10020301011)]
)
def test_permission_refusal_still_permits_file_fallback(
    dual_store, mirror, cli, status, business
):
    error = _sdk_error(status, {"code": business, "message": "ResourceNotFound"})
    assert classify_error(error).exit_code == ExitCode.AUTH
    assert forbidden(error, structured_only=True)
    dual_store.api.delete_repo.side_effect = error
    result = cli("clean", "--from-receipt", mirror, "--yes", "--site", "cn")
    cn = result["sites"]["cn"]
    assert cn["degraded"] and cn["files_deleted"] and not cn["repo_deleted"]
    dual_store.api.delete_repo.assert_called_once()
    dual_store.api.delete_files.assert_called()
