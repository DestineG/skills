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
from .errors import RelayError, classify_error, forbidden, require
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
from .hub import Hub, retry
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
from .packer import push_lock, restore, volume, zstd_backend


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


def _read(h, repo, path, retries):
    return retry(lambda: h.read(repo, path), retries)


def _files(h, repo, retries, *, uploaded=None):
    def listing():
        tree = h.files(repo)
        if uploaded is not None:
            require(present(uploaded, tree), "Uploaded part not confirmed", 7)
        return tree

    return retry(listing, retries, corrupt=uploaded is not None)


def fetch(h, loc, r=None, *, retries=3, mirror=None, complete=False):
    raw = _read(h, loc["repo_id"], loc["remote_prefix"] + "manifest.json", retries)
    sha = digest(raw)
    if r is not None:
        require(sha == r["manifest_sha256"], "Receipt hash mismatch")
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


def _verify_remote_part(a, h, repo, p, tree, *, code, folder=None):
    name = p["remote_path"]
    require(
        p["state"] == "uploaded" and valid_sha(p["sha256"]) and present(p, tree),
        f"Unconfirmed or changed remote part: {name}",
        code,
    )
    if getattr(tree[name], "sha256", None):
        return

    # A part can exceed the manifest read limit. Hash a fresh download on disk.
    def readback():
        with _attempt_folder(folder) as tmp:
            disk_check(tmp, p["size_bytes"])
            _download_with_stall_watchdog(
                h,
                repo,
                name,
                tmp,
                p,
                getattr(a, "stall_timeout", 180.0),
                integrity_code=code,
                range_workers=a.workers if a.cmd == "replicate" else None,
            )

    retry(readback, a.retries)


def summary(m, tree):
    uploaded = []
    missing = []
    for p in m["parts"]:
        (uploaded if p["state"] == "uploaded" and present(p, tree) else missing).append(
            p["index"]
        )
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
    return dict({k: m[k] for k in keys}, uploaded_parts=uploaded, missing_parts=missing)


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


def receipt_destination(path, config):
    if path:
        dest = checked(path)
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
    if created and loc["repo_mode"] == "ephemeral":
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


def upload_stage(a, loc):
    base = checked(a.tmp_dir or tempfile.gettempdir())
    identity = "\0".join(
        loc[key] for key in ("site", "repo_id", "remote_prefix", "transfer_id")
    )
    return checked(
        base / (".ms-relay-push-" + digest(identity.encode())[:16]), root=base
    )


def checkpoint(a, h, redactor, loc, m, *, journal=None):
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
    if journal is not None:
        journal.add(sha)
    retry(lambda: h.upload(repo, control, raw, m["visibility"]), a.retries)
    require(_read(h, repo, control, a.retries) == raw, "Checkpoint not confirmed", 7)
    return sha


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
    with push_lock(folder):
        return _push_locked(a, h, redactor, loc, root, sources, folder, dest)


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
    for f in m["files"]:
        if a.consume and f["relpath"] in sources:
            ends.setdefault(f["part_indices"][-1], []).append(f)
    for p in m["parts"]:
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
            for i in sorted({i for f in group for i in f["part_indices"]}):
                _verify_remote_part(
                    a, h, repo, m["parts"][i], live, code=7, folder=folder
                )
            require(
                digest(_read(h, repo, control, a.retries)) == sha,
                "Checkpoint changed",
                7,
            )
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
            if classify_error(exc).exit_code == 5:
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
        m, sha = fetch(h, loc, a.locator[1] if a.locator else None, retries=a.retries)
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


def clean(a, h, loc, r=None, expected=None, *, mirror=None):
    result = dict(
        **loc,
        dry_run=getattr(a, "dry_run", False) or not a.yes,
        repo_deleted=False,
        files_deleted=False,
        degraded=False,
        deleted_count=0,
        partial_deletion=False,
    )
    try:
        return _clean(a, h, loc, r, expected, result, mirror)
    except (Exception, KeyboardInterrupt) as exc:
        error = classify_error(exc)
        count = result["deleted_count"]
        result["partial_deletion"] = 0 < count < len(result.get("paths", ()))
        message = str(error)
        if count:
            message += f" (deleted_count={count})"
        raise RelayError(error.exit_code, message, data=result) from exc


