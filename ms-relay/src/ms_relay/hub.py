"""Small dataset-only adapter for modelscope-hub 0.7.3."""

import hashlib
import tempfile
import time
from contextlib import ExitStack, contextmanager
from copy import copy
from inspect import getattr_static, signature
from pathlib import Path
from threading import Lock
from types import MemberDescriptorType, SimpleNamespace
from urllib.parse import unquote, urlsplit

from .config import SITES, ResolvedSite
from .errors import (
    AUTH_CODES,
    OPERATION_ERRORS,
    RelayError,
    auth_rejected,
    check_teardown,
    classify_error,
    cleanup_failure,
    error_details,
    http_status,
    integrity_failure,
    is_interrupted,
    require,
)
from .guardrails import checked
from .manifest import parse_json, valid_sha


def retry(fn, count, corrupt=False, *, cancelled=None):
    for n in range(count + 1):
        try:
            return fn()
        except Exception as exc:
            if is_interrupted(exc):
                raise
            e = classify_error(exc)
            if e.unresolved_cleanup:
                raise
            if n == count or not (e.exit_code == 6 or corrupt and e.exit_code == 7):
                raise
            delay = min(2**n, 30)
            if cancelled is not None and cancelled.wait(delay):
                raise
            if cancelled is None:
                time.sleep(delay)


def _checked_stream(response, control, partial, size, expected, on_integrity=None):
    """Verify while the response is open so a close timeout cannot hide corruption."""
    from modelscope_hub._download import _checkable_content_length
    from modelscope_hub.constants import DOWNLOAD_CHUNK_SIZE

    def check_header(condition, message):
        if not condition and on_integrity is not None:
            on_integrity()
        require(condition, message, 7)

    check_header(
        response.status_code == 200 and "Content-Range" not in response.headers,
        "Unexpected partial download",
    )
    announced = _checkable_content_length(response)
    if size is None:
        size = announced
    elif announced is not None:
        check_header(announced == size, "Download size mismatch")
    linked = response.headers.get("X-Linked-ETag", "").strip('"').lower()
    if expected is None and valid_sha(linked):
        expected = linked
    digest = hashlib.sha256() if expected else None

    def verify_hash():
        if digest is not None:
            require(digest.hexdigest() == expected, "Download hash mismatch", 7)

    received = 0
    with partial.open("xb") as stream:
        try:
            if size == 0:
                verify_hash()
            for chunk in control.chunks(response, DOWNLOAD_CHUNK_SIZE):
                received += len(chunk)
                require(size is None or received <= size, "Download size exceeded", 7)
                if digest is not None:
                    digest.update(chunk)
                if received == size:
                    # The next read may time out or reveal excess bytes.
                    verify_hash()
                stream.write(chunk)
            require(size is None or received == size, "Download size mismatch", 7)
            if size is None:
                verify_hash()
        except OPERATION_ERRORS as exc:
            # Both file and response teardown can block past the watchdog deadline.
            if on_integrity is not None and integrity_failure(exc):
                on_integrity()
            raise


def _strict_sdk_downloads(manager, on_integrity=None):
    """Use the SDK's bounded read session once per relay attempt.

    SDK 0.7.3's retry and range settings are module globals. Replace only
    this manager's transfer step so sibling range errors cannot be discarded.
    """
    from modelscope_hub._download import _incomplete_path

    require(
        callable(getattr(manager, "_download_with_resume", None)),
        "Unsupported SDK download integrity hook",
    )

    def download_once(
        repo_id,
        repo_type,
        file_path,
        revision,
        target,
        *,
        control,
        file_size=None,
        expected_sha256=None,
        user_agent=None,
        **kwargs,
    ):
        partial = _incomplete_path(target)
        headers = manager._build_download_headers(user_agent, accelerate=False)
        try:
            # DownloadManager.download_file already entered client.read_context.
            response = manager._client.download_stream(
                repo_id, repo_type, file_path, revision, headers=headers
            )
            with control.response(response):
                _checked_stream(
                    response, control, partial, file_size, expected_sha256, on_integrity
                )
            control.check()
            partial.replace(target)
            return target
        except Exception as exc:
            # The SDK's outer loop also retries FileIntegrityError.
            if integrity_failure(exc) and not isinstance(exc, RelayError):
                raise classify_error(exc) from exc
            raise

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


