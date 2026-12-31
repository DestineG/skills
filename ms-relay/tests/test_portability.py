import errno
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from conftest import HTTP, REPO, TOKEN
from modelscope_hub.errors import APIError, PermissionDeniedError

from ms_relay.config import ResolvedSite
from ms_relay.errors import RelayError, SecretRedactor, classify_error, forbidden
from ms_relay.guardrails import atomic_output, checked
from ms_relay.hub import Hub
from ms_relay.manifest import digest
from ms_relay.standalone_entry import main


@pytest.mark.parametrize(
    "tid",
    [
        "lpt1",
        "com1",
        "com9.xyz",
        "con.txt",
        "con.1",
        "nul.zz",
        "aux.dat",
        "prn.0",
        "demo.",
        "demo ",
    ],
)
def test_bad_push_id(cli, store, src, tid):
    cli("push", src, "--consume", "--transfer-id", tid, rc=2)
    store.api.whoami.assert_not_called()
    assert (src / "a").exists()


@pytest.mark.parametrize("tid", ["lpt1", "con.txt", "demo."])
def test_pull_legacy(cli, store, pushed, tmp_path, tid):
    repo = "alice/ms-relay-" + tid
    store.alter(dict(store.manifest, transfer_id=tid, repo_id=repo))
    store.repos["cn", repo] = store.repos.pop(("cn", REPO))
    target = tmp_path / "out"
    cli("pull", repo, target, "--keep-staging")
    assert (target / "a").read_bytes() == b"alpha"
    assert (
        target / ".ms-relay-staging" / ("staging-" + digest(tid.encode())[:16])
    ).is_dir()


def test_mount_311(cli, store, src, monkeypatch):
    def unsupported(self):
        raise NotImplementedError

    monkeypatch.setattr(Path, "is_mount", unsupported)
    monkeypatch.setattr(os.path, "ismount", lambda p: p == src)
    cli("push", src, "--consume", rc=8)
    monkeypatch.setattr(os.path, "ismount", lambda p: False)
    cli("push", src, "--consume")
    assert not list(src.iterdir())


def link_dir(link, target):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_ancestor_is_legal_inside_links_are_not(cli, src, store, tmp_path):
    actual = tmp_path / "real"
    actual.mkdir()
    src = src.rename(actual / "source")
    alias = tmp_path / "alias"
    link_dir(alias, actual)
    link_dir(actual / "inside", src)
    cli("push", alias / "inside", "--consume", rc=8)
    cli(
        "push",
        alias / "source",
        "--consume",
        "--transfer-id",
        "demo",
        "--receipt-out",
        alias / "r.json",
        "--tmp-dir",
        alias / "parts",
    )
    assert (actual / "r.json").is_file() and not list(src.iterdir())
    cli("pull", REPO, alias / "out", "--tmp-dir", alias / "parts")
    assert (actual / "out/a").is_file()
    with pytest.raises(RelayError):
        checked(actual / "inside/a", root=actual)
    with pytest.raises(RelayError):
        checked(actual / "../other", root=actual)


def test_real_nested_link(cli, src, tmp_path, store):
    folder = tmp_path / "other"
    folder.mkdir()
    (folder / "f").touch()
    link_dir(src / "escape", folder)
    cli("push", src, "--consume", rc=8)
    assert (folder / "f").exists()
    store.api.whoami.assert_not_called()


def test_sdk_temp_under_linked_ancestor(store, tmp_path):
    target = tmp_path / "real"
    (target / "tmp").mkdir(parents=True)
    alias = tmp_path / "alias"
    link_dir(alias, target)
    store.data["manifest.json"] = b"{}"
    h = Hub(ResolvedSite("cn", TOKEN, "direct"), 60)
    file = h.download(REPO, "manifest.json", alias / "tmp")
    assert file == target / "tmp/payload" and file.read_bytes() == b"{}"


@pytest.mark.parametrize("fallback", [False, True])
def test_publish_race(tmp_path, monkeypatch, fallback):
    target = tmp_path / "new"
    link = os.link

    def race(src, dst):
        target.write_bytes(b"winner")
        if fallback:
            raise OSError(errno.ENOTSUP, "unsupported")
        link(src, dst)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(RelayError) as e, atomic_output(target, False) as temp:
        temp.write_bytes(b"loser")
    assert e.value.exit_code == 8 and target.read_bytes() == b"winner"
    assert list(tmp_path.iterdir()) == [target]


def test_readonly_overwrite(tmp_path, cli, pushed):
    target = tmp_path / "a"
    target.write_bytes(b"old")
    target.chmod(0o444)
    cli("pull", REPO, tmp_path, "--overwrite")
    assert target.read_bytes() == b"alpha"


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only attribute")
def test_readonly_hardlink_overwrite(tmp_path, cli, pushed):
    dest = tmp_path / "dest"
    dest.mkdir()
    external = tmp_path / "external"
    external.write_bytes(b"keep")
    target = dest / "a"
    target.hardlink_to(external)
    external.chmod(stat.S_IREAD)
    try:
        cli("pull", REPO, dest, "--overwrite", rc=8)
        assert target.samefile(external) and external.read_bytes() == b"keep"
        assert not external.stat().st_mode & stat.S_IWRITE
    finally:
        external.chmod(stat.S_IWRITE)


