import os
import urllib.request

import pytest
import requests
from ms_relay.network import network_isolation


@pytest.mark.parametrize("mode", ["env", "direct"])
def test_wininet(monkeypatch, mode):
    fake = lambda: {"http": "registry"}
    monkeypatch.setattr(urllib.request, "getproxies", fake)
    monkeypatch.setenv("HtTp_PrOxY", "http://vpn")
    monkeypatch.setenv("all_proxy", "http://vpn")
    before = dict(os.environ)
    original = requests.Session.__init__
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
        and requests.Session.__init__ is original
    )
