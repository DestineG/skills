"""Offline checks for absence, integrity, interruption and nested teardown errors."""

import gzip
import tarfile
import zlib
from types import SimpleNamespace

import pytest
from conftest import FIRST, assert_no_deletion, failure
from modelscope_hub.errors import (
    FileIntegrityError,
    FileSizeMismatchError,
    NotExistError,
)

from ms_relay import hub
from ms_relay.errors import (
    RelayError,
    classify_error,
    cleanup_failure,
    error_details,
    integrity_failure,
    is_interrupted,
    repo_missing,
)


@pytest.mark.parametrize(
    "body",
    [
        {"Error": "OperationNotAllowed"},
        {"Message": "Permission denied"},
        {"Code": 404, "error": "permission-denied"},
        {"code": "ResourceNotFound", "message": "Access denied to dataset"},
        {"Error": {"Code": "OperationNotAllowed"}},
        {"Error": 403},
        {"Message": "权限不足"},
    ],
)
def test_denial_vetoes_404_on_either_lookup(body):
    denied = NotExistError("gone", status_code=404, response_body=body)
    missing = NotExistError(
        "gone",
        status_code=404,
        response_body={"Code": 404, "Message": "Dataset not found"},
        url="https://example.test/OperationNotAllowed",
    )
    assert repo_missing(missing)
    assert not repo_missing(denied)
    missing.__context__ = denied
    denied.__cause__ = missing
    assert not repo_missing(missing)


def test_denied_confirmation_cannot_allow_peer_deletion(dual_store, mirror, capsys):
    def deny(**kwargs):
        fallback = NotExistError("gone", status_code=404)
        fallback.__context__ = NotExistError(
            "gone", status_code=404, response_body={"Error": "OperationNotAllowed"}
        )
        dual_store.api.get_repo.side_effect = fallback

    dual_store.api.delete_repo.side_effect = deny
    report = failure(
        capsys, "clean", "--from-receipt", mirror, "--site", "all", "--yes", rc=5
    )["data"]
    cn = report["sites"]["cn"]
    assert cn["deletion_unconfirmed"] and not cn["repo_deleted"]
    assert cn["deleted_count"] == 0 and report["skipped_sites"] == ["ai"]
    dual_store.api.delete_repo.assert_called_once()
    dual_store.api.delete_files.assert_not_called()
    dual_store.apis["ai"].delete_repo.assert_not_called()
    dual_store.apis["ai"].delete_files.assert_not_called()


@pytest.mark.parametrize(
    "damage",
    [
        EOFError(),
        gzip.BadGzipFile(),
        tarfile.ReadError(),
        zlib.error(),
        FileIntegrityError("hash"),
        FileSizeMismatchError("size"),
        BrokenPipeError(),
    ],
)
def test_direct_and_cyclic_integrity_classification_agree(damage):
    assert classify_error(damage, chained=False).exit_code == 7
    outer = TimeoutError()
    outer.__cause__ = damage
    damage.__context__ = outer
    assert integrity_failure(outer)
    assert classify_error(outer).exit_code == 7
    assert classify_error(outer, chained=False).exit_code == 6


@pytest.mark.parametrize("kind", ["eof", "gzip", "group", "deflate"])
def test_corrupt_download_is_never_retried_or_switched(
    dual_store, mirror, monkeypatch, capsys, tmp_path, kind
):
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0))
    attempted = []

    def download(**kwargs):
        if kwargs["file_path"] != FIRST:
            return dual_store.download(**kwargs)
        attempted.append(FIRST)
        if kind == "group":
            raise ExceptionGroup("ranges", [TimeoutError(), gzip.BadGzipFile()])
        if kind == "deflate":
            stream = bytearray(gzip.compress(b"data"))
            stream[10] |= 0b110  # Reserved DEFLATE block type after the gzip header.
            gzip.decompress(stream)
            pytest.fail("corrupt gzip stream unexpectedly decoded")
        raise TimeoutError() from (EOFError() if kind == "eof" else gzip.BadGzipFile())

    dual_store.api.download_file.side_effect = download
    result = failure(
        capsys,
        "pull",
        tmp_path / "out",
        "--from-receipt",
        mirror,
        "--workers",
        1,
        "--retries",
        2,
        rc=7,
    )
    assert result["error"]["class"] == "INTEGRITY"
    assert "failover" not in result["data"] and attempted == [FIRST]
    dual_store.apis["ai"].download_file.assert_not_called()


