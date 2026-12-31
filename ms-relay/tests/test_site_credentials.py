from types import SimpleNamespace
from urllib.parse import quote, quote_plus

import pytest
from conftest import TOKEN, TOKEN_AI

from ms_relay.config import MIB, Config
from ms_relay.errors import RelayError, SecretRedactor
from ms_relay.guardrails import scan
from ms_relay.manifest import digest


def load(*, config=None, endpoint=None, cmd="doctor", token_file=None, **extra):
    return Config.load(
        SimpleNamespace(
            config=config,
            endpoint=endpoint,
            network=None,
            cmd=cmd,
            token_file=token_file,
            **extra,
        )
    )


@pytest.mark.parametrize(
    "text",
    [
        "token" + ' = "unexpected"',
        'token_file = "unexpected"',
        'default_repo = "user/shared"',
        'unexpected = "value"',
        'endpoint = "https://www.modelscope.cn"',
        'network = ["env"]',
        'sites = "ai"',
        "[sites.unexpected]",
        '[sites]\ncn = "unexpected"',
        '[sites.cn]\nnetwork = "env"',
        "[sites.ai]\ntoken_file = 42",
        "[sites.cn]\ntoken = false",
        "[sites.ai]\ndefault_repo = {}",
        '[sites.ai]\ntoken = "unexpected"\ntoken = "duplicate"',
    ],
)
def test_strict_toml_even_for_inactive_settings(tmp_path, text):
    cfg = tmp_path / "settings.toml"
    cfg.write_text(text, encoding="utf8")
    with pytest.raises(RelayError) as exc:
        load(config=cfg, endpoint="cn")
    assert exc.value.exit_code == 2
    assert "unexpected" not in str(exc.value)


@pytest.mark.parametrize("endpoint", [None, "auto"])
@pytest.mark.parametrize("source", ["file", "env"])
def test_legacy_needs_cli_site(tmp_path, monkeypatch, endpoint, source):
    cfg = tmp_path / "settings.toml"
    cfg.write_text('endpoint = "cn"')
    monkeypatch.setenv("MS_RELAY_ENDPOINT", "ai")
    key = tmp_path / "generic"
    key.write_text(TOKEN)
    if source == "env":
        monkeypatch.setenv("MODELSCOPE_API_TOKEN", TOKEN)
    with pytest.raises(RelayError, match="--endpoint") as exc:
        load(
            config=cfg, endpoint=endpoint, token_file=key if source == "file" else None
        )
    assert exc.value.exit_code == (2 if source == "file" else 3)


def test_legacy_file_protected_without_authenticating(tmp_path, monkeypatch):
    monkeypatch.delenv("MODELSCOPE_API_TOKEN_CN")
    home = tmp_path / ".config" / "ms-relay"
    home.mkdir(parents=True)
    key = home / "token.txt"
    key.write_text(TOKEN)
    c = load(cmd="recipe")
    assert c.sites == {} and c.secret_values == {TOKEN}
    assert key in c.credential_paths
    with pytest.raises(RelayError) as exc:
        load(endpoint="cn").resolve("cn")
    assert exc.value.exit_code == 3


def test_default_files_and_generic_credential_bind_to_one_site(tmp_path, monkeypatch):
    home = tmp_path / ".config" / "ms-relay"
    home.mkdir(parents=True)
    monkeypatch.delenv("MODELSCOPE_API_TOKEN_CN")
    for site, value in (("cn", TOKEN), ("ai", TOKEN_AI)):
        (home / f"token_{site}.txt").write_bytes(
            b"\xef\xbb\xbf " + value.encode() + b"\r\n"
        )
    c = load()
    assert c.resolve("cn").token == TOKEN and c.resolve("ai").token == TOKEN_AI
    monkeypatch.setenv("MODELSCOPE_API_TOKEN", "legacy+value")
    c = load(endpoint="ai")
    assert c.resolve("cn").token == TOKEN
    assert c.resolve("ai").token == "legacy+value"
    monkeypatch.setenv("MODELSCOPE_API_TOKEN_AI", "site+value")
    assert load(endpoint="ai").resolve("ai").token == "site+value"