class managed_hub:
    """Close on every scope exit, including grouped interrupts.

    An explicit __exit__ lets ExitStack.pop_all() transfer ownership without
    a discarded context manager generator closing the live hub on collection.
    """

    def __init__(self, hub, result=None):
        self.hub = hub
        self.result = result

    def __enter__(self):
        return self.hub

    def __exit__(self, exc_type, primary, traceback):
        _close_hub(self.hub, primary, self.result)


def _close_failures(exc):
    if isinstance(exc, BaseExceptionGroup):
        for member in exc.exceptions:
            yield from _close_failures(member)
    else:
        yield exc


def _close_hub(hub, primary, result):
    try:
        hub.close()
    except OPERATION_ERRORS as secondary:
        if primary is not None and not isinstance(primary, OPERATION_ERRORS):
            return  # Preserve process exit and generator shutdown.
        if (
            primary is None
            and result is None
            and not isinstance(secondary, BaseExceptionGroup)
            and not is_interrupted(secondary)
        ):
            raise
        failures = list(_close_failures(secondary))
        error = classify_error(primary if primary is not None else failures[0])
        if primary is None and result is not None:
            error.data = result
        elif error.data is None:
            error.data = {}
        for failure in failures:
            details = error_details(classify_error(failure, chained=False))
            error.data.setdefault("close_errors", []).append(
                dict(details, site=hub.site)
            )
        # An SDK exception group can also have its own cause or context.
        check_teardown(error, [*failures, secondary])
        if error is secondary:
            raise
        if error is not primary:
            raise error from (primary if primary is not None else secondary)


@contextmanager
def _manifest_directory():
    temp = tempfile.TemporaryDirectory()
    primary = None
    try:
        with temp as folder:
            try:
                yield folder
            except BaseException as exc:
                primary = exc
                raise
    except OPERATION_ERRORS as failure:
        if failure is primary:
            raise
        cleanup_failure(primary, failure)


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
        if is_interrupted(exc):
            raise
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


def _repository_fields(raw, *, code=8, operation="listing"):
    """Match provider keys such as BlobId/blob_id and ETag/etag without data loss."""
    require(isinstance(raw, dict), f"Invalid repository {operation}", code)
    fields = {}
    for key, value in raw.items():
        name = key.replace("_", "").replace("-", "").lower()
        require(
            name not in fields
            or type(fields[name]) is type(value)
            and fields[name] == value,
            f"Ambiguous repository {operation}",
            code,
        )
        fields[name] = value
    return fields


def _successful_envelope(body):
    return (
        body.get("success", True) is True
        and body.get("code", 200) in (200, "200")
        and not body.get("error")
        and not body.get("errors")
        and str(body.get("errorcode", "")).strip().upper() in ("", "0", "OK")
    )


def _creation_confirmed(raw):
    """Only an affirmative legacy ACK can establish exclusive creation."""
    body = _repository_fields(raw, code=6, operation="creation")
    if body.get("success") is not True or not _successful_envelope(body):
        return False
    data = body.get("data")
    return data is None or (
        isinstance(data, dict)
        and _successful_envelope(_repository_fields(data, code=6, operation="creation"))
    )


def _listing_envelope(raw):
    """Both the response and its Data object can carry business failures."""
    body = _repository_fields(raw, code=6)
    code = body.get("code", 200)
    if str(code).strip() in AUTH_CODES | {
        "401",
        "403",
        "OperationNotAllowed",
        "10020301011",
    }:
        raise RelayError(3, "Repository listing denied")
    require(_successful_envelope(body), "Repository listing failed", 6)
    return body


def _listing_page(response):
    """A successful HTTP request alone does not establish an empty page."""
    require(
        response.status_code == 200 and "Content-Range" not in response.headers,
        "Incomplete repository listing response",
        6,
    )
    body = _listing_envelope(parse_json(response.content, code=6))
    files = body.get("data")
    envelopes = [body]
    if isinstance(files, dict):
        data = _listing_envelope(files)
        envelopes.append(data)
        files = data.get("files")
    require(
        isinstance(files, list) and all(isinstance(entry, dict) for entry in files),
        "Invalid repository listing data",
        6,
    )
    return files, envelopes


