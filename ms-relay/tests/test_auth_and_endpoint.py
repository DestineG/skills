import json
from types import SimpleNamespace

import pytest
from conftest import HTTP, REPO, TOKEN, TOKEN_AI, TOKENS, assert_no_tokens
from modelscope_hub.errors import AuthenticationError

from ms_relay.config import SITES, Config, ResolvedSite
from ms_relay.hub import Hub
from ms_relay.standalone_entry import arguments


@pytest.mark.parametrize("site", ["cn", "ai"])
def test_priority(monkeypatch, tmp_path, site):
    home = tmp_path / ".config" / "ms-relay"
    home.mkdir(parents=True)
    cfg = home / "config.toml"
    file = tmp_path / "explicit"
    file.write_text("selected")
    (home / "alt").write_text("alternate")
    cfg.write_text(
        f'network="env"\n[sites.{site}]\ntoken_file="alt"\ntoken="inline"\n'
        f'default_repo="alice/{site}"'
    )
    env = f"MODELSCOPE_API_TOKEN_{site.upper()}"
    monkeypatch.setenv(env, TOKENS[site])

    def load(*args):
        return Config.load(arguments(["doctor", *map(str, args)])).resolve(site)

    assert load("--token-file-" + site, file).token == "selected"
    assert load("--endpoint", site, "--token-file", file).token == "selected"
    assert load().token == TOKENS[site] and load().source == env
    assert load().default_repo == "alice/" + site
    monkeypatch.delenv(env)
    assert load().token == "alternate" and load().network == "env"
    cfg.write_text(f'[sites.{site}]\ntoken="inline"')
    assert load().token == "inline"


@pytest.mark.parametrize("site", ["cn", "ai"])
def test_only_bound_site(cli, store, monkeypatch, site):
    monkeypatch.delenv("MODELSCOPE_API_TOKEN_CN")
    source = "MODELSCOPE_API_TOKEN_" + site.upper()
    monkeypatch.setenv(source, TOKENS[site])
    result = cli("doctor", "--endpoint", "auto")
    assert result["site"] == site and result["endpoint"] == SITES[site]
    assert result["selection_reason"] == "single_site"
    assert result["network"] == "direct" and result["proxy_bypassed"]
    assert set(result["sites"]) == {site}
    details = result["sites"][site]
    assert details["ok"] and details["authenticated"]
    assert details["username"] == ("alice" if site == "cn" else "bob")
    assert details["token_source"] == source
    assert "token_preview" not in details and "token_preview" not in result
    assert store.calls == [(site, TOKENS[site])]
    store.apis[site].login.assert_not_called()


@pytest.mark.parametrize("site", ["cn", "ai"])
def test_explicit_only_uses_selected_token(cli, dual_store, site):
    result = cli("doctor", "--endpoint", site)
    assert result["site"] == site and result["selection_reason"] == "explicit"
    assert dual_store.calls == [(site, TOKENS[site])]
    dual_store.apis[site].whoami.side_effect = HTTP(401)
    cli("doctor", "--endpoint", site, rc=3)
    assert dual_store.calls == [(site, TOKENS[site])] * 2


@pytest.mark.parametrize("source,rc", [("env", 3), ("file", 2)])
def test_unbound_credential_requires_cli_endpoint(
    cli, store, monkeypatch, tmp_path, source, rc
):
    monkeypatch.delenv("MODELSCOPE_API_TOKEN_CN")
    monkeypatch.setenv("MS_RELAY_ENDPOINT", "ai")
    args = ["doctor"]
    if source == "env":
        monkeypatch.setenv("MODELSCOPE_API_TOKEN", TOKEN_AI)
    else:
        key = tmp_path / "generic-key"
        key.write_text(TOKEN_AI)
        args.extend(["--token-file", key])
    cli(*args, rc=rc)
    cli(*args, "--endpoint", "auto", rc=rc)
    assert not store.calls
    result = cli(*args, "--endpoint", "ai")
    assert result["site"] == "ai" and store.calls == [("ai", TOKEN_AI)]


def test_missing_site_does_not_borrow_other_credential(cli, store):
    cli("doctor", "--endpoint", "ai", rc=3)
    assert not store.calls


