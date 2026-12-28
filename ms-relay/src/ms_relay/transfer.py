"""Transfer lifecycle. Remote state is authoritative only after a verified checkpoint."""

import contextlib
import importlib.metadata
import multiprocessing
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import FIRST_EXCEPTION, CancelledError, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

from .config import SITES, ResolvedSite
from .errors import (
    OPERATION_ERRORS,
    ExitCode,
    RelayError,
    check_teardown,
    classify_error,
    cleanup_failure,
    cleanup_flags,
    error_details,
    forbidden,
    integrity_failure,
    is_interrupted,
    record_cleanup,
    repo_missing,
    require,
)
from .guardrails import (
    STAGE,
    atomic_output,
    checked,
    disk_check,
    exclusive_publish,
    identity,
    matches,
    output_path,
    scan,
)
from .hub import Hub, check_listing_path, managed_hub, retry
from .manifest import (
    Manifest,
    auto_mode,
    content_digest,
    digest,
    location,
    now,
    parse_json,
    plan,
    receipt,
    repo_name,
    valid_sha,
    validate,
)
from .network import network_isolation
from .packer import push_lock, restore, tar_pass, volume, zstd_backend


def target(a, h, c):
    if a.locator:
        return a.locator
    if not a.target and not c.default_repo and a.transfer_id:
        return location(
            h.site,
            f"{h.user}/ms-relay-{a.transfer_id}",
            a.transfer_id,
            False,
            legacy=a.cmd == "pull",
        ), None
    value = a.target or c.default_repo
    require(value, "Specify TARGET or receipt", 2)
    repo, sep, tid = value.partition(":")
    name = repo.split("/")[-1]
    shared = bool(sep) or not name.startswith("ms-relay-") or not a.target
    if not sep:
        tid = a.transfer_id if shared else name.removeprefix("ms-relay-")
    require(
        tid and (not a.transfer_id or tid == a.transfer_id),
        "Exact transfer ID required",
    )
    return location(h.site, repo, tid, shared, legacy=a.cmd == "pull"), None


def _read(h, repo, path, retries, expected_sha256=None):
    return retry(lambda: h.read(repo, path, expected_sha256), retries)


def _files(h, repo, retries, *, uploaded=None):
    def listing():
        tree = h.files(repo)
        if uploaded is not None:
            require(present(uploaded, tree), "Uploaded part not confirmed", 7)
        return tree

    return retry(listing, retries, corrupt=uploaded is not None)


def fetch(h, loc, r=None, *, retries=3, mirror=None, complete=False, tree=None, code=7):
    control = loc["remote_prefix"] + "manifest.json"
    expected = r["manifest_sha256"] if r is not None else None
    raw = _read(h, loc["repo_id"], control, retries, expected)
    sha = digest(raw)
    if r is not None:
        require(sha == r["manifest_sha256"], "Receipt hash mismatch")
    if tree is not None:
        _check_manifest_listing(control, raw, sha, tree, code)
    m = validate(Manifest(parse_json(raw)), loc)
    if complete or mirror:
        require(m["state"] == "complete", "Incomplete transfer", 7)
    if r is not None:
        require(receipt(m, sha) == r, "Receipt mismatch")
    if mirror:
        require(
            content_digest(m) == mirror["content_sha256"]
            and m["source_name"] == mirror["source_name"]
            and m["source_kind"] == mirror["source_kind"],
            "Mirror content mismatch",
            7,
        )
    return m, sha


def present(p, tree):
    """Check listing consistency. A missing hash still needs proof before deletion."""
    item = tree.get(p["remote_path"])
    sha = getattr(item, "sha256", None)
    return bool(
        item
        and type(item.size) is int
        and item.size == p["size_bytes"] >= 0
        and (not sha or isinstance(sha, str) and sha.lower() == p["sha256"])
    )


def _check_manifest_listing(control, raw, sha, tree, code):
    expected = {"remote_path": control, "size_bytes": len(raw), "sha256": sha}
    require(present(expected, tree), "Manifest listing contradicts readback", code)


def _verify_remote_part(a, h, repo, p, tree, *, code, folder=None, records=None):
    name = p["remote_path"]
    require(
        p["state"] == "uploaded" and valid_sha(p["sha256"]) and present(p, tree),
        f"Unconfirmed or changed remote part: {name}",
        code,
    )
    if records is None and getattr(tree[name], "sha256", None):
        return

    # A part can exceed the manifest read limit. Hash a fresh download on disk.
    def readback():
        with _attempt_folder(folder) as tmp:
            disk_check(tmp, p["size_bytes"])
            path = _download_with_stall_watchdog(
                h,
                repo,
                name,
                tmp,
                p,
                getattr(a, "stall_timeout", 180.0),
                integrity_code=code,
                range_workers=a.workers if a.cmd == "replicate" else None,
            )
            if records is not None:
                tar_pass(path, p, a.compress, records)

    retry(readback, a.retries)


def summary(m, tree):
    uploaded = []
    missing = []
    unverified = []
    for p in m["parts"]:
        if p["state"] != "uploaded" or not present(p, tree):
            missing.append(p["index"])
            continue
        uploaded.append(p["index"])
        if not getattr(tree[p["remote_path"]], "sha256", None):
            unverified.append(p["index"])
    keys = (
        "repo_id",
        "repo_mode",
        "transfer_id",
        "site",
        "endpoint",
        "state",
        "remote_prefix",
        "mode",
        "compress",
        "total_parts",
        "total_files",
        "total_part_bytes",
        "total_source_bytes",
        "completed_at",
    )
    return dict(
        {k: m[k] for k in keys},
        uploaded_parts=uploaded,
        missing_parts=missing,
        unverified_parts=unverified,
    )


def write_json(path, data, *, root=None):
    import json

    with (
        atomic_output(Path(path), root=root) as temp,
        temp.open("w", encoding="utf8") as stream,
    ):
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _checked_destination(path, message, *, directory=False):
    # On Windows an intermediate file can make the full path look absent.
    try:
        dest = checked(path)
        parent = dest if directory else dest.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        require(parent.is_dir(), message)
        return dest
    except (ValueError, OSError, RuntimeError) as exc:
        raise RelayError(8, message) from exc


def receipt_destination(path, config):
    if path:
        dest = _checked_destination(path, "Unsafe receipt destination")
        require(
            dest not in {p.resolve() for p in config.credential_paths}
            and (not dest.exists() or dest.is_file() and dest.stat().st_nlink == 1),
            "Unsafe receipt destination",
        )
        return dest


def preflight(a, c, redactor):
    if a.cmd == "push":
        root, sources = scan(
            a.src,
            a.consume,
            c.credential_paths,
            a.part_size,
            c.token_hashes,
            c.secret_values,
        )
        require(
            sources or (a.strict_resume and not a.dry_run),
            "Source missing or empty",
            7,
        )
        dest = receipt_destination(a.receipt_out, c)
        require(not dest or not dest.is_relative_to(root), "Unsafe receipt destination")
        if a.note:
            require(
                not re.search(r"\\|\b(?:token|password)\s*[:=]", a.note, re.IGNORECASE)
                and all(a.note != p.name for p in c.credential_paths),
                "Unsafe note",
            )
        if a.repo:
            repo_name(a.repo)
        if a.namespace:
            repo_name(a.namespace + "/relay")
        redactor.check([a.note, a.transfer_id, a.repo, a.namespace])
        if a.compress == "zstd":
            require(zstd_backend(), "Install a zstd backend", 2)
        return root, sources, dest
    if a.cmd == "pull":
        credentials = {p.resolve() for p in c.credential_paths}
        if not a.require_persistent_dest:
            return None, credentials
        require(
            Path(a.dest).is_absolute() and ".." not in Path(a.dest).parts,
            "Persistent DEST must be absolute on this host",
        )
        root = checked(a.dest)
        sandbox = {Path.cwd().resolve()}
        parents = set()
        for key, value in os.environ.items():
            if value and key.startswith("ML_") and key.endswith("_DIR"):
                path = Path(value).resolve()
                sandbox.add(path)
                if path.parent in parents or (
                    key == "ML_WORK_DIR" and path.name == "work"
                ):
                    sandbox.add(path.parent)
                parents.add(path.parent)
        if stop := os.getenv("ML_STOP_FILE"):
            sandbox.add(Path(stop).parent.resolve())
        require(
            root != root.parent and not any(root.is_relative_to(p) for p in sandbox),
            "Persistent DEST must be outside the sandbox",
        )
        return root, credentials


