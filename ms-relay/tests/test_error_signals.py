"""Offline deletion and retry checks for nested API and teardown failures."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from conftest import failed_data
from modelscope_hub.errors import (
    APIError,
    AuthenticationError,
    NotExistError,
    PermissionDeniedError,
    raise_for_status,
)

from ms_relay import hub
from ms_relay.errors import (
    ExitCode,
    RelayError,
    auth_rejected,
    classify_error,
    cleanup_failure,
    cleanup_flags,
    forbidden,
    repo_missing,
)


def _assert_stopped(store, mirror, capsys, code):
    before = {key: data.copy() for key, data in store.repos.items()}
    result = failed_data(
        capsys, "clean", "--from-receipt", mirror, "--site", "all", "--yes", rc=code
    )
    cn = result["sites"]["cn"]
    assert cn["error"]["class"] == code.name and cn["deletion_unconfirmed"]
    assert cn["unconfirmed_paths"] and not cn["repo_deleted"]
    assert not cn["degraded"] and not cn["files_deleted"] and not cn["deleted_count"]
    assert result["deletion_unconfirmed"] and not result["deleted_count"]
    assert result["skipped_sites"] == ["ai"]
    store.api.delete_repo.assert_called_once()
    store.api.delete_files.assert_not_called()
    store.apis["ai"].delete_repo.assert_not_called()
    store.apis["ai"].delete_files.assert_not_called()
    assert store.repos == before


@pytest.mark.parametrize(
    "body",
    [
        {"Message": "This dataset is private or does not exist."},
        {"Message": "This dataset is restricted."},
        {"Message": "Only signed-in users can access this private dataset."},
        {"Message": "Access to dataset alice/foo is restricted."},
        {"Message": "This dataset is private."},
        {"errors": [{"type": "AuthenticationRequired"}]},
        {"error": {"signedInRequired": True}},
        {"error": {"httpStatus": 503}},
        {"error": {"status_code": 429}},
        {"errors": [{"httpStatusCode": 429}]},
        {"error": {"status": 503}},
    ],
)
def test_ambiguous_lookup_blocks_peer_cleanup(dual_store, mirror, capsys, body):
    ambiguous = NotExistError("missing", status_code=404, response_body=body)
    assert not repo_missing(ambiguous)
    fallback = NotExistError("Dataset not found", status_code=404)
    assert repo_missing(fallback)
    fallback.__context__ = ambiguous
    ambiguous.__cause__ = fallback
    assert not repo_missing(fallback)

    def deny_confirmation(**kwargs):
        dual_store.api.get_repo.side_effect = fallback

    dual_store.api.delete_repo.side_effect = deny_confirmation
    _assert_stopped(dual_store, mirror, capsys, ExitCode.NOT_FOUND)


@pytest.mark.parametrize(
    "message",
    ["Dataset not found", "Repository does not exist", "Private dataset not found"],
)
def test_unambiguous_absence_still_confirms_deletion(message):
    body = {"Message": message, "error": {"httpStatus": 404, "signedInRequired": False}}
    assert repo_missing(NotExistError(message, status_code=404, response_body=body))


@pytest.mark.parametrize(
    "body,code",
    [
        ({"error": {"type": "E3027"}}, ExitCode.UNAVAILABLE),
        ({"errors": [{"type": "QuotaLimitExceed"}]}, ExitCode.UNAVAILABLE),
        ({"errors": [{"type": "RateLimitExceed"}]}, ExitCode.TRANSIENT),
        ({"errors": [{"Error-Type": "rate_limit_exceed"}]}, ExitCode.TRANSIENT),
        ({"error": {"error_type": "InputParameterError"}}, ExitCode.UNAVAILABLE),
        ({"error": {"error_type": "ResourceNotFound"}}, ExitCode.NOT_FOUND),
    ],
)
def test_non_auth_type_blocks_file_fallback(dual_store, mirror, capsys, body, code):
    error = PermissionDeniedError("denied", status_code=403, response_body=body)
    assert classify_error(error).exit_code == code
    assert not forbidden(error, structured_only=True)
    dual_store.api.delete_repo.side_effect = error
    _assert_stopped(dual_store, mirror, capsys, code)


@pytest.mark.parametrize(
    "body",
    [
        {"code": "InvalidAuthentication"},
        {"Code": 10010103009},
        {"errors": [{"http_status_code": 401}]},
        {"error": "InvalidAuthentication"},
        {"errors": [10010103009]},
        {"error": {"type": "AuthenticationError"}},
        {"errors": [{"error_type": "E3001"}]},
        {"errors": [{"ERROR-TYPE": "invalid_authentication"}]},
    ],
)
def test_rejected_credentials_never_allow_fallback(dual_store, mirror, capsys, body):
    error = PermissionDeniedError("denied", status_code=403, response_body=body)
    assert auth_rejected(error)
    assert classify_error(error).exit_code == ExitCode.AUTH
    assert not forbidden(error, structured_only=True)
    dual_store.api.delete_repo.side_effect = error
    _assert_stopped(dual_store, mirror, capsys, ExitCode.AUTH)


@pytest.mark.parametrize(
    "body", [{"code": "InvalidAuthentication"}, {"Code": 10010103009}]
)
def test_sdk_credential_rejection_on_http_403(body):
    response = requests.Response()
    response.request = requests.Request(
        "DELETE", "https://example.test/dataset"
    ).prepare()
    response.status_code = 403
    response._content = json.dumps(body).encode()
    with pytest.raises(AuthenticationError) as caught:
        raise_for_status(response)
    error = caught.value
    assert error.error_code == "E3001" and auth_rejected(error)
    assert classify_error(error).exit_code == ExitCode.AUTH
    assert not forbidden(error) and not forbidden(error, structured_only=True)


@pytest.mark.parametrize(
    "cause",
    [
        AuthenticationError("invalid", status_code=401),
        AuthenticationError("invalid", status_code=403),
        APIError("rejected", status_code=401),
        type("InvalidAuthentication", (Exception,), {})(),
    ],
)
def test_permission_wrapper_cannot_override_auth_failure(
    dual_store, mirror, capsys, cause
):
    wrapper = PermissionDeniedError("denied", status_code=403)
    wrapper.__cause__ = cause
    cause.__context__ = wrapper
    assert classify_error(wrapper).exit_code == ExitCode.AUTH
    assert not forbidden(wrapper, structured_only=True)
    dual_store.api.delete_repo.side_effect = wrapper
    _assert_stopped(dual_store, mirror, capsys, ExitCode.AUTH)


def test_conflicting_permission_and_response_status_block_fallback():
    error = PermissionDeniedError("denied", status_code=403)
    error.response = SimpleNamespace(status_code=401)
    assert not forbidden(error, structured_only=True)


@pytest.mark.parametrize(
    "error",
    [
        APIError("rejected", status_code=403),
        PermissionDeniedError("denied", status_code=403),
        PermissionDeniedError(
            "denied", status_code=403, response_body={"code": "OperationNotAllowed"}
        ),
    ],
)
def test_permission_still_permits_fallback(error):
    assert forbidden(error, structured_only=True)
    assert not auth_rejected(error)


@pytest.mark.parametrize(
    "signal,code",
    [
        ("QuotaLimitExceed", ExitCode.UNAVAILABLE),
        ("RateLimitExceed", ExitCode.TRANSIENT),
    ],
)
def test_non_auth_codes_outrank_rejection_signal(signal, code):
    body = {"error": "InvalidAuthentication", "errors": [{"type": signal}]}
    error = AuthenticationError("invalid", status_code=403, response_body=body)
    assert not auth_rejected(error)
    assert classify_error(error).exit_code == code
    assert not forbidden(error, structured_only=True)


@pytest.mark.parametrize("marker", ["unresolved_cleanup", "unreaped"])
@pytest.mark.parametrize("relay_wrapper", [False, True])
def test_cyclic_group_teardown_blocks_retry(marker, relay_wrapper):
    data = {"diagnostics": [{"data": {marker: True}}]}
    data["self"] = data
    failure = RelayError(8, "cleanup", data=data)
    wrapper = (
        RelayError(6, "read", data={"site": "cn"}) if relay_wrapper else TimeoutError()
    )
    wrapper.__cause__ = ExceptionGroup("workers", [TimeoutError(), failure])
    failure.__context__ = wrapper
    error = classify_error(wrapper)
    assert error.exit_code == ExitCode.TRANSIENT
    assert error.data[marker] and error.unresolved_cleanup and not error.retryable
    assert classify_error(wrapper, chained=False).retryable
    if relay_wrapper:
        assert error.data["site"] == "cn" and wrapper.data == {"site": "cn"}
    attempt = Mock(side_effect=wrapper)
    with pytest.raises(type(wrapper)) as caught:
        hub.retry(attempt, 2)
    assert caught.value is wrapper
    attempt.assert_called_once()


@pytest.mark.parametrize(
    "secondary,code",
    [
        (TimeoutError(), ExitCode.TRANSIENT),
        (KeyboardInterrupt(), ExitCode.UNKNOWN),
        (EOFError(), ExitCode.INTEGRITY),
    ],
)
def test_secondary_failure_preserves_unreaped_during_teardown(secondary, code):
    worker = RelayError(8, "worker may still be alive")
    worker.unreaped = True
    secondary.__cause__ = ExceptionGroup("workers", [worker])
    worker.__context__ = secondary
    primary = RelayError(6, "timeout", data={"site": "cn"})
    with pytest.raises(RelayError) as caught:
        cleanup_failure(primary, secondary)
    error = caught.value
    assert error.exit_code == code and not error.retryable
    assert error.data["unreaped"] and error.data["site"] == "cn"
    assert error.data["cleanup_error"]["class"] == code.name
    assert cleanup_flags(None) == {}
    assert cleanup_flags(secondary, chained=False) == {}
