"""Local receipt validation, durable selection and strict resume semantics."""

import json

import pytest
from conftest import HTTP, TOKEN, TOKEN_AI, assert_no_tokens

from ms_relay.config import SITES
from ms_relay.manifest import Receipt, location
from ms_relay.standalone_entry import arguments, main


@pytest.fixture
def ai_receipt(cli, dual_store, tmp_path, src):
    path = tmp_path / "final.json"
    cli(
        "push",
        src,
        "--endpoint",
        "ai",
        "--transfer-id",
        "demo",
        "--repo",
        "bob/shared",
        "--receipt-out",
        path,
    )
    dual_store.calls.clear()
    return path


@pytest.mark.parametrize("cmd", ["pull", "clean", "status", "push"])
def test_receipt_beats_defaults_and_never_borrows(
    cli, dual_store, ai_receipt, tmp_path, src, monkeypatch, cmd
):
    cfg = tmp_path / "config.toml"
    cfg.write_text('endpoint="cn"\n[sites.ai]\ndefault_repo="wrong/repo"')
    args = [cmd]
    if cmd == "push":
        args += [src, "--resume-from"]
    else:
        if cmd == "pull":
            args.append(tmp_path / "out")
        args.append("--from-receipt")
    args += [ai_receipt, "--config", cfg]
    cli(*args, "--endpoint", "cn", rc=8)
    cli(*args, "--transfer-id", "other", rc=8)
    monkeypatch.delenv("MODELSCOPE_API_TOKEN_AI")
    assert "ai" in cli(*args, rc=3)["message"]
    assert not dual_store.calls
    monkeypatch.setenv("MODELSCOPE_API_TOKEN_AI", TOKEN_AI)
    data = cli(*args)
    assert data["site"] == "ai" and data["repo_id"] == "bob/shared"
    assert dual_store.calls == [("ai", TOKEN_AI)]


@pytest.mark.parametrize(
    "key,value,rc",
    [
        ("site", "other", 8),
        ("site", ["ai"], 8),
        ("endpoint", SITES["cn"], 8),
        ("endpoint", SITES["ai"] + ".invalid", 8),
        ("transfer_id", "bad", 8),
        ("repo_id", "../other", 8),
        ("repo_mode", "ephemeral", 8),
        ("remote_prefix", "relays/other/", 8),
        ("schema_version", True, 7),
        ("manifest_path", "foreign.json", 8),
        ("manifest_sha256", "0", 8),
        ("state", "in_progress", 8),
    ],
)
def test_malformed_receipt_never_connects(
    cli, dual_store, ai_receipt, src, key, value, rc
):
    r = json.loads(ai_receipt.read_bytes())
    r[key] = value
    ai_receipt.write_text(json.dumps(r))
    cli("clean", "--from-receipt", ai_receipt, "--yes", rc=rc)
    cli("push", src, "--resume-from", ai_receipt, rc=rc)
    assert not dual_store.calls


def test_strict_resume_checks_receipt_digest(cli, dual_store, ai_receipt, src):
    r = json.loads(ai_receipt.read_bytes())
    r["manifest_sha256"] = "0" * 64
    ai_receipt.write_text(json.dumps(r))
    before = ai_receipt.read_bytes()
    api = dual_store.apis["ai"]
    api.reset_mock()
    cli("push", src, "--resume-from", ai_receipt, "--receipt-out", ai_receipt, rc=8)
    assert ai_receipt.read_bytes() == before
    api.create_repo.assert_not_called()
    api.upload_file.assert_not_called()


@pytest.mark.parametrize(
    "flags",
    [
        ["--transfer-id", "demo"],
        ["--resume"],
        ["--resume", "--transfer-id", "demo"],
        ["--consume"],
        ["--consume", "--no-resume"],
    ],
)
def test_dual_auto_ambiguous_resume_and_consume_are_local(cli, dual_store, src, flags):
    err = cli("push", src, *flags, rc=2)
    assert ("--receipt-out" if "--consume" in flags else "--resume-from") in err[
        "message"
    ]
    assert not dual_store.calls and (src / "a").is_file()


def test_explicit_and_generated_ids(cli, dual_store, src):
    assert not arguments(["push", str(src)]).transfer_id_explicit
    assert arguments(["push", str(src), "--transfer-id", "demo"]).transfer_id_explicit
    cli("push", src, "--consume", "--receipt-out", src / "bad", rc=8)
    assert not dual_store.calls
    args = ["push", src, "--transfer-id", "demo", "--no-resume"]
    dual_store.apis["ai"].whoami.side_effect = HTTP(429)
    assert cli(*args)["transfer_id"] == "demo"
    cli(*args, rc=8)