BOILERPLATE = {".gitattributes", "README.md"}


def boilerplate(h, repo, items, retries):
    if not items.keys() <= BOILERPLATE:
        return None
    records = []
    for name, item in sorted(items.items()):
        if type(item.size) is not int or item.size < 0:
            return None
        sha = (getattr(item, "sha256", None) or "").lower()
        if not sha and item.size <= 1024 * 1024:
            raw = _read(h, repo, name, retries)
            if len(raw) != item.size:
                return None
            sha = digest(raw)
        if not valid_sha(sha):
            return None
        records.append({"path": name, "sha256": sha, "size_bytes": item.size})
    return records


def record_boilerplate(a, h, loc, m, tree, created):
    if created is True and loc["repo_mode"] == "ephemeral":
        baseline = boilerplate(h, loc["repo_id"], tree, a.retries)
        if baseline is not None:
            m["initial_boilerplate"] = baseline


def push_location(a, site, default_repo, username):
    if a.locator:
        return a.locator[0]
    shared = a.repo or (default_repo if not a.namespace else None)
    owner = a.namespace or username
    repo = shared or f"{owner}/ms-relay-{a.transfer_id}"
    return location(site, repo, a.transfer_id, bool(shared))


def staging_base(a):
    return _checked_destination(
        a.tmp_dir or tempfile.gettempdir(), "Invalid staging directory", directory=True
    )


def upload_stage(a, loc):
    base = staging_base(a)
    identity = "\0".join(
        loc[key] for key in ("site", "repo_id", "remote_prefix", "transfer_id")
    )
    return checked(
        base / (".ms-relay-push-" + digest(identity.encode())[:16]), root=base
    )


def checkpoint(a, h, redactor, loc, m, *, inventory=None):
    repo = loc["repo_id"]
    control = loc["remote_prefix"] + "manifest.json"
    done = all(p["state"] == "uploaded" for p in m["parts"])
    stamp = now()
    m.update(
        state="complete" if done else "in_progress",
        updated_at=stamp,
        completed_at=stamp if done else None,
        total_part_bytes=sum(p["size_bytes"] for p in m["parts"]),
    )
    raw = validate(m, loc).encode(redactor)
    sha = digest(raw)

    def on_dispatch():
        if inventory is not None and sha not in inventory.manifests:
            inventory.manifests.add(sha)
            return lambda: inventory.manifests.remove(sha)

    retry(
        lambda: h.upload(repo, control, raw, m["visibility"], on_dispatch=on_dispatch),
        a.retries,
    )
    confirmation = (
        inventory.confirm_write(h, repo, control, a.retries)
        if inventory is not None
        else contextlib.nullcontext(_files(h, repo, a.retries))
    )
    with confirmation as tree:
        _check_manifest_listing(control, raw, sha, tree, 7)
        require(
            _read(h, repo, control, a.retries, sha) == raw,
            "Checkpoint not confirmed",
            7,
        )
    if inventory is not None:
        inventory.manifests = {sha}
    return sha


@contextlib.contextmanager
def staging_lock(folder, *, operation="push", result=None):
    """Release the lock before propagating a failure from the locked operation."""
    primary = None
    try:
        with push_lock(folder, operation=operation):
            try:
                yield
            except BaseException as exc:  # noqa: BLE001 - defer until unlock
                primary = exc
    except OPERATION_ERRORS as failure:
        if primary is None:
            if not result:
                raise
            primary = classify_error(failure)
            primary.data = dict(primary.data or {}, **result)
        cleanup_failure(primary, failure)
    if primary is not None:
        raise primary


def push(a, h, c, redactor, source):
    loc = push_location(a, h.site, c.default_repo, h.user)
    redactor.check(loc)
    root, sources, dest = source
    if a.dry_run and not a.strict_resume:
        m = validate(plan(loc, root, sources, a), loc)
        m.encode(redactor)
        return dict(
            summary(m, {}),
            dry_run=True,
            would_consume_files=list(sources) if a.consume else [],
        )
    folder = upload_stage(a, loc)
    require(
        not folder.is_relative_to(root) and not root.is_relative_to(folder),
        "Push staging overlaps source",
    )
    require(not dest or not dest.is_relative_to(folder), "Receipt overlaps staging")
    result = {}
    with staging_lock(folder, result=result):
        result.update(_push_locked(a, h, redactor, loc, root, sources, folder, dest))
    return result


def _check_resume(a, m, root, sources, tree):
    require(
        m["visibility"] == a.visibility
        and m["source_name"] == root.name
        and (not root.exists() or (m["source_kind"] == "file") == root.is_file()),
        "Resume source or visibility mismatch",
    )
    require(
        a.mode in ("auto", m["mode"])
        and a.compress == m["compress"]
        and a.part_size == m["part_size_bytes"],
        "Resume options changed",
    )
    require(
        sources.keys() <= {f["relpath"] for f in m["files"]},
        "New files during resume",
        7,
    )
    for p in m["parts"]:
        if p["state"] == "uploaded":
            require(present(p, tree), "Previously committed part missing or changed", 7)
            s = sources.get(p["file_relpath"])
            if s:
                require(
                    s.slices.get(p["offset_bytes"]) == p["sha256"],
                    "Committed slice differs from source",
                    7,
                )
    for f in m["files"]:
        require(valid_sha(f["sha256"]), "Missing resume file hash", 7)
        s = sources.get(f["relpath"])
        if s:
            require(
                s.sha == f["sha256"] and s.frozen[2] == f["size_bytes"],
                "Resume content mismatch",
                7,
            )
        else:
            require(
                all(m["parts"][i]["state"] == "uploaded" for i in f["part_indices"]),
                "Missing pending source",
                7,
            )


def _upload_volumes(a, h, redactor, loc, m, sha, folder, sources):
    repo = loc["repo_id"]
    control = loc["remote_prefix"] + "manifest.json"
    if a.resume:
        for part in m["parts"]:
            stale = checked(folder / Path(part["remote_path"]).name, root=folder)
            if stale.exists():
                require(
                    stale.is_file() and stale.stat().st_nlink == 1,
                    "Unsafe push staging file",
                )
                stale.unlink()
    consumed = []
    ends = {}
    records = None
    for f in m["files"]:
        if a.consume and f["relpath"] in sources:
            ends.setdefault(f["part_indices"][-1], []).append(f)
    for p in m["parts"]:
        # Only a pinned receipt or this run's packer binds the archive digest
        # to the source records. Check every member before consuming a resume.
        check_members = (
            p["state"] == "uploaded"
            and p["members"]
            and not (a.locator and a.locator[1])
        )
        if p["state"] == "pending":
            with volume(folder, p, sources, m["compress"], a.consume) as (
                path,
                part_sha,
            ):
                p.update(sha256=part_sha, size_bytes=path.stat().st_size)

                def upload(p=p, path=path):
                    h.upload(repo, p["remote_path"], path, a.visibility)

                retry(upload, a.retries, True)
                _files(h, repo, a.retries, uploaded=p)
                p.update(state="uploaded", uploaded_at=now())
                sha = checkpoint(a, h, redactor, loc, m)
        if group := ends.get(p["index"]):
            live = _files(h, repo, a.retries)
            if check_members and records is None:
                records = {f["relpath"]: f for f in m["files"]}
            for i in sorted({i for f in group for i in f["part_indices"]}):
                _verify_remote_part(
                    a,
                    h,
                    repo,
                    m["parts"][i],
                    live,
                    code=7,
                    folder=folder,
                    records=records if check_members else None,
                )
            raw = _read(h, repo, control, a.retries, sha)
            require(digest(raw) == sha, "Checkpoint changed", 7)
            _check_manifest_listing(control, raw, sha, live, 7)
            for f in group:
                name = f["relpath"]
                sources[name].unlink()
                consumed.append(name)
    return sha, consumed


