"""Exercise the real SDK through requests, stopping before network I/O."""

from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote

import pytest
import requests
from conftest import REPO, TOKEN, TOKENS, assert_sessions_closed
from modelscope_hub.constants import API_MAX_RETRIES
from modelscope_hub.errors import HubError

from ms_relay.config import SITES, ResolvedSite
from ms_relay.errors import RelayError
from ms_relay.hub import Hub, connect
from ms_relay.network import network_isolation


@pytest.fixture
def wire(monkeypatch):
    wire = SimpleNamespace(calls=[], redirects=[], status=200)

    def send(self, request, **kwargs):
        wire.calls.append((request, kwargs))
        response = requests.Response()
        response.request = request
        response.url = request.url
        response._content = b'{"data":{"username":"alice"}}'
        response._content_consumed = True
        response.status_code = wire.status
        if wire.redirects:
            response.status_code, response.headers["Location"] = wire.redirects.pop(0)
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return wire


@pytest.mark.parametrize(
    "invalid",
    [
        SimpleNamespace(site="cn", token=TOKENS["cn"], network="direct"),
        ResolvedSite("auto", TOKEN, "direct"),
        ResolvedSite("cn", "", "direct"),
        ResolvedSite("cn", "invalid token", "direct"),
    ],
)
def test_requires_concrete_site_before_sdk_creation(store, invalid):
    with pytest.raises(RelayError):
        Hub(invalid, 10)
    assert store.calls == []


def test_partial_sdk_setup_closes_openapi_without_reconstructing_legacy(monkeypatch):
    # Leave the installed HubApi's lazy properties in place.
    client = SimpleNamespace(_session=Mock(), _read_session=Mock())
    openapi = Mock(return_value=client)
    legacy = Mock(side_effect=PermissionError("legacy initialization failed"))
    monkeypatch.setattr("modelscope_hub.api.OpenAPIClient", openapi)
    monkeypatch.setattr("modelscope_hub.api.LegacyClient", legacy)
    with pytest.raises(RelayError) as caught:
        Hub(ResolvedSite("cn", TOKEN, "direct"), 10)
    assert caught.value.exit_code == 8
    openapi.assert_called_once()
    legacy.assert_called_once()
    client._session.close.assert_called_once_with()
    client._read_session.close.assert_called_once_with()


def test_direct_client_attributes_close_independently(monkeypatch):
    def client():
        return SimpleNamespace(_session=Mock(), _read_session=Mock())

    api = SimpleNamespace(openapi=client(), legacy=client())
    api.legacy._read_session.close.side_effect = TimeoutError
    monkeypatch.setattr("modelscope_hub.api.HubApi", lambda **kwargs: api)
    hub = Hub(ResolvedSite("cn", TOKEN, "direct"), 10)
    with pytest.raises(TimeoutError):
        hub.close()
    assert_sessions_closed(api)


def test_injected_client_is_closed_even_when_other_property_fails(monkeypatch):
    build = Mock(side_effect=PermissionError("openapi initialization failed"))

    class PartialApi:
        @property
        def openapi(self):
            return build()

    api = PartialApi()
    api.legacy = SimpleNamespace(_session=Mock(), _read_session=Mock())
    monkeypatch.setattr("modelscope_hub.api.HubApi", lambda **kwargs: api)
    with pytest.raises(PermissionError):
        Hub(ResolvedSite("cn", TOKEN, "direct"), 10)
    build.assert_called_once()
    api.legacy._session.close.assert_called_once_with()
    api.legacy._read_session.close.assert_called_once_with()


@pytest.mark.parametrize("mode", ["env", "direct"])
@pytest.mark.parametrize("site", SITES)
def test_bound_probe_and_promoted_client(monkeypatch, tmp_path, wire, site, mode):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected ambient credentials")

    monkeypatch.setattr("modelscope_hub.api.get_default_config", forbidden)
    monkeypatch.setattr("modelscope_hub.config.HubConfig.load_token", forbidden)
    monkeypatch.setattr("requests.sessions.get_netrc_auth", forbidden)
    monkeypatch.setenv("MODELSCOPE_ENDPOINT", "https://foreign.invalid")
    token = TOKENS[site]
    with network_isolation(mode):
        hub = connect(ResolvedSite(site, token, mode), 1.25, probe=True)
    assert hub.site == site and hub.user == "alice" and hub.rtt_s >= 0
    assert len(wire.calls) == 1
    request, kwargs = wire.calls[0]
    assert request.url.startswith(SITES[site] + "/") and request.url.endswith(
        "/users/me"
    )
    assert request.headers["Authorization"] == "Bearer " + token
    assert "m_session_id=" + token in request.headers["Cookie"]
    assert kwargs["timeout"] == (1.25, 1.25)
    assert hub.api.openapi._max_retries == API_MAX_RETRIES
    assert not (tmp_path / "modelscope").exists()
    hub.set_timeout(40)
    assert hub.worker == (mode, site, token, 40)
    assert hub.api.legacy._timeout == hub.api.openapi._timeout == (40, 40)
    hub.api.legacy.upload_blob(f"https://lfs.modelscope.{site}/object", b"abc", 3)
    request, kwargs = wire.calls[-1]
    assert request.method == "PUT"
    assert request.headers["Authorization"] == "Bearer " + token
    assert request.headers["Cookie"] == "m_session_id=" + token


