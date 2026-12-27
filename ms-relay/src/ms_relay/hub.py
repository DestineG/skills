"""Small dataset-only adapter for modelscope-hub 0.7.3."""

import tempfile
import time
from contextlib import ExitStack, contextmanager
from inspect import signature
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .config import SITES, ResolvedSite
from .errors import (
    RelayError,
    auth_rejected,
    classify_error,
    error_details,
    http_status,
    require,
)
from .guardrails import checked


def retry(fn, count, corrupt=False, *, cancelled=None):
    for n in range(count + 1):
        try:
            return fn()
        except Exception as exc:
            e = classify_error(exc)
            if e.data and "cleanup_error" in e.data:
                raise
            if n == count or not (e.exit_code == 6 or corrupt and e.exit_code == 7):
                raise
            delay = min(2**n, 30)
            if cancelled is None:
                time.sleep(delay)
            elif cancelled.wait(delay):
                raise


def _strict_sdk_downloads(manager):
    """Expose the first integrity error before the SDK can retry the file."""
    from modelscope_hub.errors import FileIntegrityError

    download = getattr(manager, "_download_with_resume", None)
    require(callable(download), "Unsupported SDK download integrity hook")

    def download_once(*args, **kwargs):
        try:
            return download(*args, **kwargs)
        except FileIntegrityError as exc:
            # In 0.7.3 this includes size mismatches. A later SDK retry could
            # hide either behind a timeout and allow an unsafe mirror switch.
            raise RelayError(7, "Download integrity check failed") from exc

    manager._download_with_resume = download_once


def _https_host(url):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
    except ValueError:
        raise RelayError(8, "Invalid SDK request URL") from None
    require(
        parsed.scheme == "https"
        and host
        and parsed.netloc.lower() in (host, f"{host}:443"),
        "Unexpected SDK request origin",
    )
    return host


def _bind_session(session, resolved, *, downloads=False):
    """Check the prepared request on every hop, including LFS upload URLs."""
    origin = _https_host(SITES[resolved.site])
    lfs = f"lfs.modelscope.{resolved.site}"
    peer = "modelscope.ai" if resolved.site == "cn" else "modelscope.cn"
    send = session.send

    def redirect(request, response):
        # Requests may rebuild domainless SDK cookies even after changing hosts.
        source = getattr(response.request, "_relay_source", response.url)
        request._relay_source = source
        if _https_host(request.url) != _https_host(source):
            request.headers.pop("Authorization", None)
            request.headers.pop("Cookie", None)

    def guarded_send(request, **kwargs):
        host = _https_host(request.url)
        if host not in (origin, lfs):
            # Dataset downloads can redirect to a signed storage URL. No
            # authentication, upload body or sibling site is allowed there.
            source = urlsplit(getattr(request, "_relay_source", ""))
            require(
                downloads
                and source.hostname == origin
                and source.path.startswith("/api/v1/datasets/")
                and source.path.endswith("/repo")
                and request.method in ("GET", "HEAD")
                and request.body is None
                and not ("." + host.rstrip(".")).endswith("." + peer)
                and resolved.token not in unquote(request.url),
                "Unexpected SDK request host",
            )
            require(
                "Authorization" not in request.headers
                and "Cookie" not in request.headers,
                "Credentials on storage redirect",
            )
        return send(request, **kwargs)

    # A bounded probe can finish initializing after the isolation scope exits.
    if resolved.network == "direct":
        session.trust_env = False
        session.proxies = {}
    # Honor env proxies when requested without taking credentials from .netrc.
    session.auth = lambda request: request
    session.rebuild_auth = redirect
    session.send = guarded_send


def _bind_sdk(api, resolved):
    for client in (api.openapi, api.legacy):
        _bind_session(client._session, resolved)
        _bind_session(client._read_session, resolved, downloads=client is api.legacy)

    # The optional inter-region HEAD probe uses a separate, non-redirecting
    # session with a token cookie. Restrict the URL before it creates one.
    probe = api.downloader._probe_redirect_url

    def pinned_probe(url, *args, **kwargs):
        require(
            _https_host(url) == _https_host(SITES[resolved.site]),
            "Unexpected SDK probe host",
        )
        return probe(url, *args, **kwargs)

    api.downloader._probe_redirect_url = pinned_probe


def _site_api(resolved):
    require(
        isinstance(resolved, ResolvedSite)
        and resolved.site in SITES
        and resolved.network in ("direct", "env"),
        "A resolved site is required",
    )
    require(
        isinstance(resolved.token, str)
        and resolved.token
        and not any(c.isspace() for c in resolved.token),
        "Missing or invalid site credential",
        3,
    )
    from modelscope_hub.api import HubApi

    with tempfile.TemporaryDirectory() as folder:
        options = {}
        if "config" in signature(HubApi).parameters:
            # SDK defaults inspect the user's cookie jar even when HubApi is
            # passed a token. Keep SDK session ID creation local to setup.
            from modelscope_hub.config import HubConfig

            options["config"] = HubConfig(
                endpoint=SITES[resolved.site],
                token=resolved.token,
                config_dir=Path(folder),
                cache_dir=Path(folder),
            )
        api = HubApi(token=resolved.token, endpoint=SITES[resolved.site], **options)
        if options:
            _bind_sdk(api, resolved)
    # Injected factories can own in-memory state unavailable in a child.
    return api, type(api) is HubApi