def _resuming_pack(a, root, sources):
    # An interrupted auto-pack can have only a few sources left after consume.
    # In that case consult the existing plan before re-evaluating auto mode.
    return (
        a.resume
        and a.mode == "auto"
        and a.compress != "none"
        and sources
        and auto_mode(
            "file" if root.is_file() else "directory",
            [{"relpath": n, "size_bytes": s.frozen[2]} for n, s in sources.items()],
        )
        == "raw"
    )


def _push_locked(a, h, redactor, loc, root, sources, folder, dest):
    repo = loc["repo_id"]
    prefix = loc["remote_prefix"]
    control = prefix + "manifest.json"
    resume_pack = _resuming_pack(a, root, sources)
    created = False

    def save_locator():
        if dest:
            write_json(dest, dict(loc, state="in_progress"), root=dest.parent)

    if a.strict_resume:
        retry(lambda: h.verify_repo(repo, a.visibility), a.retries)
    elif resume_pack:
        try:
            retry(lambda: h.verify_repo(repo, a.visibility), a.retries)
        except Exception as exc:
            if repo_missing(exc):
                raise RelayError(2, "Compression requires pack mode") from None
            raise
    else:
        # Check local metadata before permitting a remote mutation.
        candidate = plan(loc, root, sources, a)
        validate(candidate, loc).encode(redactor)
        save_locator()
        created = h.prepare(repo, a.visibility)
    tree = _files(h, repo, a.retries)
    require(
        not a.strict_resume or control in tree,
        "Original manifest missing. Cannot resume",
        5,
    )

    if control in tree:
        require(a.resume, "Transfer already exists")
        m, sha = fetch(
            h, loc, a.locator[1] if a.locator else None, retries=a.retries, tree=tree
        )
        redactor.check(m)
        _check_resume(a, m, root, sources, tree)
        if a.dry_run:
            return dict(
                summary(m, tree),
                dry_run=True,
                would_consume_files=list(sources) if a.consume else [],
            )
        if dest and m["state"] == "complete":
            # Preserve the verified digest even if a subsequent consume fails.
            write_json(dest, receipt(m, sha), root=dest.parent)
        elif a.strict_resume or resume_pack:
            save_locator()
    else:
        require(sources, "Missing source", 7)
        require(
            not any(n.startswith(prefix + "data/") for n in tree),
            "Unowned data already exists",
        )
        require(not resume_pack, "Compression requires pack mode", 2)
        m = candidate
        record_boilerplate(a, h, loc, m, tree, created)
        sha = checkpoint(a, h, redactor, loc, m)
    sha, consumed = _upload_volumes(a, h, redactor, loc, m, sha, folder, sources)
    require(m["state"] == "complete", "Incomplete push", 7)
    result = receipt(m, sha)
    redactor.check(result)
    if a.receipt_out:
        write_json(dest, result, root=dest.parent)
    return dict(result, consumed_files=consumed)


def clean(a, h, loc, r=None, expected=None, *, mirror=None, snapshots=None):
    result = dict(
        **loc,
        dry_run=getattr(a, "dry_run", False) or not a.yes,
        repo_deleted=False,
        files_deleted=False,
        degraded=False,
        deleted_paths=[],
        deleted_count=0,
        partial_deletion=False,
    )
    try:
        return _clean(a, h, loc, r, expected, result, mirror, snapshots)
    except OPERATION_ERRORS as exc:
        error = classify_error(exc)
        count = result["deleted_count"]
        message = str(error)
        if count:
            message += f" (deleted_count={count})"
        data = dict(error.data or {}, **result)
        raise RelayError(error.exit_code, message, data=data) from exc


def _clean_inventory(a, h, loc, r, expected, mirror):
    repo = loc["repo_id"]
    prefix = loc["remote_prefix"]
    control = prefix + "manifest.json"
    initial = _files(h, repo, a.retries)
    snapshot = tree_snapshot(initial, prefix)
    m = sha = None
    if control in initial:
        m, sha = fetch(
            h, loc, r, retries=a.retries, mirror=mirror, tree=initial, code=8
        )
        require(not expected or sha == expected, "Manifest changed after pull")
        parts = {p["remote_path"]: p for p in m["parts"] if p["state"] == "uploaded"}
        retry(lambda: h.verify_repo(repo, m["visibility"]), a.retries)
    else:
        require(
            getattr(a, "force_no_manifest", False)
            and a.endpoint in SITES
            and a.yes
            and not r
            and not expected,
            "Missing manifest",
            8 if getattr(a, "force_no_manifest", False) else 5,
        )
        # Explicit orphan cleanup has no manifest. Pin the numeric targets and
        # their listed hashes here, never admitting new paths on a later listing.
        parts = {}
        for n, item in initial.items():
            match = re.fullmatch(
                re.escape(prefix)
                + r"data/parts/([0-9]{6})\.(?:part|tar(?:\.gz|\.zst)?)",
                n,
            )
            if match:
                parts[n] = {
                    "index": int(match[1]),
                    "remote_path": n,
                    "state": "uploaded",
                    "size_bytes": item.size,
                    "sha256": (getattr(item, "sha256", None) or "").lower(),
                }

    return m, sha, parts, snapshot


def _repo_eligibility(a, h, loc, m, tree, remaining):
    repo = loc["repo_id"]
    control = loc["remote_prefix"] + "manifest.json"
    if a.files_only:
        return "FILES_ONLY", None
    if m is None or getattr(a, "force_no_manifest", False):
        return "NO_VERIFIED_MANIFEST", None
    if (
        loc["repo_mode"] != "ephemeral"
        or repo.split("/")[1] != "ms-relay-" + loc["transfer_id"]
    ):
        return "SHARED_REPOSITORY", None
    baseline = m.get("initial_boilerplate")
    if not isinstance(baseline, list):
        return "NO_INITIAL_BOILERPLATE", None
    extra = {n: tree[n] for n in tree.keys() - remaining - {control}}
    if not extra.keys() <= BOILERPLATE:
        return "FOREIGN_FILES", None
    verified = boilerplate(h, repo, extra, a.retries)
    if baseline != verified or any(type(b["size_bytes"]) is not int for b in baseline):
        return "BOILERPLATE_CHANGED", verified
    return None, verified


def _object_ids(item):
    lfs = getattr(item, "lfs", None)
    return (
        getattr(item, "sha256", None),
        getattr(item, "blob_id", None),
        getattr(item, "etag", None),
        getattr(item, "oid", None),
        lfs.get("oid") if isinstance(lfs, dict) else getattr(lfs, "oid", None),
    )