def test_discovery_includes_overridden_and_unselected_credentials(
    tmp_path, monkeypatch
):
    home = tmp_path / ".config" / "ms-relay"
    home.mkdir(parents=True)
    (home / "config.toml").write_text('endpoint = "ai"')
    custom = tmp_path / "profile"
    custom.mkdir()
    cfg = custom / "config.toml"
    cfg.write_text(
        '[sites.cn]\ntoken_file = "one"\ntoken = "inline+cn"\n'
        '[sites.ai]\ntoken_file = "two"\ntoken = "inline+ai"\n'
    )
    keys = {
        home / "token.txt": "legacy+key",
        home / "token_cn.txt": "default+cn",
        home / "token_ai.txt": "default+ai",
        custom / "one": "config+cn",
        custom / "two": "config+ai",
        tmp_path / "cn": "chosen+cn",
        tmp_path / "ai": "chosen+ai",
        tmp_path / "generic": "generic+file",
    }
    for path, value in keys.items():
        path.write_bytes(b"\xef\xbb\xbf " + value.encode() + b"\r\n")
    monkeypatch.setenv("MODELSCOPE_API_TOKEN_AI", TOKEN_AI)
    monkeypatch.setenv("MODELSCOPE_API_TOKEN", " generic+env ")
    c = load(
        endpoint="cn",
        config=cfg,
        token_file=tmp_path / "generic",
        token_file_cn=tmp_path / "cn",
        token_file_ai=tmp_path / "ai",
    )
    assert c.resolve("cn").token == "chosen+cn"
    assert c.resolve("ai").token == "chosen+ai"
    assert c.credential_paths == {*keys, cfg, home / "config.toml"}
    assert c.secret_values == {
        *keys.values(),
        TOKEN,
        TOKEN_AI,
        "generic+env",
        "inline+cn",
        "inline+ai",
    }
    assert {digest(p.read_bytes()) for p in c.credential_paths} <= c.token_hashes
    assert {digest(t.encode()) for t in c.secret_values} <= c.token_hashes
    description = repr((c, c.sites, c.resolve("cn"), c.resolve("ai")))
    assert all(t not in description for t in c.secret_values | c.token_hashes)
    assert str(tmp_path) not in description


def test_missing_explicit_file_cannot_fall_through_to_environment(tmp_path):
    c = load(token_file_cn=tmp_path / "missing")
    assert c.sites["cn"].source == "--token-file-cn"
    assert TOKEN in c.secret_values
    with pytest.raises(RelayError) as exc:
        c.resolve("cn")
    assert exc.value.exit_code == 3


@pytest.mark.parametrize("text", ["\u3000", "\ufeff\u00a0", "\t\u3000\r\n"])
def test_unicode_blank_file_is_protected_only_by_path(tmp_path, text):
    key = tmp_path / "key"
    raw = text.encode()
    key.write_bytes(raw)
    c = load(token_file_ai=key)
    assert key in c.credential_paths
    assert raw not in c.credential_bytes and digest(raw) not in c.token_hashes


@pytest.mark.parametrize(
    "raw", ["\ufeff\u00a0value\u3000".encode(), b"\xef", b"\xff\xfe"]
)
def test_nonblank_credential_bytes_are_protected_verbatim(tmp_path, raw):
    key = tmp_path / "key"
    key.write_bytes(raw)
    c = load(token_file_ai=key)
    assert raw in c.credential_bytes and digest(raw) in c.token_hashes


def test_cannot_push_if_overridden_file_cannot_be_inspected(tmp_path, src, store, cli):
    key = tmp_path / "key"
    key.write_bytes(b"\xff\xfe")
    cfg = tmp_path / "profile.toml"
    cfg.write_text('[sites.cn]\ntoken_file = "key"')
    cli("push", src, "--config", cfg, rc=3)
    assert not store.calls


def test_duplicate_rejected_even_when_overridden(tmp_path, dual_store, cli):
    cfg = tmp_path / "settings.toml"
    cfg.write_text(f'[sites.ai]\ntoken = " {TOKEN} "')
    cli("doctor", "--endpoint", "cn", "--config", cfg, rc=8)
    assert not dual_store.calls


def test_redact_each_encoding_and_shared_prefix():
    values = [TOKEN, TOKEN + "-extended", "second +/key"]
    redactor = SecretRedactor(iter(values))
    for value in values:
        for form in (value, quote(value), quote(value, safe=""), quote_plus(value)):
            assert (
                redactor.scrub("prefix " + form + " suffix")
                == "prefix [REDACTED] suffix"
            )
            with pytest.raises(RelayError):
                redactor.check({"files": [{form: "value"}]})
    assert SecretRedactor(TOKEN).scrub(TOKEN) == "[REDACTED]"