def _clean_inventory(a, h, loc, r, expected, mirror):
    repo = loc["repo_id"]
    prefix = loc["remote_prefix"]
    control = prefix + "manifest.json"
    initial = _files(h, repo, a.retries)
    m = sha = None
    if control in initial:
        m, sha = fetch(h, loc, r, retries=a.retries, mirror=mirror)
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

    # Parts already absent on entry may have been deleted by an interrupted run.
    remaining = parts.keys() & initial.keys()
    return m, sha, parts, remaining


def _repo_skip_reason(a, h, loc, m, tree, remaining):
    repo = loc["repo_id"]
    control = loc["remote_prefix"] + "manifest.json"
    if a.files_only:
        return "FILES_ONLY"
    if m is None or getattr(a, "force_no_manifest", False):
        return "NO_VERIFIED_MANIFEST"
    if (
        loc["repo_mode"] != "ephemeral"
        or repo.split("/")[1] != "ms-relay-" + loc["transfer_id"]
    ):
        return "SHARED_REPOSITORY"
    baseline = m.get("initial_boilerplate")
    if not isinstance(baseline, list):
        return "NO_INITIAL_BOILERPLATE"
    extra = {n: tree[n] for n in tree.keys() - remaining - {control}}
    if not extra.keys() <= BOILERPLATE:
        return "FOREIGN_FILES"
    if baseline != boilerplate(h, repo, extra, a.retries) or any(
        type(b["size_bytes"]) is not int for b in baseline
    ):
        return "BOILERPLATE_CHANGED"
    return None


def _delete_repository(a, h, repo, result, paths, tree, url):
    try:
        h.delete_repo(repo)
        return dict(
            result, repo_deleted=True, files_deleted=True, deleted_count=len(tree)
        )
    except Exception as exc:
        if not forbidden(exc):
            result["deletion_unconfirmed"] = True
            raise
        if a.strict_delete:
            result.update(skip_reason="DELETE_DATASET_FORBIDDEN", manual_delete_url=url)
            raise RelayError(3, f"Repository deletion forbidden. {url}") from None
        result.update(
            paths=paths,
            delete_repo=False,
            degraded=True,
            degrade_reason="DELETE_DATASET_FORBIDDEN",
            manual_delete_url=url,
        )
        print(
            "WARNING: repository deletion forbidden. Clearing files only. LFS history may still consume quota.",
            file=sys.stderr,
        )
        return None


def _delete_batches(a, h, repo, control, sha, result, remaining, verify_plan):
    def confirm_batch(batch):
        # Only count paths confirmed absent. A failed post-delete listing leaves
        # the last batch unconfirmed and must never trigger a blind replay.
        current = _files(h, repo, a.retries)
        result.pop("deletion_unconfirmed")
        deleted = set(batch) - current.keys()
        result["deleted_count"] += len(deleted)
        return current, deleted

    def delete_batch(batch):
        result["deletion_unconfirmed"] = True
        try:
            h.delete_files(repo, batch)
        except Exception as exc:
            current, deleted = confirm_batch(batch)
            if sha or not deleted or classify_error(exc).exit_code != 6:
                raise
        else:
            current, deleted = confirm_batch(batch)
        require(deleted, "No deletion progress", 7)
        require(not sha or len(deleted) == len(batch), "Partial batch deletion", 7)
        remaining.difference_update(deleted)
        return current

    batch = sorted(remaining)[:100]
    while batch:
        tree = delete_batch(batch)
        batch = sorted(remaining)[:100]
        verify_plan(tree, batch)
    if sha:
        delete_batch([control])
    return dict(result, files_deleted=True)


def tree_snapshot(tree, prefix):
    return {
        n: (item.size, getattr(item, "sha256", None))
        for n, item in tree.items()
        if n.startswith(prefix)
    }