def _file_snapshot(item):
    return (
        item.size,
        *_object_ids(item),
        getattr(item, "revision", None),
        getattr(item, "commit_id", None),
        getattr(item, "version_id", None),
        getattr(item, "last_modified", None),
    )


def _strong_identifier(value, *, etag=True):
    # Keep all metadata in snapshots, but only trust bare IDs shaped like digests.
    if not isinstance(value, str):
        return False
    if len(value) in (32, 40, 64) and re.fullmatch(r"[0-9a-fA-F]+", value):
        return True
    # Strong entity tags are quoted. Exclude empty, wildcard and weak tags.
    return etag and value != '"*"' and bool(re.fullmatch(r'"[!#-~]+"', value))


def _needs_readback(item):
    # A repository revision alone does not identify an individual object.
    sha, blob, etag, oid, lfs_oid = _object_ids(item)
    if isinstance(sha, str) and valid_sha(sha.lower()):
        return False
    return not _strong_identifier(etag) and not any(
        _strong_identifier(value, etag=False) for value in (blob, oid, lfs_oid)
    )


def tree_snapshot(tree, prefix):
    snapshot = {}
    for name, item in tree.items():
        check_listing_path(name)
        if name.startswith(prefix):
            snapshot[name] = _file_snapshot(item)
    return snapshot


@dataclass
class _DeletionPlan:
    """Pin one transfer scope, removing only paths confirmed absent after a call."""

    options: object
    hub: Hub
    loc: dict
    parts: dict
    snapshot: dict
    manifests: set | None  # None only for explicit orphan cleanup.
    result: dict
    folder: Path | None = None
    baseline: list | None = None
    current: dict = field(init=False, repr=False)

    @property
    def remaining(self):
        # Parts absent on entry may have been deleted by an interrupted run.
        return self.parts.keys() & self.snapshot.keys()

    @property
    def control(self):
        return self.loc["remote_prefix"] + "manifest.json"

    @property
    def paths(self):
        return sorted(self.remaining) + (
            [self.control] if self.control in self.snapshot else []
        )

    def _verify_inventory(self, tree, message):
        if self.snapshot == tree_snapshot(tree, self.loc["remote_prefix"]):
            return
        # A later listing can contradict an earlier, empty batch confirmation.
        if self.result.get("deleted_count"):
            self.result.update(files_deleted=False, partial_deletion=True)
        raise RelayError(8, message)

    def verify(self, tree, names=None):
        """Verify everything initially and the next batch before advancing."""
        repo = self.loc["repo_id"]
        self._verify_inventory(tree, "Deletion scope changed")
        if names is None:
            names = sorted(self.remaining)
        for name in names:
            _verify_remote_part(
                self.options,
                self.hub,
                repo,
                self.parts[name],
                tree,
                code=8,
                folder=self.folder,
            )
        if self.control in self.snapshot:
            expected = (
                next(iter(self.manifests))
                if self.manifests and len(self.manifests) == 1
                else None
            )
            raw = _read(self.hub, repo, self.control, self.options.retries, expected)
            sha = digest(raw)
            _check_manifest_listing(self.control, raw, sha, tree, 8)
            require(
                self.manifests and sha in self.manifests,
                "Manifest changed before deletion",
            )
            # A rollback journal includes older checkpoints. Once selected,
            # even a hashless control file must keep the same contents.
            self.manifests = {sha}
        # A hashless readback can take hours. Recheck all listed identities,
        # including the manifest and the parts waiting for a later batch.
        current = _files(self.hub, repo, self.options.retries)
        self._verify_inventory(
            current, "Repository changed during deletion verification"
        )
        self.current = current

    def _before_dispatch(self, paths):
        # A same-size swap can survive the listing at the end of preflight.
        # Rehash unidentifiable objects in this dispatch and fence the reads
        # with another inventory comparison before sending a destructive call.
        weak = [n for n in paths if _needs_readback(self.current[n])]
        if not weak and not (
            self.control in self.current and _needs_readback(self.current[self.control])
        ):
            return
        if self.baseline and any(n in BOILERPLATE for n in weak):
            extra = {b["path"]: self.current[b["path"]] for b in self.baseline}
            actual = boilerplate(
                self.hub, self.loc["repo_id"], extra, self.options.retries
            )
            require(actual == self.baseline, "Boilerplate changed before deletion")
        self.verify(self.current, [n for n in weak if n in self.parts])

    def authorize(self, snapshots):
        # Pin all deletion decisions, including byte proofs absent from the
        # provider listing. Progress mutates neither the paths nor this snapshot.
        site = self.loc["site"]
        action = "repo_delete" if self.result["delete_repo"] else "files_only"
        authorization = (
            action,
            tuple(self.result["paths"]),
            self.snapshot.copy(),
            self.baseline,
        )
        if self.result["dry_run"]:
            snapshots[site] = authorization
        else:
            require(
                snapshots.get(site) == authorization,
                "Deletion plan changed after preflight",
            )

    def _confirmed(self, deleted):
        for name in deleted:
            del self.snapshot[name]
        confirmed = self.result["deleted_paths"]
        confirmed.extend(deleted)
        pending = self.remaining or self.control in self.snapshot
        self.result.update(
            deleted_count=len(confirmed),
            partial_deletion=bool(confirmed and pending),
            files_deleted=bool(confirmed and not pending),
        )
        self.result.pop("unconfirmed_paths")
        self.result.pop("deletion_unconfirmed")

    def delete_repo_once(self):
        paths = sorted(self.snapshot)
        self._before_dispatch(paths)
        self.result.update(deletion_unconfirmed=True, unconfirmed_paths=paths)
        failure = None
        try:
            self.hub.delete_repo(self.loc["repo_id"])
        except Exception as exc:
            if is_interrupted(exc):
                raise
            if forbidden(exc, structured_only=True):
                self._confirmed([])  # A definitive refusal permits file fallback.
                self.result["repo_error"] = error_details(classify_error(exc))
                return False
            failure = exc
        try:
            self._confirm_absence()
        except OPERATION_ERRORS as exc:
            self.result["confirmation_error"] = error_details(classify_error(exc))
            if failure is None or is_interrupted(exc):
                raise
        else:
            self._confirmed(paths)
            self.result.update(repo_deleted=True, files_deleted=True)
        # Confirmation is a separate operation, never the cause of the lost ACK.
        if failure is not None:
            raise failure
        return True

    def _confirm_absence(self):
        try:
            self.hub.verify_repo(self.loc["repo_id"], self.loc["visibility"])
        except Exception as exc:
            if repo_missing(exc):
                return
            raise
        raise RelayError(7, "Deleted repository is still accessible")

    def _check_final_inventory(self, current, deleted):
        # Even a missing manifest cannot prove completion if a payload returned.
        if not deleted or deleted != self.paths:
            return
        expected = self.snapshot.copy()
        for name in deleted:
            del expected[name]
        if expected != tree_snapshot(current, self.loc["remote_prefix"]):
            self.result["partial_deletion"] = True
            raise RelayError(8, "Repository changed during final file deletion")

    def _delete_batch(self, batch):
        repo = self.loc["repo_id"]
        self._before_dispatch(batch)
        self.result.update(deletion_unconfirmed=True, unconfirmed_paths=batch)
        failure = None
        try:
            self.hub.delete_files(repo, batch)
        except Exception as exc:
            if is_interrupted(exc):
                raise
            failure = exc
        try:
            current = _files(self.hub, repo, self.options.retries)
            deleted = [name for name in batch if name not in current]
            self._check_final_inventory(current, deleted)
        except OPERATION_ERRORS as exc:
            self.result["confirmation_error"] = error_details(classify_error(exc))
            if failure is None or is_interrupted(exc):
                raise
            current = None
        if current is None:
            raise failure
        # Matching length and repository revision cannot prove that a surviving
        # object is the one we tried to delete. Keep the lost ACK unresolved.
        unconfirmed = [
            n
            for n in batch
            if n in current
            and (
                _needs_readback(current[n])
                or _file_snapshot(current[n]) != self.snapshot[n]
            )
        ]
        self._confirmed(deleted)
        if unconfirmed:
            self.result.update(deletion_unconfirmed=True, unconfirmed_paths=unconfirmed)
            if failure is not None:
                raise failure
            raise RelayError(8, "Cannot confirm identity of surviving path")
        if failure is not None and (
            self.manifests is not None
            or not deleted
            or classify_error(failure).exit_code != 6
        ):
            raise failure
        require(deleted, "No deletion progress", 7)
        require(
            self.manifests is None or len(deleted) == len(batch),
            "Partial batch deletion",
            7,
        )
        return current

    def delete_batches(self):
        batch = sorted(self.remaining)[:100]
        while batch:
            current = self._delete_batch(batch)
            batch = sorted(self.remaining)[:100]
            self.verify(current, batch)
        if self.control in self.snapshot:
            self._delete_batch([self.control])