def _listing_pagination(envelopes, total, collected):
    """A total applies across pages. Both envelopes must agree on this page."""
    more = None
    message = "Inconsistent repository listing pagination"
    for body in envelopes:
        if "totalcount" in body:
            count = body["totalcount"]
            if isinstance(count, str) and count.isdecimal() and len(count) <= 20:
                count = int(count)
            require(type(count) is int and total in (None, count), message, 6)
            total = count
        if "hasmore" in body:
            flag = body["hasmore"]
            require(type(flag) is bool and more in (None, flag), message, 6)
            more = flag
    if total is not None:
        require(total >= collected and more in (None, total > collected), message, 6)
        more = total > collected
    return total, more


def _dataset_entries(client, repo):
    # SDK 0.7.3 list_dataset_files_paginated drops business failures and
    # treats null Data as the final page. Check every raw page instead.
    from modelscope_hub.constants import REPO_TREE_MAX_REQUESTS

    size = 200
    collected = 0
    total = more = None
    for number in range(1, REPO_TREE_MAX_REQUESTS + 1):
        response = client._request_repo_tree(
            f"datasets/{repo}/repo/tree",
            {
                "Revision": "master",
                "Recursive": "True",
                "PageNumber": number,
                "PageSize": size,
            },
            repo_id=repo,
            authorized=False,
            max_attempts=1,
        )
        entries, envelopes = _listing_page(response)
        require(not more or entries, "Missing repository listing page", 6)
        collected += len(entries)
        total, more = _listing_pagination(envelopes, total, collected)
        require(
            len(entries) <= size and (not more or len(entries) == size),
            "Incomplete repository listing page",
            6,
        )
        yield from entries
        if len(entries) < size or more is False:
            return
    raise RelayError(6, "Repository listing page limit exceeded")


def _listing_item(raw):
    fields = _repository_fields(raw)
    size = fields.get("size")
    if isinstance(size, str) and size.isdecimal():
        size = int(size)
    lfs = fields.get("lfs")
    return SimpleNamespace(
        path=fields.get("path"),
        type=fields.get("type") or "blob",
        size=size,
        sha256=fields.get("sha256"),
        blob_id=fields.get("blobid"),
        etag=fields.get("etag"),
        oid=fields.get("oid"),
        lfs=_repository_fields(lfs) if isinstance(lfs, dict) else lfs,
        revision=fields.get("revision"),
        commit_id=fields.get("commitid"),
        version_id=fields.get("versionid"),
        last_modified=fields.get("committeddate") or fields.get("lastmodified"),
    )


def check_listing_path(path):
    # Normalizing an alias could hide a surviving file or an occupied prefix.
    require(
        isinstance(path, str)
        and path.strip()
        and "\\" not in path
        and "\x00" not in path
        and all(part not in ("", ".", "..") for part in path.split("/")),
        "Invalid repository listing path",
        6,
    )


def _close_session(client, name):
    close = getattr(getattr(client, name, None), "close", None)
    if close:
        close()