def _clean(a, h, loc, r, expected, result, mirror):
    repo = loc["repo_id"]
    prefix = loc["remote_prefix"]
    control = prefix + "manifest.json"
    m, sha, parts, remaining = _clean_inventory(a, h, loc, r, expected, mirror)
    paths = sorted(remaining) + ([control] if sha else [])

    def verify_plan(tree, names):
        if sha:
            payloads = {n for n in tree if n.startswith(prefix + "data/")}
            require(payloads == remaining, "Foreign or changed payloads during clean")
            require(control in tree, "Manifest disappeared during clean")
        else:
            require(control not in tree, "Manifest appeared during clean")
            require(remaining <= tree.keys(), "Orphan parts changed during clean")
        # Readback may take hours. Check the scope again after the last read.
        readback = any(not getattr(tree[n], "sha256", None) for n in names)
        before = tree_snapshot(tree, prefix) if readback else None
        for name in names:
            _verify_remote_part(a, h, repo, parts[name], tree, code=8)
        if sha:
            require(
                digest(_read(h, repo, control, a.retries)) == sha,
                "Manifest changed during clean",
            )
        if readback:
            require(
                before == tree_snapshot(_files(h, repo, a.retries), prefix),
                "Repository changed during part verification",
            )

    # Preview and execution run the same full preflight, even for files-only.
    tree = _files(h, repo, a.retries)
    reason = _repo_skip_reason(a, h, loc, m, tree, remaining)
    verify_plan(tree, sorted(remaining))
    result.update(delete_repo=not reason, paths=paths if reason else sorted(tree))
    url = f"{loc['endpoint']}/datasets/{repo}/settings"
    if reason:
        result.update(skip_reason=reason, manual_delete_url=url)
        if a.strict_delete and not a.files_only:
            raise RelayError(8, f"Repository deletion blocked ({reason}) {url}")
    if result["dry_run"]:
        return result
    if not reason:
        if deleted := _delete_repository(a, h, repo, result, paths, tree, url):
            return deleted
        verify_plan(_files(h, repo, a.retries), sorted(remaining))
    return _delete_batches(a, h, repo, control, sha, result, remaining, verify_plan)


class _UnreapedDownload(RelayError):
    """Leave the private directory untouched if the OS cannot stop the child."""


@contextlib.contextmanager
def _attempt_folder(parent):
    folder = checked(tempfile.mkdtemp(dir=parent), root=parent)
    created = folder.stat()
    try:
        yield folder
    finally:
        # Never race a possibly live writer or retry against its directory.
        if not isinstance(sys.exception(), _UnreapedDownload):
            checked(folder, root=parent or folder)
            require(
                os.path.samestat(created, folder.stat()), "Download directory changed"
            )
            shutil.rmtree(folder)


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


def _download_child(settings, repo, name, folder, part, range_workers):
    # Spawn passes settings over a private pipe, never in argv or a temp file.
    # SDK diagnostics must not bypass the parent's redaction or JSON protocol.
    network, site, token, timeout = settings
    # A replicate worker downloads only one part. Cap the SDK's merge overhead
    # and set its range concurrency in this private process before SDK import.
    if range_workers:
        os.environ["MODELSCOPE_DOWNLOAD_PARALLEL_WORKERS"] = str(range_workers)
        os.environ["MODELSCOPE_DOWNLOAD_PART_SIZE_MB"] = "32"
    with (
        open(os.devnull, "w") as sink,
        contextlib.redirect_stdout(sink),
        contextlib.redirect_stderr(sink),
    ):
        try:
            with network_isolation(network):
                hub = Hub(
                    ResolvedSite(site=site, token=token, network=network), timeout
                )
                # Include our own hash pass in the bounded verification window.
                path = _receive_part(hub, repo, name, folder, part, 7)
                exclusive_publish(path, folder / "verified")
        except (Exception, KeyboardInterrupt) as exc:
            raise SystemExit(int(classify_error(exc).exit_code)) from exc