def _delete_repository(a, plan, url):
    result = plan.result
    if plan.delete_repo_once():
        return True
    if a.strict_delete:
        result.update(skip_reason="DELETE_DATASET_FORBIDDEN", manual_delete_url=url)
        raise RelayError(3, f"Repository deletion forbidden. {url}")
    result.update(
        paths=plan.paths,
        delete_repo=False,
        degraded=True,
        degrade_reason="DELETE_DATASET_FORBIDDEN",
        manual_delete_url=url,
    )
    print(
        "WARNING: repository deletion forbidden. Clearing files only. LFS history may still consume quota.",
        file=sys.stderr,
    )
    return False


def _clean(a, h, loc, r, expected, result, mirror, snapshots):
    repo = loc["repo_id"]
    prefix = loc["remote_prefix"]
    m, sha, parts, snapshot = _clean_inventory(a, h, loc, r, expected, mirror)
    plan = _DeletionPlan(
        a, h, m or loc, parts, snapshot, {sha} if sha else None, result
    )
    if sha:
        payloads = {n for n in snapshot if n.startswith(prefix + "data/")}
        require(payloads == plan.remaining, "Foreign or changed payloads during clean")

    # Preview and execution run the same full preflight, even for files-only.
    tree = _files(h, repo, a.retries)
    reason, plan.baseline = _repo_eligibility(a, h, loc, m, tree, plan.remaining)
    plan.verify(tree)
    result.update(delete_repo=not reason, paths=plan.paths if reason else sorted(tree))
    if snapshots is not None:
        plan.authorize(snapshots)
    url = f"{loc['endpoint']}/datasets/{repo}/settings"
    if reason:
        result.update(skip_reason=reason, manual_delete_url=url)
        if a.strict_delete and not a.files_only:
            raise RelayError(8, f"Repository deletion blocked ({reason}) {url}")
    if result["dry_run"]:
        return result
    if not reason:
        if _delete_repository(a, plan, url):
            return result
        plan.verify(_files(h, repo, a.retries))
    plan.delete_batches()
    return result


class _UnreapedDownload(RelayError):
    """Leave the private directory untouched if the OS cannot stop the child."""

    unreaped = True


def _unreaped(error):
    return cleanup_flags(error).get("unreaped", False)


def _only_cancelled(exc):
    return (
        isinstance(exc, CancelledError)
        and not is_interrupted(exc)
        and not integrity_failure(exc)
        and not cleanup_flags(exc)
    )


@contextlib.contextmanager
def _collect_download_error(failures):
    """Defer propagation until all workers and resources have been accounted for."""
    try:
        yield
    except BaseException as exc:  # noqa: BLE001 - preserve interrupts through teardown
        failures.append(exc)


@contextlib.contextmanager
def _attempt_folder(parent):
    folder = checked(tempfile.mkdtemp(dir=parent), root=parent)
    created = folder.stat()
    primary = None
    try:
        yield folder
    except BaseException as exc:
        primary = exc
        raise
    finally:
        # Never race a possibly live writer or retry against its directory.
        if not _unreaped(primary):
            try:
                checked(folder, root=parent or folder)
                require(
                    os.path.samestat(created, folder.stat()),
                    "Download directory changed",
                )
                shutil.rmtree(folder)
            except OPERATION_ERRORS as failure:
                cleanup_failure(None if _only_cancelled(primary) else primary, failure)


def _payload_bytes(folder, remote_path):
    # SDK single-stream partial, final file, or parallel range chunks. The
    # parallel merge duplicates those chunks and must not count as new traffic.
    target = folder / remote_path
    ranges = re.compile(re.escape(target.name) + r"_\d+_\d+$")
    total = 0
    try:
        for entry in target.parent.iterdir():
            if entry.name in (
                target.name,
                target.name + ".incomplete",
            ) or ranges.fullmatch(entry.name):
                try:
                    total += entry.stat().st_size
                except FileNotFoundError:
                    pass  # Concurrent SDK rename.
    except FileNotFoundError:
        pass
    return total


def _wait_for_download(wait, folder, remote_path, part, timeout, interval):
    """Return False on a stall. Never move the high-water mark backwards."""
    expected = part["size_bytes"]
    high = 0
    deadline = time.monotonic() + timeout
    verifying = False
    step = min(interval, timeout / 4)
    while not wait(min(step, max(0, deadline - time.monotonic()))):
        now_t = time.monotonic()
        if not verifying:
            size = _payload_bytes(folder, remote_path)
            if size > high:
                high = size
                verifying = expected > 0 and size >= expected
                # Start a single, non-renewable window for SDK verification.
                deadline = now_t + (2 * timeout if verifying else timeout)
        if now_t >= deadline:
            return False
    return True


def _receive_part(h, repo, name, folder, part, code):
    path = checked(h.download(repo, name, folder, part), root=folder)
    require(matches(path, part), f"Download verification failed: {name}", code)
    return path


def _release_download_link(path):
    # exclusive_publish uses a hard link when available and a rename otherwise.
    # Drop the private name now, even if removing the directory later fails.
    try:
        path.unlink(missing_ok=True)
    except (OSError, RelayError, KeyboardInterrupt) as exc:
        cleanup_failure(None, exc)


def _record_child_failure(status, exc):
    error = classify_error(exc)
    if is_interrupted(exc):
        status[3] = 1
    if len(status) >= 6 and error.unresolved_cleanup:
        status[4] = 1
        if _unreaped(error):
            status[5] = 1
    # A blocked close can leave the parent with only the first observation.
    if status[0] != ExitCode.INTEGRITY:
        status[0] = error.exit_code
    return error.data or {}


