import os
import urllib.request

import pytest
import requests

from ms_relay.network import network_isolation

TOKENS = ("MODELSCOPE_API_TOKEN", "MODELSCOPE_API_TOKEN_CN", "MODELSCOPE_API_TOKEN_AI")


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
    for key in TOKENS:
        monkeypatch.setenv(key, "value-" + key)
    before = dict(os.environ)
    original = proxy_functions()
    with pytest.raises(RuntimeError), network_isolation(mode):
        assert all(key not in os.environ for key in TOKENS)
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
                dict(os.environ) == {k: v for k, v in before.items() if k not in TOKENS}
                and urllib.request.getproxies() == fake()
                and requests.Session().trust_env
            )
        raise RuntimeError
    assert (
        dict(os.environ) == before
        and urllib.request.getproxies is fake
        and proxy_functions() == original
    )


@pytest.mark.parametrize("mode", ["env", "direct"])
def test_nested_tokens_restored_exactly(monkeypatch, mode):
    monkeypatch.delenv(TOKENS[0], raising=False)
    monkeypatch.setenv(TOKENS[1], "cn-marker")
    monkeypatch.setenv(TOKENS[2], "")
    with network_isolation(mode):
        assert all(key not in os.environ for key in TOKENS)
        os.environ[TOKENS[0]] = "temporary"
        with pytest.raises(KeyboardInterrupt), network_isolation(mode):
            assert all(key not in os.environ for key in TOKENS)
            os.environ[TOKENS[2]] = "unexpected"
            raise KeyboardInterrupt
        assert os.environ[TOKENS[0]] == "temporary"
        assert TOKENS[2] not in os.environ
    assert [os.getenv(key) for key in TOKENS] == [None, "cn-marker", ""]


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
