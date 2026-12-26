from types import SimpleNamespace

import pytest
from conftest import HTTP, REPO, TOKEN
from modelscope_hub.api import HubApi
from modelscope_hub.errors import AuthenticationError

from ms_relay.config import SITES, Config
from ms_relay.hub import Hub
from ms_relay.standalone_entry import arguments


def test_priority(monkeypatch, tmp_path):
    home = tmp_path / ".config" / "ms-relay"
    home.mkdir(parents=True)
    cfg = home / "config.toml"
    file = home / "token.txt"
    file.write_text("fallback")
    (home / "alt").write_text("alternate")
    cfg.write_text('token_file="alt"\ntoken="inline"\nnetwork="env"')

    def load(*args):
        return Config.load(arguments(["doctor", *map(str, args)]))

    assert load("--token-file", file).token == "fallback"
    assert load().token == TOKEN
    monkeypatch.delenv("MODELSCOPE_API_TOKEN")
    assert load().token == "alternate" and load().network == "env"
    cfg.write_text('token="inline"')
    assert load().token == "inline"
    cfg.unlink()
    assert load().token == "fallback"


@pytest.mark.parametrize(
    "err,rc,count",
    [
        (HTTP(400, "Token rejected"), 0, 2),
        (HTTP(401), 0, 2),
        (HTTP(403), 3, 1),
        (HTTP(400, "quota"), 4, 1),
        (HTTP(503), 6, 1),
        (TimeoutError(), 6, 1),
        (HTTP(429), 6, 1),
        (AuthenticationError("Token rejected"), 3, 1),
        (AuthenticationError("HTTP 401 in text only"), 3, 1),
    ],
)
def test_site(cli, store, monkeypatch, err, rc, count):
    calls = []

    def factory(*, token, endpoint):
        assert token == TOKEN
        calls.append(endpoint)
        return store.api

    monkeypatch.setattr("modelscope_hub.api.HubApi", factory)
    store.api.whoami.side_effect = [err, SimpleNamespace(username="me")]
    data = cli("doctor", rc=rc)
    assert calls == list(SITES.values())[:count]
    if not rc:
        assert data["site"] == "ai" and data["proxy_bypassed"]
    store.api.login.assert_not_called()


def test_rejected(cli, store):
    store.api.whoami.side_effect = HTTP(401)
    cli("doctor", rc=3)
    assert store.api.whoami.call_count == 2


@pytest.mark.parametrize(
    "repo,vis", [(REPO, 5), ("mallory/ms-relay-demo", 1), (REPO, None)]
)
def test_visibility(cli, store, src, repo, vis):
    store.api.get_repo.side_effect = lambda **kw: SimpleNamespace(
        repo_id=repo, visibility=vis
    )
    cli("push", src, "--transfer-id", "demo", rc=8)
    store.api.create_repo.assert_called_once_with(
        repo_id=REPO, repo_type="dataset", visibility="private", exist_ok=False
    )
    store.api.upload_file.assert_not_called()


def test_real_sdk_never_recreates(monkeypatch):
    api = HubApi(endpoint=SITES["cn"], token=TOKEN)
    h = Hub(api, "cn", "alice")
    monkeypatch.setattr(
        api,
        "get_repo",
        lambda **kw: SimpleNamespace(repo_id=REPO, visibility="private"),
    )
    attempts = []
    monkeypatch.setattr(api, "create_repo", lambda *a, **kw: attempts.append((a, kw)))
    from modelscope_hub.errors import NotExistError

    def missing(*a, **kw):
        raise NotExistError("missing", status_code=404)

    monkeypatch.setattr(api.legacy, "_request", missing)
    with pytest.raises(NotExistError):
        h.upload(REPO, "manifest.json", b"{}", "private")
    assert not attempts


def test_real_pagination(monkeypatch):
    api = HubApi(endpoint=SITES["ai"], token=TOKEN)
    pages = []

    def page(url, params, **kw):
        n = params["PageNumber"]
        pages.append(n)
        return [
            {"Path": str(i), "Size": 1} for i in range((n - 1) * 200, min(n * 200, 201))
        ]

    monkeypatch.setattr(api.legacy, "_request_repo_tree", page)
    monkeypatch.setattr(api.legacy, "_json_data", lambda x: x)
    assert len(Hub(api, "ai", "alice").files(REPO)) == 201
    assert pages == [1, 2]


def test_cross_site(cli, store, pushed, tmp_path):
    for cmd in ("clean", "status", "pull"):
        cli(cmd, REPO, *([tmp_path] if cmd == "pull" else []), "--endpoint", "ai", rc=8)
    store.api.delete_repo.assert_not_called()


def test_real_creation_and_visibility(monkeypatch):
    api = HubApi(endpoint=SITES["cn"], token=TOKEN)
    requests = []

    def create(repo_type, body):
        requests.append((repo_type, body))
        return {}

    monkeypatch.setattr(api.legacy, "create_repo", create)
    monkeypatch.setattr(
        api.openapi,
        "get_dataset",
        lambda *a: {"id": REPO, "private": True, "visibility": "private"},
    )
    Hub(api, "cn", "alice").prepare(REPO, "private")
    assert requests[0][0] == "dataset"
    assert requests[0][1]["Visibility"] == 1


def test_logging_redaction(cli, store, caplog):
    import logging
    from urllib.parse import quote

    def whoami():
        logging.getLogger(__name__).warning("%s %s", TOKEN, quote(TOKEN, safe=""))
        raise HTTP(401, TOKEN)

    store.api.whoami.side_effect = whoami
    cli("doctor", "-v", rc=3)
    assert TOKEN not in caplog.text and quote(TOKEN, safe="") not in caplog.text


def test_config_env_priority(tmp_path, monkeypatch):
    cfg = tmp_path / "test.toml"
    cfg.write_text('endpoint="ai"\nnetwork="env"')

    def load(*extra):
        return Config.load(arguments(["doctor", "--config", str(cfg), *extra]))

    assert load().endpoint == "ai" and load().network == "env"
    monkeypatch.setenv("MS_RELAY_NETWORK", "direct")
    monkeypatch.setenv("MS_RELAY_ENDPOINT", "cn")
    assert load().endpoint == "cn" and load().network == "direct"
    assert load("--endpoint", "ai").endpoint == "ai"