@pytest.mark.parametrize("mode,size", [("raw", "1MiB"), ("pack", "3MiB")])
@pytest.mark.parametrize("encoded", [False, True])
def test_other_site_secret_spans_read_or_slice_boundary(
    cli, src, dual_store, mode, size, encoded
):
    value = quote(TOKEN_AI, safe="") if encoded else TOKEN_AI
    data = b"\xff" * (MIB - 4) + value.encode() + b"\x00"
    path = src / "image"
    path.write_bytes(data)
    cli(
        "push",
        src,
        "--endpoint",
        "cn",
        "--mode",
        mode,
        "--part-size",
        size,
        "--consume",
        rc=8,
    )
    assert not dual_store.calls
    assert path.read_bytes() == data


@pytest.mark.parametrize(
    "kind", ["hardlink", "raw", "stripped", "embedded", "filename"]
)
def test_shadowed_file_guard(tmp_path, src, kind):
    key = tmp_path / "key"
    value = "shadowed+secret"
    key.write_bytes(b"\xef\xbb\xbf " + value.encode() + b"\r\n")
    cfg = tmp_path / "profile.toml"
    cfg.write_text('[sites.cn]\ntoken_file = "key"')
    c = load(config=cfg)
    assert c.resolve("cn").token == TOKEN
    target = src / "payload"
    if kind == "hardlink":
        target.hardlink_to(key)
    elif kind == "raw":
        target.write_bytes(key.read_bytes())
    elif kind == "stripped":
        target.write_text(value)
    elif kind == "embedded":
        target.write_text("prefix " + quote_plus(value) + " suffix")
    else:
        (src / value).touch()
    with pytest.raises(RelayError) as exc:
        scan(src, False, c.credential_paths, MIB, c.token_hashes, c.secret_values)
    assert exc.value.exit_code == 8
    assert value not in str(exc.value)


@pytest.mark.parametrize(
    "case", ["original", "hardlink", "copy", "note", "encoded", "receipt"]
)
def test_inactive_site_file_cannot_be_published(cli, store, src, tmp_path, case):
    parent = src if case == "original" else tmp_path
    key = parent / "private"
    raw = b"\xef\xbb\xbf" + TOKEN_AI.encode() + b"\r\n"
    key.write_bytes(raw)
    flags = []
    if case == "hardlink":
        (src / "other").hardlink_to(key)
    elif case == "copy":
        (src / "copy").write_bytes(raw)
    elif case in ("note", "encoded"):
        flags = ["--note", quote_plus(TOKEN_AI) if case == "encoded" else TOKEN_AI]
    elif case == "receipt":
        flags = ["--receipt-out", key]
    cli("push", src, "--endpoint", "cn", "--token-file-ai", key, *flags, rc=8)
    assert not store.calls and key.read_bytes() == raw


def test_recipe_blocks_inactive_secret_before_write(cli, dual_store, tmp_path):
    output = tmp_path / "recipe.json"
    cli(
        "recipe",
        "drive-to-ms",
        "--token-uri-cn",
        "store://private/cn",
        "--input-root",
        "store://data/images",
        "--push-needs",
        quote_plus(TOKEN_AI),
        "--endpoint",
        "cn",
        "--out",
        output,
        rc=8,
    )
    assert not output.exists() and not dual_store.calls


@pytest.mark.parametrize(
    "option", ["--token-file", "--token-file-ai", "--token-file-cn", "--config"]
)
def test_repeated_credential_path_does_not_silently_drop_first(cli, store, src, option):
    cli(
        option, src / "hidden", "push", src, option + "=other", "--endpoint", "cn", rc=2
    )
    assert not store.calls


def test_other_site_credential_output_protected(cli, pushed, tmp_path):
    key = tmp_path / "a"
    key.write_text(TOKEN_AI)
    common = ["--endpoint", "cn", "--token-file-ai", key]
    cli("pull", pushed["repo_id"], tmp_path, "--overwrite", *common, rc=8)
    cli(
        "recipe",
        "drive-to-ms",
        "--token-uri",
        "store://private/cn",
        "--input-root",
        "store://data/images",
        "--out",
        key,
        *common,
        rc=8,
    )
    assert key.read_text() == TOKEN_AI