def test_probe_only_attempts_once(wire):
    wire.status = 503
    with network_isolation("direct"), pytest.raises(HubError):
        connect(ResolvedSite("cn", TOKEN, "direct"), 2, probe=True)
    assert len(wire.calls) == 1


@pytest.fixture
def api(wire):
    # Simulate an SDK client outliving its original isolation context.
    with network_isolation("direct"):
        hub = Hub(ResolvedSite("cn", TOKEN, "direct"), 12)
    assert hub.user is None and not wire.calls
    return hub.api


@pytest.mark.parametrize(
    "url",
    [
        "http://www.modelscope.cn/",
        "https://www.modelscope.cn:8443/",
        "https://lfs.modelscope.ai/",
        "https://lfs.modelscope.cn.external.invalid/upload",
        "https:" + "//www.modelscope.cn" + "@external.invalid/",
        "https:" + "//external.invalid" + "@www.modelscope.cn/",
        "https://external.invalid/",
    ],
)
def test_lfs_rejects_unexpected_origin_before_sending(api, wire, url):
    with pytest.raises(RelayError) as error:
        api.legacy.upload_blob(url, b"abc", 3)
    assert error.value.exit_code == 8 and not wire.calls


@pytest.mark.parametrize("client", ["openapi", "legacy"])
@pytest.mark.parametrize("session", ["_session", "_read_session"])
def test_every_session_blocks_cross_site_redirect(api, wire, client, session):
    wire.redirects.append((302, SITES["ai"] + "/redirect"))
    transport = getattr(getattr(api, client), session)
    with pytest.raises(RelayError):
        transport.get(SITES["cn"], cookies={"m_session_id": TOKEN})
    assert len(wire.calls) == 1


@pytest.mark.parametrize("status", [302, 307, 308])
def test_lfs_upload_never_redirects_to_external_host(api, wire, status):
    wire.redirects.append((status, "https://external.invalid/receive"))
    with pytest.raises(RelayError):
        api.legacy.upload_blob("https://lfs.modelscope.cn/object", b"abc", 3)
    assert len(wire.calls) == 1


def test_storage_download_redirect_drops_auth_on_every_hop(api, wire):
    wire.redirects.extend(
        [
            (302, "https://storage.invalid/signed"),
            (307, "https://cdn.invalid/deliver"),
        ]
    )
    api.legacy._read_session.cookies.set("modelscope_session", TOKEN)
    api.legacy.download_stream(REPO, "dataset", "payload.part")
    initial, *hops = wire.calls
    assert TOKEN in initial[0].headers["Cookie"]
    assert TOKEN in initial[0].headers["Authorization"]
    assert len(hops) == 2
    for req, _ in hops:
        assert "Authorization" not in req.headers and "Cookie" not in req.headers
        assert TOKEN not in repr(req.headers) and req.body is None


def test_cross_host_redirect_never_reattaches_domainless_sdk_cookies(api, wire):
    wire.redirects.extend([(302, "https://lfs.modelscope.cn/object"), (302, "/final")])
    api.whoami()
    assert len(wire.calls) == 3
    for request, _ in wire.calls[1:]:
        assert (
            "Authorization" not in request.headers and "Cookie" not in request.headers
        )


def test_only_dataset_file_downloads_may_follow_storage_redirects(api, wire):
    wire.redirects.append((302, "https://storage.invalid/tree"))
    with pytest.raises(RelayError):
        api.legacy._read_session.get(SITES["cn"] + "/api/v1/datasets/alice/repo/tree")
    assert len(wire.calls) == 1


def test_download_still_cannot_visit_peer_site(api, wire):
    wire.redirects.append((302, "https://lfs.modelscope.ai/payload"))
    with pytest.raises(RelayError):
        api.legacy.download_stream(REPO, "dataset", "payload.part")
    assert len(wire.calls) == 1


def test_redirect_refuses_echoed_token_in_signed_url(api, wire):
    wire.redirects.append((302, "https://storage.invalid/?id=" + quote(TOKEN, safe="")))
    with pytest.raises(RelayError):
        api.legacy.download_stream(REPO, "dataset", "payload.part")
    assert len(wire.calls) == 1


def test_sdk_region_probe_cannot_send_cookie_elsewhere(api, wire):
    with pytest.raises(RelayError):
        api.downloader._probe_redirect_url(SITES["ai"], {}, {"m_session_id": TOKEN})
    assert not wire.calls