def _reap_download(process):
    try:
        for stop, seconds in ((process.terminate, 2), (process.kill, 5)):
            if not process.is_alive():
                break
            with contextlib.suppress(OSError):
                stop()
            process.join(seconds)
    finally:
        if process.is_alive():
            raise _UnreapedDownload(8, "Cannot reap download. Keeping staging.")
        process.close()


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
        return _wait_for_download(
            wait, folder, remote_path, part, stall_timeout, poll_interval
        )

    message = f"Download stalled or verification timed out for part {part['index']}"
    if isinstance(h, Hub) and h.worker is not None:
        # Never fork an SDK client or live locks from the pull thread pool.
        details = {key: part[key] for key in ("size_bytes", "sha256")}
        process = multiprocessing.get_context("spawn").Process(
            target=_download_child,
            args=(h.worker, repo_id, remote_path, folder, details, range_workers),
        )

        def wait(seconds):
            process.join(seconds)
            if process.exitcode is not None:
                return True
            if cancelled and cancelled.is_set():
                raise CancelledError("Another part failed")
            return False

        try:
            process.start()
            require(monitor(wait), message, 6)
            status = process.exitcode
            if status:
                if status == 7:
                    status = integrity_code
                raise RelayError(
                    status if status in range(1, 11) else 6, "Hub download failed"
                )
            verified = checked(folder / "verified", root=folder)
            require(verified.is_file(), "Missing verified download", integrity_code)
            return verified
        finally:
            if process.pid is not None:
                _reap_download(process)
            else:
                process.close()

    return _injected_download(
        h, repo_id, remote_path, folder, part, integrity_code, monitor, message
    )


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
    stalled = threading.Event()

    def watch():
        if not monitor(done.wait):
            stalled.set()
            cancel()

    watcher = threading.Thread(target=watch, name="ms-relay-cancel")
    watcher.start()
    try:
        return receive()
    finally:
        done.set()
        watcher.join()
        require(not stalled.is_set(), message, 6)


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
    with push_lock(stage, operation="pull"):
        result = _pull_locked(a, h, m, sha, root, stage, attempt)
        if a.clean and not attempt:
            result["clean"] = clean(a, h, loc, r, sha)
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


def stage_part(a, h, repo, p, stage, path, *, attempt=None):
    def download():
        if attempt and attempt.cancelled.is_set():
            raise CancelledError("Another part failed")
        with _attempt_folder(stage) as folder:
            file = _download_with_stall_watchdog(
                h,
                repo,
                p["remote_path"],
                folder,
                p,
                a.stall_timeout,
                cancelled=attempt.cancelled if attempt else None,
                range_workers=a.workers if a.cmd == "replicate" else None,
            )
            checked(file, root=folder)
            frozen = identity(file.stat())
            checked(path, root=stage)
            exclusive_publish(file, path)
            return frozen

    # A v2 pull must not hide corruption behind a later transport failure.
    return retry(download, a.retries, corrupt=attempt is None)


def _clear_owned(stage, owned):
    for path, frozen in owned.items():
        checked(path, root=stage)
        info = path.stat()
        require(
            info.st_nlink == 1 and identity(info) == frozen,
            "Pull staging file changed",
        )
        path.unlink()


def _pull_parts(a, h, m, stage, paths, attempt):
    def get(i):
        p = m["parts"][i]
        path = paths[i]
        if path.exists():
            require(matches(path, p), "Unrecognized staging file")
            return None  # A previous operation owns this verified cache entry.
        return stage_part(a, h, m["repo_id"], p, stage, path, attempt=attempt)

    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        jobs = {pool.submit(get, i): path for i, path in paths.items()}
        # Stop scheduling siblings and join every in-flight watchdog before
        # reclaiming files or letting another site start its own attempt.
        _, pending = wait(jobs, return_when=FIRST_EXCEPTION)
        if pending and attempt:
            attempt.cancelled.set()
        for job in pending:
            job.cancel()
    errors, owned = [], {}
    for job, path in jobs.items():
        if job.cancelled():
            continue
        if exc := job.exception():
            errors.append(exc)
        elif frozen := job.result():
            owned[path] = frozen
    if errors:
        if attempt and not a.keep_staging:
            _clear_owned(stage, owned)
        # A concurrent transport error must never hide an integrity failure.
        failures = [exc for exc in errors if not isinstance(exc, CancelledError)]
        for exc in failures:
            if classify_error(exc).exit_code not in (4, 5, 6):
                raise exc
        raise (failures or errors)[0]
    return owned


def _pull_locked(a, h, m, sha, root, stage, attempt):
    parts = m["parts"]
    records, paths, skip = _pull_plan(a, m, root, stage)
    owned = _pull_parts(a, h, m, stage, paths, attempt)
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
    if not a.keep_staging:
        _clear_owned(stage, owned)
    return dict(
        receipt(m, sha),
        restored=len(records) - len(skip),
        skipped=len(skip),
        state=m["state"],
    )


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
                m, _ = fetch(h, shared_loc, retries=a.retries)
                items.append(summary(m, tree))
            except RelayError as exc:
                if exc.exit_code not in (7, 8):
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
    m, _ = fetch(h, loc, r, retries=a.retries)
    return summary(m, _files(h, loc["repo_id"], a.retries))
