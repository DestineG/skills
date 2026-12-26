"""Enter once in the main thread before importing the SDK."""

import os
import urllib.request
from contextlib import contextmanager


@contextmanager
def network_isolation(mode):
    if mode == "env":
        yield
        return
    import requests

    original_init = requests.sessions.Session.__init__

    def direct(session, *args, **kwargs):
        original_init(session, *args, **kwargs)
        session.trust_env = False
        session.proxies = {}

    def no_proxies(*args, **kwargs):
        return {}

    def proxy_keys():
        return [key for key in os.environ if key.lower().endswith("_proxy")]

    saved_env = {key: os.environ[key] for key in proxy_keys()}
    saved_attrs = []

    def replace(obj, name, value):
        saved_attrs.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    try:
        for key in saved_env:
            del os.environ[key]
        os.environ.update(NO_PROXY="*", no_proxy="*")
        replace(urllib.request, "getproxies", no_proxies)
        replace(requests.utils, "getproxies", no_proxies)
        replace(requests.sessions.Session, "__init__", direct)
        for mod in (requests.utils, requests.sessions):
            replace(mod, "get_environ_proxies", no_proxies)
        yield
    finally:
        for obj, name, value in reversed(saved_attrs):
            setattr(obj, name, value)
        for key in proxy_keys():
            del os.environ[key]
        os.environ.update(saved_env)