@contextlib.contextmanager
def _download_temp_root(folder):
    """Keep SDK setup inside the parent's attempt even if the child is killed."""
    saved = {name: os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP")}
    cached = tempfile.tempdir
    try:
        tempfile.tempdir = str(folder)
        os.environ.update(dict.fromkeys(saved, tempfile.tempdir))
        yield
    finally:
        tempfile.tempdir = cached
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _publish_child_download(hub, repo, name, folder, part, status):
    # Include our own hash pass in the bounded verification window.
    try:
        path = _receive_part(hub, repo, name, folder, part, 7)
        exclusive_publish(path, folder / "verified")
        _release_download_link(path)
    except OPERATION_ERRORS as exc:
        _record_child_failure(status, exc)
        raise
    finally:
        # A watchdog kill during close must not look like an ordinary
        # transport stall eligible for mirror failover.
        status[1] = ExitCode.TRANSIENT


def _download_child(settings, repo, name, folder, part, range_workers):
    # Spawn passes settings over a private pipe, never in argv or a temp file.
    # SDK diagnostics must not bypass the parent's redaction or JSON protocol.
    network, site, token, timeout = settings
    status = part.get("_status", bytearray(6))

    def mark_integrity():
        status[0] = ExitCode.INTEGRITY

    # Limit range workers for injected clients in this private process.
    # Strict native SDK downloads disable parallel ranges at the manager.
    if range_workers:
        os.environ["MODELSCOPE_DOWNLOAD_PARALLEL_WORKERS"] = str(range_workers)
        os.environ["MODELSCOPE_DOWNLOAD_PART_SIZE_MB"] = "32"
    with (
        _download_temp_root(folder),
        open(os.devnull, "w") as sink,
        contextlib.redirect_stdout(sink),
        contextlib.redirect_stderr(sink),
    ):
        try:
            resolved = ResolvedSite(site=site, token=token, network=network)
            with (
                network_isolation(network),
                managed_hub(
                    Hub(resolved, timeout, on_integrity=mark_integrity), {}
                ) as hub,
            ):
                _publish_child_download(hub, repo, name, folder, part, status)
            status[1] = 0
        except OPERATION_ERRORS as exc:
            data = _record_child_failure(status, exc)
            close = data.get("close_errors")
            status[1] = ExitCode[close[0]["class"]] if close else 0
            if data.get("cleanup_error"):
                status[2] = ExitCode[data["cleanup_error"]["class"]]
            raise SystemExit(int(status[0])) from exc


def _reap_download(process):
    failures, stop_errors = [], []
    for stop, seconds in ((process.terminate, 2), (process.kill, 5)):
        with _collect_download_error(failures):
            if not process.is_alive():
                break
            try:
                stop()
            except OSError as exc:
                # Still join a child that may have exited during termination.
                stop_errors.append(exc)
            process.join(seconds)
    alive = True
    with _collect_download_error(failures):
        alive = process.is_alive()
        if not alive:
            process.close()
    if alive:
        failures.insert(
            0,
            _UnreapedDownload(
                8, "Cannot reap download. Keeping staging.", data={"unreaped": True}
            ),
        )
    if failures:
        cleanup_failure(None, *failures, *stop_errors)
    return stop_errors


def _child_error(status, exitcode, site, integrity_code):
    # The child reports only small numeric classifications. Never deserialize
    # SDK exceptions, arbitrary messages, or credentials from the worker.
    code = status[0] or exitcode
    code = code if code in range(1, 11) else 6
    error = RelayError(integrity_code if code == 7 else code, "Hub download failed")
    if len(status) > 3 and status[3]:
        if code != ExitCode.INTEGRITY:
            error = RelayError(1, "KeyboardInterrupt")
        error.__cause__ = KeyboardInterrupt()
    if status[1]:
        close = RelayError(status[1], "Download session close failed")
        error.data = {"close_errors": [dict(error_details(close), site=site)]}
    if status[2]:
        cleanup = RelayError(status[2], "Download cleanup failed")
        record_cleanup(error, error_details(cleanup))
    if len(status) >= 6 and status[4]:
        error.data = dict(error.data or {}, unresolved_cleanup=True)
        if status[5]:
            error.data["unreaped"] = True
    return error


def _merge_download_diagnostics(error, other):
    data = other.data or {}
    if "cleanup_error" in data:
        for details in data.get("cleanup_errors", [data["cleanup_error"]]):
            record_cleanup(error, details)
    if _unreaped(other):
        error.data = dict(error.data or {}, unreaped=True)
        if "cleanup_error" not in data:
            record_cleanup(error, error_details(other))
    if data.get("close_errors"):
        if error.data is None:
            error.data = {}
        error.data.setdefault("close_errors", []).extend(data["close_errors"])
    if other.unresolved_cleanup and not error.unresolved_cleanup:
        error.data = dict(error.data or {}, unresolved_cleanup=True)


def _arbitrate_watchdog(download, watchdog):
    """A local guardrail cannot be bypassed by switching download sites."""
    if watchdog is None or _only_cancelled(watchdog):
        return download
    error, local = classify_error(download), classify_error(watchdog)
    interrupted = is_interrupted(watchdog)
    prefer_local = (
        local.exit_code == ExitCode.INTEGRITY
        or (interrupted and error.exit_code != ExitCode.INTEGRITY)
        or (local.exit_code == ExitCode.GUARDRAIL and error.exit_code in (4, 5, 6))
    )
    if prefer_local:
        data = dict(error.data or {}, download_error=error_details(error))
        error = RelayError(local.exit_code, str(local), data=data)
    elif interrupted:
        # Preserve the interrupt as well as the higher-priority integrity error.
        error = RelayError(error.exit_code, str(error), data=error.data)
    if error is not local:
        _merge_download_diagnostics(error, local)
    error.data = dict(error.data or {}, watchdog_error=error_details(local))
    if is_interrupted(download) and not interrupted and error is not download:
        error.__cause__ = download
    elif prefer_local or interrupted:
        error.__cause__ = watchdog
    elif error is not download:
        error.__cause__ = download
    return error


def _monitor_process(process, monitor, message, status, site, folder, integrity_code):
    def wait(seconds):
        process.join(seconds)
        return process.exitcode is not None

    primary = exitcode = None
    try:
        process.start()
        done = monitor(wait)
        exitcode = process.exitcode
        require(done, message, 6)
        if not exitcode and not status[0]:
            verified = checked(folder / "verified", root=folder)
            require(verified.is_file(), "Missing verified download", integrity_code)
    except BaseException as exc:  # noqa: BLE001 - propagate after reaping
        primary = exc
    # An interrupted PID read leaves open the possibility of a live writer.
    may_have_started = True
    pid_errors, failures = [], []
    with _collect_download_error(pid_errors):
        may_have_started = process.pid is not None
        if may_have_started and exitcode is None:
            exitcode = process.exitcode
    with _collect_download_error(failures):
        if may_have_started:
            failures.extend(_reap_download(process))
        else:
            process.close()
    # Keep the reaper's unreaped flag on the leading cleanup diagnostic.
    failures.extend(pid_errors)
    # Read after reaping. A cancellation or timeout can race the child's own
    # integrity check or interrupt its session teardown.
    if any(status) or exitcode:
        child = _child_error(status, exitcode, site, integrity_code)
        primary = _arbitrate_watchdog(child, primary)
    if failures:
        cleanup = classify_error(failures[0])
        if not (cleanup.data and "cleanup_error" in cleanup.data):
            record_cleanup(cleanup, error_details(cleanup))
        for secondary in failures[1:]:
            record_cleanup(cleanup, error_details(classify_error(secondary)))
        if primary is None or _only_cancelled(primary):
            primary, error = failures[0], cleanup
        else:
            error = classify_error(primary)
            _merge_download_diagnostics(error, cleanup)
        check_teardown(error, failures)
        if _unreaped(cleanup) and error.exit_code in (4, 5, 6, 10):
            # The worker may still be writing. Keep staging and block retries.
            raise RelayError(8, str(cleanup), data=error.data) from primary
        if error is not primary:
            raise error from primary
    if primary is not None:
        raise primary
    return verified


def _wait_or_cancel(wait, seconds, cancelled):
    if cancelled is None:
        return wait(seconds)
    # Keep cancellation responsive without scanning the staging directory
    # more frequently than the configured watchdog polling interval.
    deadline = time.monotonic() + seconds
    while not wait(min(0.1, seconds)):
        if cancelled.is_set():
            raise CancelledError("Pull cancelled")
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            return False
    return True


def _download_with_stall_watchdog(
    h,
    repo_id,
    remote_path,
    folder,
    part,
    stall_timeout,
    poll_interval=1.0,
    *,
    integrity_code=7,
    range_workers=None,
    cancelled=None,
):
    def monitor(wait):
        def poll(seconds):
            return _wait_or_cancel(wait, seconds, cancelled)

        return _wait_for_download(
            poll, folder, remote_path, part, stall_timeout, poll_interval
        )

    message = f"Download stalled or verification timed out for part {part['index']}"
    if isinstance(h, Hub) and h.worker is not None:
        # Never fork an SDK client or live locks from the pull thread pool.
        details = {key: part[key] for key in ("size_bytes", "sha256")}
        # One writer: primary, close, cleanup, interrupt, unresolved, unreaped.
        status = details["_status"] = multiprocessing.RawArray("B", 6)
        process = multiprocessing.get_context("spawn").Process(
            target=_download_child,
            args=(h.worker, repo_id, remote_path, folder, details, range_workers),
        )

        return _monitor_process(
            process, monitor, message, status, h.site, folder, integrity_code
        )

    return _injected_download(
        h, repo_id, remote_path, folder, part, integrity_code, monitor, message
    )


def _injected_failure(primary, watchdog):
    # A cancelled socket may surface as a generic OSError. Do not let a
    # watchdog timeout replace an independent verification failure.
    if primary is None or (
        isinstance(primary, OSError)
        and not is_interrupted(primary)
        and not cleanup_flags(primary)
        and classify_error(primary).exit_code == 1
    ):
        if not is_interrupted(watchdog):
            return watchdog
        error = classify_error(watchdog)
        if error is not watchdog:
            error.__cause__ = watchdog
        return error
    return _arbitrate_watchdog(primary, watchdog)


def _injected_download(
    h, repo_id, remote_path, folder, part, integrity_code, monitor, message
):
    # Injected clients keep their own state. Run the download in the caller
    # so it must have unwound before control can reach retry or cleanup.
    def receive():
        return _receive_part(h, repo_id, remote_path, folder, part, integrity_code)

    cancel = getattr(h, "cancel", None)
    if not cancel and isinstance(h, Hub):
        cancel = getattr(h.api, "cancel", None) or getattr(h.api, "close", None)
    cancel = cancel or getattr(h, "close", None)
    if not cancel:
        return receive()
    done = threading.Event()
    watchdog = None
    cleanup = []

    def watch():
        nonlocal watchdog
        try:
            if monitor(done.wait):
                return
            watchdog = RelayError(6, message)
        except OPERATION_ERRORS as exc:
            watchdog = exc
        with _collect_download_error(cleanup):
            cancel()

    watcher = threading.Thread(target=watch, name="ms-relay-cancel")
    watcher.start()
    primary = None
    try:
        path = receive()
    except BaseException as exc:  # noqa: BLE001 - propagate after joining the watchdog
        primary = exc
    finally:
        done.set()
        with _collect_download_error(cleanup):
            watcher.join()
    if watchdog is not None:
        primary = _injected_failure(primary, watchdog)
    if cleanup:
        cleanup_failure(None if _only_cancelled(primary) else primary, *cleanup)
    if primary is not None:
        raise primary
    return path


def _check_destination(root, files):
    """Only manifest paths and their ancestors belong to an unmerged pull."""
    if not root.exists():
        return
    targets = {root / f["relpath"] for f in files}
    parents = {root}
    for path in targets:
        parent = path.parent
        while parent not in parents:
            parents.add(parent)
            parent = parent.parent
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            if path == root / STAGE:
                checked(path, root=root)
                require(path.is_dir(), "Unsafe staging directory")
            elif path in parents:
                checked(path, root=root)
                require(path.is_dir(), "Non-directory destination ancestor")
                pending.append(path)
            else:
                require(
                    path in targets,
                    "DEST contains unrelated files or directories. Use --merge to preserve them.",
                )


@dataclass
class PullAttempt:
    mirror: dict
    restoring: bool = False
    cancelled: threading.Event = field(default_factory=threading.Event)


def clean_after_pull(result, cleanup, *args):
    """Retain the verified restore and its routing details on cleanup failure."""
    try:
        result["clean"] = cleanup(*args)
    except OPERATION_ERRORS as exc:
        error = classify_error(exc)
        result["clean"] = dict(error.data or {}, error=error_details(error))
        raise RelayError(error.exit_code, str(error), data=result) from exc


def pull(a, h, loc, r, persistent_root, credentials, *, attempt=None):
    m, sha = fetch(
        h, loc, r, retries=a.retries, mirror=attempt.mirror if attempt else None
    )
    require(m["state"] == "complete" or a.allow_incomplete, "Incomplete transfer", 7)
    root = checked(a.dest)
    require(
        persistent_root is None or root == persistent_root,
        "Persistent destination changed",
    )
    require(not root.exists() or root.is_dir(), "Destination must be a directory")
    require(
        not any(root / f["relpath"] in credentials for f in m["files"]),
        "Pull would overwrite a protected credential path",
    )
    if not a.merge and not a.overwrite:
        _check_destination(root, m["files"])
    base = checked(a.tmp_dir) if a.tmp_dir else checked(root / STAGE, root=root)
    require(
        not base.is_relative_to(root) or base == root / STAGE,
        "Staging must be separate from payloads",
    )
    key = loc["transfer_id"]
    if attempt:
        key = h.site + "\0" + key
    stage_id = "staging-" + digest(key.encode())[:16]
    dest = os.path.normcase(str(root.resolve()))
    version = digest(f"{sha}\0{dest}".encode("utf8", "surrogatepass"))[:32]
    stage = checked(base / stage_id / version, root=base)
    require(
        not root.is_relative_to(stage)
        and (base == root / STAGE or not stage.is_relative_to(root)),
        "Staging overlaps destination",
    )
    result = {}
    with staging_lock(stage, operation="pull", result=result):
        result.update(_pull_locked(a, h, m, sha, root, stage, attempt))
        if a.clean and not attempt:
            clean_after_pull(result, clean, a, h, loc, r, sha)
    return result


def _pull_plan(a, m, root, stage):
    parts = m["parts"]
    skip = set()
    records = {}
    wanted = set()
    for f in m["files"]:
        name = f["relpath"]
        path = output_path(root, name)
        if not f["sha256"] or not all(
            parts[i]["state"] == "uploaded" for i in f["part_indices"]
        ):
            continue
        records[name] = f
        if matches(path, f):
            skip.add(name)
        else:
            if path.exists():
                if a.merge and not a.overwrite:
                    raise RelayError(
                        8,
                        f"Merge conflict: destination file already exists with different content: {name}",
                    )
                require(a.overwrite, "Different destination file exists")
            wanted.update(f["part_indices"])
    paths = {i: checked(stage / f"{i:06d}", root=stage) for i in sorted(wanted)}
    require(
        all(
            not p.exists() or p.is_file() and p.stat().st_nlink == 1
            for p in paths.values()
        ),
        "Unsafe staging file",
    )

    return records, paths, skip


def stage_part(
    a, h, repo, p, stage, path, *, attempt=None, cancelled=None, on_publish=None
):
    if attempt:
        cancelled = attempt.cancelled

    def download():
        if cancelled and cancelled.is_set():
            raise CancelledError("Pull cancelled")
        with _attempt_folder(stage) as folder:
            file = _download_with_stall_watchdog(
                h,
                repo,
                p["remote_path"],
                folder,
                p,
                a.stall_timeout,
                cancelled=cancelled,
                range_workers=a.workers if a.cmd == "replicate" else None,
            )
            checked(file, root=folder)
            frozen = identity(file.stat())
            checked(path, root=stage)
            exclusive_publish(file, path)
            if on_publish is not None:
                on_publish(path, frozen, file)
            _release_download_link(file)
            return frozen

    # A v2 pull must not hide corruption behind a later transport failure.
    return retry(download, a.retries, corrupt=attempt is None, cancelled=cancelled)


def _owned_links(stage, path, info, temporary):
    if info.st_nlink == 1:
        return True
    # If both unlink and rmtree failed, the second name must be the private
    # download we just published. Never accept an unrelated extra hard link.
    if info.st_nlink != 2 or not temporary:
        return False
    source = checked(temporary[path], root=stage)
    return source.exists() and os.path.samestat(info, source.stat())


def _clear_owned(stage, owned, primary=None, temporary=None):
    failures = []
    for path, frozen in owned.items():
        with _collect_download_error(failures):
            checked(path, root=stage)
            info = path.stat()
            require(
                identity(info) == frozen and _owned_links(stage, path, info, temporary),
                "Pull staging file changed",
            )
            path.unlink()
    if failures:
        cleanup_failure(primary, *failures)


def _wait_for_parts(pending):
    while pending:
        # An unbounded wait can prevent Windows from delivering Ctrl-C.
        done, pending = wait(pending, timeout=0.1, return_when=FIRST_EXCEPTION)
        if any(job.exception() is not None for job in done):
            return False
    return True


def _raise_part_failures(failures):
    # Worker order is stable. Integrity takes precedence over every other
    # failure, and a peer-eligible error never masks a local failure.
    def priority(item):
        code = item[2].exit_code
        return (code != 7, not is_interrupted(item[1]), code in (4, 5, 6))

    classified = [(i, exc, classify_error(exc)) for i, exc in failures]
    unreaped = [i for i, exc in failures if _unreaped(exc)]
    _, primary, error = min(classified, key=priority)
    for _, _, other in classified:
        if other is not error:
            _merge_download_diagnostics(error, other)
    if unreaped:
        error.data = dict(error.data or {}, unreaped=True, unreaped_workers=unreaped)
        if "cleanup_error" not in error.data:
            record_cleanup(error, error_details(error))
    if error is primary or not error.data:
        raise primary
    raise error from primary


def _run_part_workers(workers, paths, get, cancelled, *, interrupted=None):
    jobs = {}
    pool_failures = []
    completed = False
    with (
        _collect_download_error(pool_failures),
        ThreadPoolExecutor(max_workers=workers) as pool,
    ):
        try:
            for i in paths:
                if cancelled.is_set():
                    break
                jobs[i] = pool.submit(get, i)
            completed = _wait_for_parts(list(jobs.values()))
        finally:
            # Signal running watchdogs before executor shutdown joins them.
            if not completed:
                cancelled.set()
                for job in jobs.values():
                    job.cancel()
    failures = [(None, exc) for exc in pool_failures]
    for index, job in jobs.items():
        if not job.cancelled():
            failure = job.exception()
            if failure is not None and not _only_cancelled(failure):
                failures.append((index, failure))
    if failures:
        # The winning integrity error can come from a different worker.
        if interrupted is not None and any(is_interrupted(exc) for _, exc in failures):
            interrupted.set()
        _raise_part_failures(failures)
    if cancelled.is_set():
        raise CancelledError("Pull cancelled")


def _pull_parts(a, h, m, stage, paths, attempt):
    cancelled = attempt.cancelled if attempt else threading.Event()
    interrupted = threading.Event()
    owned, temporary = {}, {}
    lock = threading.Lock()

    def published(path, frozen, file):
        with lock:
            owned[path] = frozen
            temporary[path] = file

    def get(i):
        try:
            p, path = m["parts"][i], paths[i]
            if path.exists():
                require(matches(path, p), "Unrecognized staging file")
                return  # A previous operation owns this verified cache entry.
            stage_part(
                a,
                h,
                m["repo_id"],
                p,
                stage,
                path,
                attempt=attempt,
                cancelled=cancelled,
                on_publish=published,
            )
        except BaseException:
            cancelled.set()
            raise

    try:
        _run_part_workers(a.workers, paths, get, cancelled, interrupted=interrupted)
    except BaseException as exc:
        # Preserve v1's resumable cache on ordinary download failures.
        cleanup = cleanup_flags(exc)
        if not a.keep_staging and (
            attempt
            or cleanup
            or interrupted.is_set()
            or is_interrupted(exc)
            or not isinstance(exc, Exception)
        ):
            _clear_owned(stage, owned, exc, temporary)
        raise
    return owned


def _pull_locked(a, h, m, sha, root, stage, attempt):
    parts = m["parts"]
    records, paths, skip = _pull_plan(a, m, root, stage)
    owned = _pull_parts(a, h, m, stage, paths, attempt)
    result = {}
    try:
        if attempt:
            attempt.restoring = True
        restore(root, parts, records, paths, skip, m["compress"], a.overwrite)
        require(
            all(matches(output_path(root, n), f) for n, f in records.items()),
            "Final verification failed",
            7,
        )
        if os.name != "nt":
            for name, f in records.items():
                if name not in skip and not f["mode"] & 0o400:
                    output_path(root, name).chmod(f["mode"])
        result.update(
            receipt(m, sha),
            restored=len(records) - len(skip),
            skipped=len(skip),
            state=m["state"],
        )
    except BaseException as exc:
        if not a.keep_staging:
            _clear_owned(stage, owned, exc)
        raise
    if not a.keep_staging:
        try:
            _clear_owned(stage, owned)
        except RelayError as error:
            error.data = dict(result, **(error.data or {}))
            raise
    return result


def _list_transfers(a, h, c, redactor):
    repo = repo_name(a.repo or c.default_repo)
    tree = _files(h, repo, a.retries)
    items = []
    for n in sorted(tree):
        match = re.fullmatch("relays/([a-z0-9][a-z0-9._-]{3,63})/manifest.json", n)
        if match:
            try:
                shared_loc = location(h.site, repo, match[1], True)
                redactor.check(shared_loc)
                m, _ = fetch(h, shared_loc, retries=a.retries, tree=tree)
                items.append(summary(m, tree))
            except RelayError as exc:
                if is_interrupted(exc) or exc.exit_code not in (7, 8):
                    raise
                items.append(
                    {
                        "transfer_id": match[1],
                        "state": "error",
                        "error": exc.error_class.value,
                    }
                )
    return {"site": h.site, "repo_id": repo, "transfers": items}


def run(a, h, c, redactor, local=None):
    if a.cmd == "doctor":
        import requests

        with requests.Session() as session:
            bypass = (
                not session.trust_env
                and not session.proxies
                and not urllib.request.getproxies()
            )
        return {
            "sdk": {
                n: importlib.metadata.version(n)
                for n in ("modelscope", "modelscope-hub")
            },
            "site": h.site,
            "endpoint": SITES[h.site],
            "username": h.user,
            "network": c.network,
            "proxy_bypassed": bypass,
            "token_source": c.source,
            "authenticated": True,
            "zstd": bool(zstd_backend()),
        }
    if a.cmd == "push":
        return push(a, h, c, redactor, local)
    if a.cmd == "ls":
        return _list_transfers(a, h, c, redactor)
    loc, r = target(a, h, c)
    redactor.check(loc)
    if a.cmd == "clean":
        return clean(a, h, loc, r)
    if a.cmd == "pull":
        return pull(a, h, loc, r, *local)
    tree = _files(h, loc["repo_id"], a.retries)
    m, _ = fetch(h, loc, r, retries=a.retries, tree=tree)
    return summary(m, tree)