@pytest.mark.parametrize(
    "err,rc",
    [
        (HTTP(400, "Token rejected"), 3),
        (HTTP(401), 3),
        (HTTP(403), 3),
        (HTTP(400, "quota"), 4),
        (HTTP(503), 6),
        (TimeoutError(), 6),
        (HTTP(429), 6),
        (AuthenticationError("Token rejected"), 3),
        (AuthenticationError("HTTP 401 in text only"), 3),
    ],
)
def test_single_credential_never_tried_on_other_site(cli, store, err, rc):
    store.api.whoami.side_effect = err
    cli("doctor", rc=rc)
    assert store.calls == [("cn", TOKEN)]
    store.api.whoami.assert_called_once()
    store.apis["ai"].whoami.assert_not_called()
    store.api.login.assert_not_called()


@pytest.mark.parametrize("failed,healthy", [("cn", "ai"), ("ai", "cn")])
@pytest.mark.parametrize("err", [HTTP(401), TimeoutError()])
def test_fallback_only_with_independent_credentials(
    cli, dual_store, failed, healthy, err
):
    dual_store.apis[failed].whoami.side_effect = err
    data = cli("doctor", "--endpoint", "auto")
    assert data["site"] == healthy and data["endpoint"] == SITES[healthy]
    assert data["selection_reason"] == "fallback_only_healthy"
    assert set(data["sites"]) == {"cn", "ai"}
    bad = data["sites"][failed]
    good = data["sites"][healthy]
    assert not bad["ok"] and not bad["authenticated"] and bad["error"]
    assert good["ok"] and good["authenticated"] and good["rtt_ms"] >= 0
    assert good["username"] == ("alice" if healthy == "cn" else "bob")
    assert sorted(dual_store.calls) == sorted(TOKENS.items())
    for site, api in dual_store.apis.items():
        assert (
            data["sites"][site]["token_source"]
            == "MODELSCOPE_API_TOKEN_" + site.upper()
        )
        api.whoami.assert_called_once()
        api.login.assert_not_called()


@pytest.mark.parametrize("err,rc", [(HTTP(401), 3), (TimeoutError(), 6)])
def test_neither_site_available(cli, dual_store, err, rc):
    for api in dual_store.apis.values():
        api.whoami.side_effect = err
    cli("doctor", rc=rc)
    assert sorted(dual_store.calls) == sorted(TOKENS.items())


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
    h = Hub(ResolvedSite("cn", TOKEN, "direct"), 60)
    api = h.api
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
    h = Hub(ResolvedSite("ai", TOKEN_AI, "direct"), 60)
    api = h.api
    pages = []

    def page(url, params, **kw):
        n = params["PageNumber"]
        pages.append(n)
        assert params["PageSize"] == 200
        files = [
            {"Path": str(i), "Size": 1} for i in range((n - 1) * 200, min(n * 200, 201))
        ]
        body = {"Success": True, "Code": 200, "Data": {"Files": files}}
        return SimpleNamespace(
            status_code=200, headers={}, content=json.dumps(body).encode()
        )

    monkeypatch.setattr(api.legacy, "_request_repo_tree", page)
    assert len(h.files(REPO)) == 201
    assert pages == [1, 2]


def test_cross_site(cli, store, pushed, tmp_path, monkeypatch):
    # A valid CN manifest copied to the same repo name on AI must not be trusted.
    monkeypatch.setenv("MODELSCOPE_API_TOKEN_AI", TOKEN_AI)
    store.repos["ai", REPO] = store.data.copy()
    store.calls.clear()
    for cmd in ("clean", "status", "pull"):
        cli(cmd, REPO, *([tmp_path] if cmd == "pull" else []), "--endpoint", "ai", rc=8)
    assert store.calls == [("ai", TOKEN_AI)] * 3
    for api in store.apis.values():
        api.delete_repo.assert_not_called()
        api.delete_files.assert_not_called()


def test_real_creation_and_visibility(monkeypatch):
    h = Hub(ResolvedSite("cn", TOKEN, "direct"), 60)
    api = h.api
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
    h.prepare(REPO, "private")
    assert requests[0][0] == "dataset"
    assert requests[0][1]["Visibility"] == 1


def test_logging_redaction(cli, dual_store, caplog):
    import logging
    from urllib.parse import quote

    def whoami():
        for token in TOKENS.values():
            logging.getLogger(__name__).warning("%s %s", token, quote(token, safe=""))
        raise HTTP(401, TOKEN_AI)

    dual_store.api.whoami.side_effect = whoami
    cli("doctor", "--endpoint", "cn", "-v", rc=3)
    assert "[REDACTED]" in caplog.text
    assert_no_tokens(caplog.text)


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