def test_final_hash_before_unreadable_mode(cli, store, pushed, tmp_path, monkeypatch):
    from ms_relay import transfer

    m = store.manifest
    m["files"][0]["mode"] = 0o200
    store.alter(m)
    checked_mode = []
    original = transfer.matches

    def matches(p, f):
        if p.name == "a" and p.exists():
            checked_mode.append(p.stat().st_mode & stat.S_IRUSR)
        return original(p, f)

    monkeypatch.setattr(transfer, "matches", matches)
    # Emulate POSIX mode publication without replacing the native lock backend.
    monkeypatch.setattr(transfer, "os", SimpleNamespace(name="posix", path=os.path))
    # Windows already makes files owner-readable, so the native packer is sufficient.
    cli("pull", REPO, tmp_path / "out")
    assert checked_mode == [stat.S_IRUSR]
    if os.name != "nt":
        assert stat.S_IMODE((tmp_path / "out/a").stat().st_mode) == 0o200


@pytest.mark.parametrize(
    "name",
    [
        "ms_coco_2017.jpg",
        "ms-marco-dev.tsv",
        "ms_000001.jpg",
        "ms_researcher",
        "ckpt_token" + "=512.pt",
    ],
)
def test_safe_names(cli, src, store, name):
    (src / name).touch()
    cli("push", src, "--namespace", "ms_researcher")
    assert name in {f["relpath"] for f in store.manifest["files"]}


@pytest.mark.parametrize(
    "value",
    [
        "ms-12345678-abcd-1234-5678-0123456789ab",
        "Bearer abc",
        "ftp://foo:bar@host",
        "ghp_" + "x" * 30,
        "sk-" + "a" * 28,
        quote(TOKEN),
        quote(TOKEN, safe=""),
    ],
)
def test_redaction(value):
    redactor = SecretRedactor(TOKEN)
    assert value not in redactor.scrub(value)
    with pytest.raises(RelayError):
        redactor.check("file " + value)


@pytest.mark.parametrize("raw", [True, False])
def test_credential_copy(cli, src, tmp_path, store, raw):
    key = tmp_path / "key"
    key.write_bytes(b"\xef\xbb\xbf " + TOKEN.encode() + b"\r\n")
    (src / "image").write_bytes(key.read_bytes() if raw else TOKEN.encode())
    cli("push", src, "--token-file", key, "--endpoint", "cn", "--consume", rc=8)
    store.api.whoami.assert_not_called()
    assert (src / "image").exists()


@pytest.mark.parametrize(
    "kind",
    [
        "StorageError",
        "FileDownloadError",
        "ChunkedEncodingError",
        "ContentDecodingError",
    ],
)
def test_transient_retried(cli, src, store, kind):
    err = type(kind, (Exception,), {})()
    assert classify_error(err).retryable and classify_error(err).exit_code == 6

    def first(**kw):
        store.api.upload_file.side_effect = store.upload
        raise err

    store.api.upload_file.side_effect = first
    cli("push", src, "--retries", 1)
    assert store.manifest["state"] == "complete"


def test_error_mapping():
    err = type("QuotaExceededError", (HTTP,), {})(403)
    assert not forbidden(err) and classify_error(err).exit_code == 4
    assert classify_error(BrokenPipeError()).exit_code == 7


@pytest.mark.parametrize("field", ["code", "error_code"])
def test_quota_requires_structured_code(field):
    err = HTTP(503, "QuotaLimitExceed")
    err.response_body = {"message": "StorageQuotaExceeded"}
    setattr(err, field, "NotAQuotaLimitExceed")
    assert classify_error(err).exit_code == 6
    setattr(err, field, "QuotaLimitExceed")
    assert classify_error(err).exit_code == 4


@pytest.mark.parametrize(
    "msg,body,reject",
    [
        ("invalid pageToken", None, False),
        ("token count", None, False),
        ("InvalidAuthentication", None, False),
        ("10010103009", None, False),
        ("", {"code": "InvalidAuthentication"}, True),
        ("", {"Code": 10010103009}, True),
    ],
)
def test_auth_exact(cli, store, msg, body, reject):
    err = APIError(msg, status_code=400, response_body=body)
    store.api.whoami.side_effect = err
    cli("doctor", rc=3 if reject else 4)
    store.api.whoami.assert_called_once()
    assert store.calls == [("cn", TOKEN)]


@pytest.mark.parametrize("code", ["10010103009", "InvalidAuthentication"])
def test_auth_code_in_url(cli, store, code):
    url = f"https://modelscope.cn/datasets/alice/ms-relay-{code}"
    store.api.whoami.side_effect = APIError("Bad request", status_code=400, url=url)
    cli("doctor", rc=4)
    store.api.whoami.assert_called_once()


@pytest.mark.parametrize("status,rc", [(404, 5), (503, 6)])
def test_status_overrides_permission_code(status, rc):
    err = PermissionDeniedError(
        "Request failed", status_code=status, response_body={"Code": 10020301011}
    )
    assert not forbidden(err) and classify_error(err).exit_code == rc


@pytest.mark.parametrize(
    "key", ["token", "token_file", "endpoint", "network", "default_repo"]
)
def test_non_string_config(cli, tmp_path, key):
    cfg = tmp_path / "config.toml"
    cfg.write_text(key + " = 42")
    cli("doctor", "--config", cfg, rc=2)


def test_literal_flags(capsys, store):
    assert main(["push", "--", "--json"]) == 7
    assert capsys.readouterr().out == ""
    assert main(["push", "--", "--verbose"]) == 7
    assert "File " not in capsys.readouterr().err