@pytest.mark.parametrize("repo", [None, "alice/shared"])
def test_write_ahead_locator_before_first_mutation(
    cli, dual_store, src, tmp_path, repo, capsys
):
    path = tmp_path / "in-progress.json"
    args = ["push", str(src), "--receipt-out", str(path), "--consume"]
    if repo:
        args += ["--repo", repo]
    api = dual_store.api
    dual_store.apis["ai"].whoami.side_effect = TimeoutError(TOKEN_AI)
    seen = []

    def inspect(**kwargs):
        loc = json.loads(path.read_bytes())
        expected = location("cn", kwargs["repo_id"], loc["transfer_id"], bool(repo))
        assert loc == dict(expected, state="in_progress")
        seen.append(loc)

    api.create_repo.side_effect = inspect
    upload = api.upload_file.side_effect

    def interrupt(**kwargs):
        if kwargs["path_in_repo"].endswith("000001.part"):
            raise KeyboardInterrupt
        upload(**kwargs)

    api.upload_file.side_effect = interrupt
    assert main([*args, "--json"]) == 1
    out, err = capsys.readouterr()
    assert_no_tokens(out + err)
    (partial,) = seen
    recovery = json.loads(out)["data"]
    assert partial == json.loads(path.read_bytes())
    assert not (src / "a").exists() and (src / "manifest.json").exists()
    assert all(recovery[k] == v for k, v in partial.items() if k != "state")
    for value in ("--endpoint cn", partial["repo_id"], partial["transfer_id"]):
        assert value in recovery["resume_hint"]
    dual_store.calls.clear()
    cli("status", "--from-receipt", path, rc=8)
    resume = ["push", src, "--consume", "--receipt-out", path, "--resume-from", path]
    for flags, rc in [
        (["--no-resume"], 2),
        (["--endpoint", "ai"], 8),
        (["--repo", "other/repo"], 8),
        (["--namespace", "other"], 8),
        (["--transfer-id", "conflict"], 8),
    ]:
        cli(*resume, *flags, rc=rc)
    assert dual_store.calls == []
    api.upload_file.side_effect = upload
    dual_store.apis["ai"].whoami.side_effect = None
    api.whoami.side_effect = HTTP(503)
    cli(*resume, rc=6)
    assert dual_store.calls == [("cn", TOKEN)]
    assert partial == json.loads(path.read_bytes())
    api.whoami.side_effect = None
    data = cli(*resume)
    assert dual_store.calls == [("cn", TOKEN)] * 2
    assert data["site"] == "cn" and data["repo_id"] == partial["repo_id"]
    assert not list(src.iterdir())
    final = json.loads(path.read_bytes())
    assert set(final) == set(Receipt.__annotations__) and final["schema_version"] == 1
    assert cli(*resume)["manifest_sha256"] == final["manifest_sha256"]
    api.create_repo.assert_called_once()


@pytest.mark.parametrize("locator", [True, False])
def test_missing_original_manifest_never_creates(
    cli, dual_store, tmp_path, src, locator
):
    path = tmp_path / "locator"
    args = ["push", src, "--resume", "--receipt-out", path]
    if locator:
        path.write_text(
            json.dumps(
                dict(
                    location("ai", "bob/ms-relay-demo", "demo", False),
                    state="in_progress",
                )
            )
        )
        args += ["--resume-from", path]
    else:
        args += ["--endpoint", "ai", "--transfer-id", "demo"]
    cli(*args, rc=5)
    assert path.exists() == locator
    assert dual_store.calls == [("ai", TOKEN_AI)]
    dual_store.apis["ai"].create_repo.assert_not_called()
    dual_store.apis["ai"].upload_file.assert_not_called()
    assert not dual_store.repos


def test_locator_publication_failure_prevents_remote_mutation(
    cli, store, src, tmp_path, monkeypatch
):
    dest = tmp_path / "locator.json"
    dest.write_text("old")

    def fail(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr("ms_relay.guardrails.os.replace", fail)
    cli("push", src, "--receipt-out", dest, rc=8)
    store.api.create_repo.assert_not_called()
    store.api.upload_file.assert_not_called()
    assert dest.read_text() == "old"
