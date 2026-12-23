"""Enter once in the main thread before importing the SDK."""

import os
import urllib.request
from contextlib import ExitStack, contextmanager
from unittest.mock import patch


@contextmanager
def network_isolation(mode):
    if mode == "env":
        yield
        return
    import requests

    original = requests.sessions.Session.__init__

    def direct(session, *args, **kwargs):
        original(session, *args, **kwargs)
        session.trust_env = False
        session.proxies = {}

    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {}))
        for key in list(os.environ):
            if key.lower().endswith("_proxy"):
                del os.environ[key]
        os.environ.update(NO_PROXY="*", no_proxy="*")
        stack.enter_context(patch.object(urllib.request, "getproxies", lambda: {}))
        stack.enter_context(patch.object(requests.sessions.Session, "__init__", direct))
        for mod in (requests.utils, requests.sessions):
            stack.enter_context(
                patch.object(mod, "get_environ_proxies", lambda *a, **k: {})
            )
        stack.enter_context(patch.object(requests.utils, "getproxies", lambda: {}))
        yield