@pytest.mark.parametrize("wrapped", [False, True])
def test_secondary_interrupt_wins_and_preserves_cleanup_diagnostics(wrapped):
    primary = RelayError(6, "Timeout", data={"site": "cn"})
    interrupt = KeyboardInterrupt()
    if wrapped:
        interrupt = TimeoutError()
        interrupt.__cause__ = KeyboardInterrupt()
    with pytest.raises(RelayError, match="KeyboardInterrupt") as caught:
        cleanup_failure(primary, PermissionError(), interrupt)
    error = caught.value
    assert (
        error.exit_code == 1 and error.__cause__ is interrupt and is_interrupted(error)
    )
    assert error.data["site"] == "cn"
    assert error.data["cleanup_error"]["class"] == "GUARDRAIL"
    assert error.data["cleanup_errors"][1]["class"] == (
        "TRANSIENT" if wrapped else "UNKNOWN"
    )


def test_secondary_interrupt_never_displaces_integrity():
    primary = RelayError(7, "Bad data")
    with pytest.raises(RelayError) as caught:
        cleanup_failure(primary, KeyboardInterrupt())
    assert caught.value is primary and primary.exit_code == 7
    assert primary.data["cleanup_error"]["class"] == "UNKNOWN"


def test_interrupt_during_cleanup_after_timeout_is_the_cause():
    interrupt = KeyboardInterrupt()
    with pytest.raises(RelayError, match="KeyboardInterrupt") as caught:
        cleanup_failure(TimeoutError(), interrupt)
    assert caught.value.exit_code == 1 and caught.value.__cause__ is interrupt
    assert caught.value.data["cleanup_error"]["class"] == "UNKNOWN"


@pytest.mark.parametrize("mode", ["clean", "pull-v1", "pull-v2"])
def test_cleanup_uncertainty_survives_aggregate_reports(
    dual_store, original, mirror, tmp_path, capsys, mode
):
    details = error_details(RelayError(6, "Cleanup timeout"))
    dual_store.api.list_repo_files.side_effect = RelayError(
        6, "Read failed", data={"cleanup_error": details}
    )
    dest = tmp_path / "out"
    args = ["clean"] if mode == "clean" else ["pull", dest, "--clean"]
    path = original if mode == "pull-v1" else mirror
    selector = [] if mode == "pull-v1" else ["--site", "cn"]
    result = failure(capsys, *args, "--from-receipt", path, *selector, "--yes", rc=6)
    assert not result["error"]["retryable"]
    data = result["data"]
    if mode != "clean":
        assert data["restored"] == 2 and (dest / "a").read_bytes() == b"alpha"
        data = data["clean"]
        assert not data["error"]["retryable"]
    if mode != "pull-v1":
        data = data["sites"]["cn"]
        assert not data["error"]["retryable"]
    assert data["cleanup_error"] == details
    dual_store.api.list_repo_files.assert_called_once()
    assert_no_deletion(dual_store)


@pytest.mark.parametrize(
    "report",
    [
        {"close_errors": [{"site": "cn"}]},
        {"unreaped": True},
        {"unresolved_cleanup": True},
        {"error": {"class": "TRANSIENT", "retryable": False}},
    ],
)
def test_nested_teardown_blocks_retry_but_ordinary_auth_error_does_not(report):
    sites = {"ai": {"error": error_details(RelayError(3, "Denied"))}}
    error = RelayError(6, "Timeout", data={"clean": {"sites": sites}})
    assert error.retryable and not error.unresolved_cleanup
    sites["cn"] = report
    assert error.unresolved_cleanup and not error.retryable
