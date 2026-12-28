"""Failure priority and cached-client cleanup for partial and complete adapters."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import TOKEN, assert_sessions_closed

from ms_relay.config import ResolvedSite
from ms_relay.errors import RelayError, is_interrupted
from ms_relay.hub import Hub, managed_hub


@pytest.mark.parametrize("primary", [None, TimeoutError, KeyboardInterrupt, EOFError])
@pytest.mark.parametrize("first", [KeyboardInterrupt, EOFError])
def test_every_close_error_survives_later_timeouts(store, primary, first):
    hub = Hub(ResolvedSite("cn", TOKEN, "direct"), 10)
    api = store.api
    api.legacy._read_session.close.side_effect = first("private detail")
    api.legacy._session.close.side_effect = TimeoutError("private detail")
    api.openapi._read_session.close.side_effect = PermissionError("private detail")
    api.openapi._session.close.side_effect = TimeoutError("private detail")
    result = {"receipt": "completed"}
    with pytest.raises(RelayError) as caught, managed_hub(hub, result):
        if primary:
            raise primary()
    error = caught.value
    if EOFError in (primary, first):
        assert error.exit_code == 7
    else:
        assert error.exit_code == 1 and is_interrupted(error)
    assert not error.retryable
    if not primary:
        assert error.data["receipt"] == "completed"
    close = error.data["close_errors"]
    assert [(item["site"], item["class"]) for item in close] == [
        ("cn", "UNKNOWN" if first is KeyboardInterrupt else "INTEGRITY"),
        ("cn", "TRANSIENT"),
        ("cn", "GUARDRAIL"),
        ("cn", "TRANSIENT"),
    ]
    assert "private detail" not in repr(close)
    assert_sessions_closed(api)


def test_nested_close_group_preserves_individual_failures_without_result(store):
    hub = Hub(ResolvedSite("cn", TOKEN, "direct"), 10)
    store.api.legacy._session.close.side_effect = BaseExceptionGroup(
        "client", [KeyboardInterrupt(), ExceptionGroup("reader", [EOFError()])]
    )
    store.api.openapi._session.close.side_effect = TimeoutError()
    with pytest.raises(RelayError) as caught, managed_hub(hub):
        pass
    assert caught.value.exit_code == 7
    assert [item["class"] for item in caught.value.data["close_errors"]] == [
        "UNKNOWN",
        "INTEGRITY",
        "TRANSIENT",
    ]
    assert_sessions_closed(store.api)


def test_client_lookup_failure_does_not_skip_remaining_sessions():
    class Partial:
        openapi = SimpleNamespace(_session=Mock(), _read_session=Mock())

        def __getattr__(self, name):
            if name == "legacy":
                raise EOFError()
            raise AttributeError(name)

    hub = object.__new__(Hub)
    hub.api, hub.site = Partial(), "cn"
    hub.api.openapi._session.close.side_effect = TimeoutError()
    with pytest.raises(RelayError) as caught, managed_hub(hub, {}):
        raise RelayError(3, "authentication failed")
    assert caught.value.exit_code == 7
    assert [item["class"] for item in caught.value.data["close_errors"]] == [
        "INTEGRITY",
        "TRANSIENT",
    ]
    hub.api.openapi._session.close.assert_called_once_with()
    hub.api.openapi._read_session.close.assert_called_once_with()


def test_slotted_adapter_closes_cached_legacy_without_accessing_lazy_properties(
    monkeypatch,
):
    build = Mock(side_effect=PermissionError("setup failed"))
    legacy = SimpleNamespace(_session=Mock(), _read_session=Mock())

    class Partial:
        __slots__ = ("_legacy", "_openapi")

        @property
        def openapi(self):
            return build()

        @property
        def legacy(self):
            pytest.fail("cleanup must not evaluate lazy legacy")

    api = Partial()
    api._legacy = legacy
    monkeypatch.setattr("modelscope_hub.api.HubApi", lambda **kwargs: api)
    with pytest.raises(PermissionError, match="setup failed"):
        Hub(ResolvedSite("cn", TOKEN, "direct"), 10)
    build.assert_called_once_with()
    legacy._session.close.assert_called_once_with()
    legacy._read_session.close.assert_called_once_with()