class Hub:
    def __init__(self, resolved: ResolvedSite, timeout, *, on_integrity=None):
        try:
            self.api, self._spawnable = _site_api(resolved)
        except OPERATION_ERRORS as exc:
            # If setup teardown failed, the factory never returned its client.
            # Recover only its own bound api, never locals from SDK frames.
            factory = exc.__traceback__.tb_next
            if factory is None or factory.tb_frame.f_code is not _site_api.__code__:
                raise
            api = factory.tb_frame.f_locals.get("api")
            if api is None:
                raise
            self.api, self.site = api, resolved.site
            with managed_hub(self):
                cleanup_failure(None, exc)
        self._resolved = resolved
        self.site = resolved.site
        self.user = self.rtt_s = None
        with ExitStack() as cleanup:
            cleanup.enter_context(managed_hub(self))
            self._native_sdk = self._spawnable and hasattr(self.api, "downloader")
            self._mutation_lock = Lock()
            if self._native_sdk:
                _strict_sdk_downloads(self.api.downloader, on_integrity)
            self.set_timeout(timeout)
            cleanup.pop_all()

    def set_timeout(self, timeout):
        self._openapi = self.api.openapi
        self._legacy = self.api.legacy
        self._openapi._timeout = self._legacy._timeout = (timeout, timeout)
        r = self._resolved
        self.worker = (r.network, r.site, r.token, timeout) if self._spawnable else None

    def close(self):
        """Release all HTTP sessions, including each client's read-only pool."""
        if getattr_static(self.api, "close", None) is not None:
            self.api.close()
            return
        # ExitStack would chain later failures over earlier ones, losing the
        # individual diagnostics and possibly the original interrupt.
        failures = []
        for name in ("legacy", "openapi"):
            try:
                client = self._cached_client(name)
            except OPERATION_ERRORS as exc:
                failures.append(exc)
                continue
            for session in ("_read_session", "_session"):
                try:
                    _close_session(client, session)
                except OPERATION_ERRORS as exc:
                    failures.append(exc)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("Hub session close failures", failures)

    def _cached_client(self, name):
        # _site_api may fail before set_timeout binds either client. Inspect
        # cached clients only, since the public properties construct them lazily.
        cache = "_" + name
        if cache in vars(self):
            return vars(self)[cache]
        cached = getattr_static(self.api, cache, None)
        if isinstance(cached, MemberDescriptorType):
            try:
                return cached.__get__(self.api)
            except AttributeError:
                pass  # Uninitialized slot.
        elif cached is not None and not isinstance(cached, property):
            return cached
        if isinstance(getattr_static(self.api, name, None), property):
            return None
        return getattr(self.api, name, None)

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

    def _create_dataset(self, repo, visibility):
        options = {
            "repo_id": repo,
            "repo_type": "dataset",
            "visibility": visibility,
            "exist_ok": False,
        }
        if not getattr(self, "_native_sdk", False):
            # Injected adapters may signal exclusive success by returning None.
            result = self.api.create_repo(**options)
            if isinstance(result, dict):
                return _creation_confirmed(result)
            return result is None or result is True

        # SDK 0.7.3 discards Success/Code and can synthesize a RepoInfo from
        # the request even for HTTP 200 + duplicate dataset + null Data.
        # Observe only this call's raw creation response, before conversion.
        client = self.api.legacy
        api = copy(self.api)
        api._legacy = copy(client)
        acknowledgements = []

        def request(method, path, **kwargs):
            response = client._request(method, path, **kwargs)
            if method == "POST" and path == "datasets":
                content = getattr(response, "content", None)
                body = (
                    parse_json(content, code=6)
                    if isinstance(content, bytes)
                    else response.json()
                )
                acknowledgements.append(
                    getattr(response, "status_code", None) in (200, 201)
                    and "Content-Range" not in getattr(response, "headers", {})
                    and _creation_confirmed(body)
                )
            return response

        api._legacy._request = request
        with self._single_mutation():
            info = api.create_repo(**options)
        return acknowledgements == [True] and getattr(info, "repo_id", None) == repo

    def prepare(self, repo, visibility):
        try:
            created = self._create_dataset(repo, visibility)
        except Exception as exc:
            if is_interrupted(exc):
                raise
            if type(exc).__name__ != "AlreadyExistsError" and http_status(exc) != 409:
                raise
            created = False
        self.verify_repo(repo, visibility)
        return created

    @staticmethod
    def _definitive_rejection(exc):
        status = http_status(exc, structured_only=True)
        if status != 200:
            return status in (400, 401, 403, 404, 409, 412, 413, 422) and not getattr(
                exc, "retryable", False
            )
        # SDK 0.7.3 create_commit reports business rejections even on HTTP 200.
        # Require its explicit flag and no underlying transport failure.
        from modelscope_hub.errors import APIError

        body = getattr(exc, "response_body", None)
        return (
            isinstance(exc, APIError)
            and exc.__cause__ is None
            and exc.__context__ is None
            and not exc.retryable
            and isinstance(body, dict)
            and (body.get("Success") is False or body.get("success") is False)
        )

    def _tracked_upload(self, uploader, on_dispatch):
        """Journal at the SDK commit boundary or the injected adapter's write."""
        client, commit = None, self.api.upload_file
        if self._native_sdk:
            client = getattr(uploader, "_client", None)
            commit = getattr(client, "create_commit", None)
        require(callable(commit), "Unsupported SDK upload commit hook")
        dispatched = False

        def dispatch(*args, **kwargs):
            nonlocal dispatched
            with self._single_mutation(client):
                withdraw = None if dispatched else on_dispatch()
                dispatched = True
                try:
                    return commit(*args, **kwargs)
                except Exception as exc:
                    # A later rejection cannot rule out an earlier lost ACK.
                    if withdraw is not None and self._definitive_rejection(exc):
                        withdraw()
                        dispatched = False
                    raise

        if not self._native_sdk:
            return dispatch

        # Hashing, inline reads and LFS staging all precede create_commit.
        # Scope the hook to this call while sharing sessions and rate limits.
        manager = copy(uploader)
        manager._client = copy(client)
        manager._client.create_commit = dispatch
        return manager.upload_file

    def upload(self, repo, path, source, visibility, *, on_dispatch=None):
        self.verify_repo(repo, visibility)
        uploader = self.api.uploader
        require(
            hasattr(uploader, "_create_repo_fn"), "Unsupported SDK auto-create hook"
        )
        uploader._create_repo_fn = None
        upload = self.api.upload_file
        require(callable(upload), "Unsupported SDK upload method")
        if on_dispatch is not None:
            upload = self._tracked_upload(uploader, on_dispatch)
        upload(
            repo_id=repo,
            repo_type="dataset",
            path_or_fileobj=source,
            path_in_repo=path,
            disable_tqdm=True,
        )

    def files(self, repo):
        # HubApi's FileInfo conversion drops ETag, Oid and revision.
        entries = (
            _dataset_entries(self.api.legacy, repo)
            if self._native_sdk
            else self.api.list_repo_files(
                repo_id=repo, repo_type="dataset", recursive=True
            )
        )
        found, seen = {}, set()
        for item in entries:
            if isinstance(item, dict):
                item = _listing_item(item)
            path = getattr(item, "path", None)
            check_listing_path(path)
            require(path not in seen, "Ambiguous repository listing")
            seen.add(path)
            if item.type != "tree":
                found[path] = item
        return found

    def download(self, repo, name, folder, part=None, expected_sha256=None):
        folder = Path(folder).resolve()
        kwargs = {}
        if part is not None:
            kwargs.update(expected_sha256=part["sha256"], file_size=part["size_bytes"])
        elif expected_sha256 is not None:
            kwargs["expected_sha256"] = expected_sha256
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

    def read(self, repo, name, expected_sha256=None):
        with _manifest_directory() as folder:
            path = self.download(repo, name, folder, None, expected_sha256)
            require(path.stat().st_size <= 256 * 1024**2, "Oversized manifest")
            return path.read_bytes()

    @contextmanager
    def _single_mutation(self, client=None):
        """Prevent HTTP retries and method-preserving redirects after a lost ACK."""
        if not self._native_sdk:
            yield
            return
        from requests.adapters import Retry

        if client is None:
            client = self.api.legacy
        with self._mutation_lock, ExitStack() as restore:
            for session in (client._session, client._read_session):
                restore.callback(
                    setattr, session, "max_redirects", session.max_redirects
                )
                session.max_redirects = 0
                for adapter in set(session.adapters.values()):
                    restore.callback(
                        setattr, adapter, "max_retries", adapter.max_retries
                    )
                    adapter.max_retries = Retry(total=0, read=False)
            yield

    def delete_repo(self, repo):
        with self._single_mutation():
            self.api.delete_repo(repo_id=repo, repo_type="dataset")

    def delete_files(self, repo, paths):
        if isinstance(paths, str):
            paths = [paths]
        require(
            0 < len(paths) <= 100 and all(isinstance(p, str) and p for p in paths),
            "Invalid deletion batch",
        )
        paths = list(dict.fromkeys(paths))
        if not self._native_sdk:
            return self.api.delete_files(
                repo_id=repo, repo_type="dataset", file_paths=paths
            )
        # The SDK's delete_files splits batches and calls _commit_with_retry.
        # Reuse its action builder and issue exactly one checked legacy commit.
        build = getattr(self.api.uploader, "_build_delete_operations", None)
        require(callable(build), "Unsupported SDK delete operation builder")
        with self._single_mutation():
            self.api.legacy.create_commit(
                repo_id=repo,
                repo_type="dataset",
                operations=build(paths),
                commit_message="Delete files",
                revision="master",
            )
        return {"deleted_files": paths, "failed_files": [], "total_files": len(paths)}
