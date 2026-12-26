"""Small dataset-only adapter for modelscope-hub 0.7.3."""

import tempfile
import time
from pathlib import Path

from .config import SITES
from .errors import RelayError, auth_rejected, classify_error, http_status, require
from .guardrails import checked


def retry(fn, count, corrupt=False):
    for n in range(count + 1):
        try:
            return fn()
        except Exception as exc:
            e = classify_error(exc)
            if n == count or not (e.exit_code == 6 or corrupt and e.exit_code == 7):
                raise
            time.sleep(min(2**n, 30))


def connect(config, timeout):
    from modelscope_hub.api import HubApi

    for site in ("cn", "ai") if config.endpoint == "auto" else (config.endpoint,):
        api = HubApi(token=config.token, endpoint=SITES[site])
        api.openapi._timeout = api.legacy._timeout = (timeout, timeout)
        try:
            user = api.whoami()
        except Exception as exc:
            if not auth_rejected(exc):
                raise
            if (
                config.endpoint == "auto"
                and site == "cn"
                and http_status(exc, structured_only=True) in (400, 401)
            ):
                continue
            raise RelayError(3, "Token rejected") from None
        require(user.username, "Missing authenticated username", 3)
        # Only the SDK client can be reconstructed in another interpreter.
        # An injected client factory may own in-memory state instead.
        worker = (
            (config.network, config.token, timeout) if type(api) is HubApi else None
        )
        return Hub(api, site, user.username, worker=worker)


class Hub:
    def __init__(self, api, site, user, *, worker=None):
        self.api, self.site, self.user = api, site, user
        self.worker = worker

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