@contextmanager
def managed_hub(hub):
    """Keep the operation's error and recovery data if closing also fails."""
    try:
        yield hub
    except (Exception, KeyboardInterrupt) as primary:
        try:
            hub.close()
        except (Exception, KeyboardInterrupt) as secondary:  # noqa: BLE001 - retain both errors
            error = classify_error(primary)
            error.data = error.data or {}
            details = error_details(classify_error(secondary))
            error.data.setdefault("close_errors", []).append(
                dict(details, site=hub.site)
            )
            if error is not primary:
                raise error from primary
        raise
    else:
        hub.close()


def connect(resolved: ResolvedSite, timeout, *, probe=False):
    with ExitStack() as cleanup:
        hub = cleanup.enter_context(managed_hub(Hub(resolved, timeout)))
        _authenticate_hub(hub, probe)
        cleanup.pop_all()
    return hub


def _authenticate_hub(hub, probe):
    client = hub.api.openapi
    missing = object()
    retries = getattr(client, "_max_retries", missing)
    if probe:
        client._max_retries = 0
    try:
        start = time.monotonic()
        user = hub.api.whoami()
        hub.rtt_s = time.monotonic() - start
    except Exception as exc:
        if auth_rejected(exc):
            raise RelayError(3, "Token rejected") from None
        raise
    finally:
        if probe:
            if retries is missing:
                del client._max_retries
            else:
                client._max_retries = retries
    require(user.username, "Missing authenticated username", 3)
    hub.user = user.username


class Hub:
    def __init__(self, resolved: ResolvedSite, timeout):
        self.api, self._spawnable = _site_api(resolved)
        self._resolved = resolved
        self.site = resolved.site
        self.user = self.rtt_s = None
        with ExitStack() as cleanup:
            cleanup.enter_context(managed_hub(self))
            if self._spawnable and hasattr(self.api, "downloader"):
                _strict_sdk_downloads(self.api.downloader)
            self.set_timeout(timeout)
            cleanup.pop_all()

    def set_timeout(self, timeout):
        self.api.openapi._timeout = self.api.legacy._timeout = (timeout, timeout)
        r = self._resolved
        self.worker = (r.network, r.site, r.token, timeout) if self._spawnable else None

    def close(self):
        """Release all HTTP sessions, including each client's read-only pool."""
        close = getattr(self.api, "close", None)
        if close:
            close()
            return
        with ExitStack() as cleanup:
            for client in (self.api.openapi, self.api.legacy):
                for name in ("_session", "_read_session"):
                    close = getattr(getattr(client, name, None), "close", None)
                    if close:
                        cleanup.callback(close)

    def verify_repo(self, repo, visibility):
        info = self.api.get_repo(repo_id=repo, repo_type="dataset")
        vis = info.visibility
        require(
            info.repo_id == repo
            and not getattr(info, "gated", False)
            and (
                getattr(vis, "label", vis) == visibility
                or type(vis) is int
                and vis == {"private": 1, "public": 5}[visibility]
            ),
            "Repository identity or visibility mismatch",
        )
        ident = getattr(info, "id", None)
        if isinstance(ident, str) and "/" in ident:
            require(ident == repo, "Unexpected repository ID")
        if isinstance(getattr(info, "private", None), bool):
            require(
                info.private == (visibility == "private"), "Contradictory visibility"
            )

    def prepare(self, repo, visibility):
        # Never suppress conflicts. Only an exclusive creation can establish provenance.
        created = True
        try:
            self.api.create_repo(
                repo_id=repo, repo_type="dataset", visibility=visibility, exist_ok=False
            )
        except Exception as exc:
            if type(exc).__name__ != "AlreadyExistsError" and http_status(exc) != 409:
                raise
            created = False
        self.verify_repo(repo, visibility)
        return created

    def upload(self, repo, path, source, visibility):
        self.verify_repo(repo, visibility)
        uploader = self.api.uploader
        require(
            hasattr(uploader, "_create_repo_fn"), "Unsupported SDK auto-create hook"
        )
        uploader._create_repo_fn = None
        self.api.upload_file(
            repo_id=repo,
            repo_type="dataset",
            path_or_fileobj=source,
            path_in_repo=path,
            disable_tqdm=True,
        )

    def files(self, repo):
        # recursive=True routes datasets to list_dataset_files_paginated.
        # Keep each SDK item intact, including blob_id and provider-specific IDs.
        found = {}
        for item in self.api.list_repo_files(
            repo_id=repo, repo_type="dataset", recursive=True
        ):
            if item.type == "tree":
                continue
            require(
                item.path and item.path not in found, "Ambiguous repository listing"
            )
            found[item.path] = item
        return found

    def download(self, repo, name, folder, part=None):
        folder = Path(folder).resolve()
        kwargs = (
            {}
            if part is None
            else {"expected_sha256": part["sha256"], "file_size": part["size_bytes"]}
        )
        p = checked(
            self.api.download_file(
                repo_id=repo,
                repo_type="dataset",
                file_path=name,
                local_dir=folder,
                cache_dir=folder / ".cache",
                force=True,
                **kwargs,
            ),
            root=folder,
        )
        require(p.is_file(), "Unexpected SDK download location")
        return p

    def read(self, repo, name):
        with tempfile.TemporaryDirectory() as folder:
            path = self.download(repo, name, folder)
            require(path.stat().st_size <= 256 * 1024**2, "Oversized manifest")
            return path.read_bytes()

    def delete_repo(self, repo):
        self.api.delete_repo(repo_id=repo, repo_type="dataset")

    def delete_files(self, repo, paths):
        require(0 < len(paths) <= 100, "Invalid deletion batch")
        return self.api.delete_files(
            repo_id=repo, repo_type="dataset", file_paths=paths
        )
