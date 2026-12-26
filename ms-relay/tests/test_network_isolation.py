import os
import urllib.request

import pytest
import requests

from ms_relay.network import network_isolation


def proxy_functions():
    return (
        urllib.request.getproxies,
        requests.Session.__init__,
        requests.utils.getproxies,
        requests.utils.get_environ_proxies,
        requests.sessions.get_environ_proxies,
    )


@pytest.mark.parametrize("mode", ["env", "direct"])
def test_wininet(monkeypatch, mode):
    fake = lambda: {"http": "registry"}
    monkeypatch.setattr(urllib.request, "getproxies", fake)
    monkeypatch.setenv("HtTp_PrOxY", "http://vpn")
    monkeypatch.setenv("all_proxy", "http://vpn")
    before = dict(os.environ)
    original = proxy_functions()
    with pytest.raises(RuntimeError), network_isolation(mode):
        if mode == "direct":
            assert (
                not urllib.request.getproxies()
                and not requests.utils.get_environ_proxies("https://example.org")
            )
            assert os.environ["NO_PROXY"] == os.environ["no_proxy"] == "*"
            assert not any(
                k.lower() in ("http_proxy", "https_proxy", "all_proxy")
                for k in os.environ
            )
            for session in (
                requests.Session(),
                requests.sessions.Session(),
                requests.session(),
            ):
                assert not session.trust_env and session.proxies == {}
        else:
            assert (
                dict(os.environ) == before
                and urllib.request.getproxies() == fake()
                and requests.Session().trust_env
            )
        raise RuntimeError
    assert (
        dict(os.environ) == before
        and urllib.request.getproxies is fake
        and proxy_functions() == original
    )


def test_nested_direct_restores_only_proxy_state(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "internal")
    monkeypatch.setenv("MS_RELAY_TEST_OTHER", "before")
    monkeypatch.delenv("NEW_PROXY", raising=False)
    original = proxy_functions()
    with network_isolation("direct"):
        outer = proxy_functions()
        with network_isolation("direct"):
            assert not requests.sessions.get_environ_proxies("https://example.org")
            assert not requests.utils.getproxies()
            os.environ["NEW_PROXY"] = "ignored"
            os.environ["MS_RELAY_TEST_OTHER"] = "after"
        assert proxy_functions() == outer
        assert not requests.Session().trust_env
        assert os.environ["NO_PROXY"] == "*"
        assert "NEW_PROXY" not in os.environ
    assert proxy_functions() == original
    assert os.environ["NO_PROXY"] == "internal"
    assert os.environ["MS_RELAY_TEST_OTHER"] == "after"
