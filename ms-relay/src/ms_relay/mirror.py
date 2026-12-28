"""Verified copies between independent sites, with v1 transport on each site."""

import contextlib
import hashlib
from copy import copy, deepcopy

from .config import MIB, SITES
from .errors import (
    OPERATION_ERRORS,
    TEARDOWN_KEYS,
    RelayError,
    classify_error,
    cleanup_failure,
    error_details,
    is_interrupted,
    repo_missing,
    require,
)
from .guardrails import disk_check, freeze
from .hub import connect, managed_hub, retry
from .manifest import (
    Manifest,
    content_digest,
    content_identity,
    digest,
    now,
    receipt,
    repo_name,
    validate,
    validate_mirror,
)
from .packer import codec, tar_pass, zstd_backend
from .routing import _probe_diagnostics, probe_ranked
from .transfer import (
    PullAttempt,
    _attempt_folder,
    _check_manifest_listing,
    _DeletionPlan,
    _files,
    _needs_readback,
    _read,
    _verify_remote_part,
    boilerplate,
    checkpoint,
    clean,
    clean_after_pull,
    fetch,
    preflight,
    present,
    pull,
    push_location,
    receipt_destination,
    record_boilerplate,
    stage_part,
    staging_base,
    staging_lock,
    summary,
    tree_snapshot,
    upload_stage,
    write_json,
)


def _replica_plan(src, loc, visibility):
    # Keep the original byte layout, including POSIX modes, even on Windows.
    m = Manifest(src, **loc)
    m["files"] = deepcopy(src["files"])
    m.pop("initial_boilerplate", None)
    stamp = now()
    m.update(
        visibility=visibility,
        state="in_progress",
        created_at=stamp,
        updated_at=stamp,
        completed_at=None,
        parts=[],
    )
    for p in src["parts"]:
        name = p["remote_path"].removeprefix(src["remote_prefix"])
        m["parts"].append(
            dict(
                p,
                members=p["members"].copy(),
                remote_path=loc["remote_prefix"] + name,
                state="pending",
                uploaded_at=None,
                sha256=None,
            )
        )
    return validate(m, loc)


def _empty_target(a, dst, loc, visibility):
    repo, prefix = loc["repo_id"], loc["remote_prefix"]
    if a.dry_run:
        try:
            retry(lambda: dst.verify_repo(repo, visibility), a.retries)
        except Exception as exc:
            if repo_missing(exc):
                return {}  # A new target repository need not exist yet.
            raise
    tree = _files(dst, repo, a.retries)
    required = (prefix + "manifest.json", prefix + "data")
    require(
        not any(
            name == path or name.startswith(path + "/") or path.startswith(name + "/")
            for name in tree
            for path in required
        ),
        "Target transfer already exists",
    )
    return tree


def _replica_stage(options, target, dest, username=None):
    if not (options.repo or options.namespace or target.default_repo or username):
        staging_base(options)
        return
    loc = push_location(options, target.site, target.default_repo, username)
    stage = upload_stage(options, loc)
    require(not stage.exists() or stage.is_dir(), "Invalid staging directory")
    require(
        not dest or not (dest.is_relative_to(stage) or stage.is_relative_to(dest)),
        "Receipt overlaps staging",
    )
    return loc, stage


def _check_replica_decoder(m):
    # Even in pack mode, oversized files comprise only uncompressed raw slices.
    if m["compress"] != "zstd" or not any(p["members"] for p in m["parts"]):
        return
    backend = zstd_backend()
    if isinstance(backend, str):
        available = bool(backend)
    elif hasattr(backend, "ZstdFile"):
        available = callable(backend.ZstdFile)
    else:
        decoder = getattr(backend, "ZstdDecompressor", None)
        available = callable(decoder) and callable(
            getattr(decoder, "stream_reader", None)
        )
    require(available, "Install a zstd backend with decoding support", 2)


def replicate(a, config, redactor, route):
    dest = receipt_destination(a.receipt_out, config)
    loc, r = route.source
    source, target = config.resolve(loc["site"]), config.resolve(a.to)
    for repo in (a.repo, target.default_repo):
        if repo is not None:
            repo_name(repo)
    if a.namespace is not None:
        repo_name(a.namespace + "/relay")
    redactor.check([a.transfer_id, a.repo, a.namespace, target.default_repo])
    options = copy(a)
    options.transfer_id = a.transfer_id or loc["transfer_id"]
    _replica_stage(options, target, dest)
    recovery = {}
    with (
        managed_hub(connect(source, a.timeout), recovery) as src,
        managed_hub(connect(target, a.timeout), recovery) as dst,
    ):
        out, stage = _replica_stage(options, target, dest, dst.user)
        tree = _files(src, loc["repo_id"], a.retries)
        m, _ = fetch(
            src,
            loc,
            r,
            retries=a.retries,
            mirror=route.mirror,
            complete=True,
            tree=tree,
        )
        redactor.check(m)
        _check_replica_decoder(m)
        require(
            config.token_hashes.isdisjoint(f["sha256"] for f in m["files"]),
            "Credential copy in source",
        )
        retry(lambda: src.verify_repo(loc["repo_id"], m["visibility"]), a.retries)
        replica = _replica_plan(m, out, a.visibility or m["visibility"])
        replica.encode(redactor)
        if a.dry_run:
            _empty_target(a, dst, out, replica["visibility"])
            recovery.update(
                summary(replica, {}),
                dry_run=True,
                target=out,
                content_sha256=content_digest(m),
                visibility=replica["visibility"],
            )
            return recovery
        with staging_lock(stage, operation="replicate", result=recovery):
            disk_check(stage, max(p["size_bytes"] for p in m["parts"]))
            secrets = {value.encode().lower() for value in redactor.secrets}
            secrets.update(data.lower() for data in config.credential_bytes)
            entry, csha = _replicate_locked(
                a, redactor, src, dst, m, out, replica, stage, secrets
            )
            result = validate_mirror(
                dict(
                    content_identity(m),
                    schema_version=2,
                    content_sha256=csha,
                    replicated_at=now(),
                    endpoints={src.site: r, dst.site: entry},
                )
            )
            redactor.check(result)
            recovery.update(target=out, receipt=result)
            if dest:
                _publish_mirror(dest, result, out)
            return result


def _publish_mirror(dest, result, loc):
    try:
        write_json(dest, result, root=dest.parent)
    except OPERATION_ERRORS as exc:
        # The remote copy is verified. Preserve both it and the recovery receipt.
        error = classify_error(exc)
        raise RelayError(
            error.exit_code,
            "Could not publish mirror receipt",
            data={"target": loc, "receipt": result},
        ) from exc


def _scan_stream(stream, secrets, limit, suffix=b"", hasher=None):
    """Carry possible credential prefixes across both reads and raw slices."""
    overlap = max(map(len, secrets), default=1) - 1
    while block := stream.read(MIB):
        limit -= len(block)
        require(limit >= 0, "Oversized replica payload", 7)
        if hasher is not None:
            hasher.update(block)
        window = suffix + block.lower()
        require(
            not any(value in window for value in secrets),
            "Credential embedded in source",
        )
        if overlap:
            suffix = window[-overlap:]
    return suffix


def _check_split_sources(a, src, m, stage, secrets):
    # Scan a split file before releasing any slice, even a token prefix. The
    # upload pass re-verifies the same slice hashes using just one volume of disk.
    verified = {}
    for record in m["files"]:
        if not record["split"]:
            continue
        suffix, hasher = b"", hashlib.sha256()
        for index in record["part_indices"]:
            part = m["parts"][index]
            with _attempt_folder(stage) as folder:
                path = folder / "part"
                stage_part(a, src, m["repo_id"], part, folder, path)
                with path.open("rb") as stream:
                    suffix = _scan_stream(
                        stream, secrets, part["size_bytes"], suffix, hasher
                    )
        sha = hasher.hexdigest()
        require(sha == record["sha256"], "Split file hash mismatch", 7)
        verified[record["relpath"]] = dict(record, sha256=sha)
    return verified


def _check_volume(path, p, m, secrets, records, verified):
    if p["kind"] == "raw_slice":
        return  # Already scanned as a logical file across all its slices.
    size = p["size_bytes"]
    sha, _ = freeze(path, max(1, size), size, secrets)
    require(sha == p["sha256"], "Replica payload changed", 7)
    if not p["members"]:
        name = p["file_relpath"]
        require(sha == records[name]["sha256"], "Raw file hash mismatch", 7)
        verified[name] = dict(records[name], sha256=sha, size_bytes=size)
        return
    if m["compress"] != "none":
        # PAX headers can contain multi-byte paths. Bound decoded bytes before
        # interpreting the tar stream, including record padding and trailer.
        limit = m["part_size_bytes"] + 8192 * len(p["members"]) + 20480
        with path.open("rb") as raw, codec(raw, m["compress"], False) as stream:
            _scan_stream(stream, secrets, limit)
    tar_pass(path, p, m["compress"], records)
    for name in p["members"]:
        verified[name] = records[name].copy()


class _ReplicaInventory:
    """Only our own acknowledged writes may advance an observed identity."""

    def __init__(self, prefix):
        self.prefix = prefix
        self.created = False
        self.known = {}
        self.changed = False
        self.written = {}
        self.manifests = set()

    @contextlib.contextmanager
    def confirm_write(self, hub, repo, name, retries):
        """A listed replacement is ours only after the write is verified."""
        try:
            tree = _files(hub, repo, retries)
            yield tree
            self.observe(tree, name)
        except BaseException:
            # Even a later return to the old bytes or ETag cannot undo this.
            self.changed = True
            raise

    def observe(self, tree, write=None):
        current = tree_snapshot(tree, self.prefix)
        expected = self.known.copy()
        if write is not None and write in current:
            expected[write] = current[write]
        self.changed |= current != expected or (
            write is not None and write not in current
        )
        require(not self.changed, "Target inventory changed", 7)
        self.known = current

    def check_rollback(self, snapshot):
        # A lost acknowledgement can leave an additional attempted write.
        # A previously observed replacement remains disqualifying even if it
        # disappears from subsequent listings.
        require(
            not self.changed
            and all(snapshot.get(n) == v for n, v in self.known.items()),
            "Target identity changed before rollback",
        )


def _copy_part(a, src, dst, original, p, m, stage, inventory, check):
    repo, name = m["repo_id"], p["remote_path"]
    source = original["parts"][p["index"]]

    def on_dispatch():
        # A relay retry must retain any earlier attempt with an unknown outcome.
        if name not in inventory.written:
            inventory.written[name] = dict(p, state="uploaded")
            return lambda: inventory.written.pop(name)

    with _attempt_folder(stage) as folder:
        path = folder / "part"
        stage_part(a, src, original["repo_id"], source, folder, path)
        check(path, source)
        p.update(sha256=source["sha256"])
        retry(
            lambda: dst.upload(
                repo, name, path, m["visibility"], on_dispatch=on_dispatch
            ),
            a.retries,
            True,
        )
        with inventory.confirm_write(dst, repo, name, a.retries) as tree:
            require(present(p, tree), "Uploaded part not confirmed", 7)
        p.update(state="uploaded", uploaded_at=now())


def _verify_replica(a, dst, m, inventory, stage, checkpoint_sha, *, published=False):
    repo, prefix = m["repo_id"], m["remote_prefix"]
    control = prefix + "manifest.json"

    def verify_control():
        raw = _read(dst, repo, control, a.retries, checkpoint_sha)
        require(digest(raw) == checkpoint_sha, "Target manifest changed", 7)
        _check_manifest_listing(control, raw, checkpoint_sha, tree, 7)

    try:
        tree = _files(dst, repo, a.retries)
        inventory.observe(tree)
        verify_control()
        for name, part in inventory.written.items():
            if not published or _needs_readback(tree[name]):
                _verify_remote_part(a, dst, repo, part, tree, code=7, folder=stage)
        if _needs_readback(tree[control]):
            verify_control()
        inventory.observe(_files(dst, repo, a.retries))
    except OPERATION_ERRORS as exc:
        if classify_error(exc).exit_code in (5, 7, 8):
            inventory.changed = True
        raise


def _replicate_locked(a, redactor, src, dst, original, loc, m, stage, secrets):
    repo = loc["repo_id"]
    verified = _check_split_sources(a, src, original, stage, secrets)
    records = {f["relpath"]: f for f in m["files"]}
    inventory = _ReplicaInventory(m["remote_prefix"])

    def check(path, source):
        _check_volume(path, source, original, secrets, records, verified)

    def publish():
        return checkpoint(a, dst, redactor, loc, m, inventory=inventory)

    try:
        inventory.created = dst.prepare(repo, m["visibility"]) is True
        tree = _empty_target(a, dst, loc, m["visibility"])
        inventory.known = tree_snapshot(tree, m["remote_prefix"])
        record_boilerplate(a, dst, loc, m, tree, inventory.created)
        sha = publish()
        for p in m["parts"]:
            _copy_part(a, src, dst, original, p, m, stage, inventory, check)
            if p is not m["parts"][-1]:
                sha = publish()
        _verify_replica(a, dst, m, inventory, stage, sha)
        require(verified.keys() == records.keys(), "Unverified logical files", 7)
        csha = content_digest(dict(content_identity(m), files=list(verified.values())))
        require(
            csha == content_digest(original) == content_digest(m),
            "Replica content mismatch",
            7,
        )
        sha = publish()
        _verify_replica(a, dst, m, inventory, stage, sha, published=True)
        return receipt(m, sha), csha
    except OPERATION_ERRORS as exc:
        primary = exc
    # Keep the original failure out of the rollback's own exception chain.
    error = classify_error(primary)
    rollback = {"repo_deleted": False, "files_deleted": False}
    error.data = dict(error.data or {}, target=loc, rollback=rollback)
    if inventory.created or inventory.manifests:
        try:
            _rollback(a, dst, m, stage, inventory, rollback)
        except OPERATION_ERRORS as cleanup:
            rollback_error = classify_error(cleanup)
            rollback.update(
                error=error_details(rollback_error), unresolved_cleanup=True
            )
            details = rollback_error.data or {}
            rollback.update(
                {key: details[key] for key in TEARDOWN_KEYS & details.keys()}
            )
            # Keep a definitive upload rejection. A cancelled rollback must
            # never leave the operation eligible for automatic retry.
            if error.exit_code in (4, 6, 10) and is_interrupted(cleanup):
                cleanup_failure(error, cleanup)
    if error is primary:
        raise primary
    raise error from primary


def _rollback(a, dst, m, stage, inventory, result):
    """Only reclaim our own writes. An ambiguous remote identity stops rollback."""
    repo = m["repo_id"]
    result.update(deleted_paths=[], deleted_count=0, partial_deletion=False)
    result["paths"] = result["deleted_paths"]
    dst.verify_repo(repo, m["visibility"])
    tree = _files(dst, repo, a.retries)
    snapshot = tree_snapshot(tree, m["remote_prefix"])
    inventory.check_rollback(snapshot)
    plan = _DeletionPlan(
        a, dst, m, inventory.written, snapshot, inventory.manifests, result, stage
    )
    drop = False
    baseline = m.get("initial_boilerplate")
    if inventory.created and baseline is not None and m["repo_mode"] == "ephemeral":
        initial = {b["path"]: tree[b["path"]] for b in baseline}
        plan.baseline = boilerplate(dst, repo, initial, a.retries)
        require(
            plan.baseline == baseline, "Initial boilerplate changed before rollback"
        )
        drop = tree.keys() == set(plan.paths) | initial.keys()
    plan.verify(tree)
    if drop:
        if plan.delete_repo_once():
            return
        plan.verify(_files(dst, repo, a.retries))
    plan.delete_batches()


def _pull_candidates(a, config, sites, stack, result):
    def own(h):
        # Until attempted, each session belongs to the outer cleanup stack.
        owner = stack.enter_context(contextlib.ExitStack())
        owner.enter_context(managed_hub(h, result))
        return h, owner

    if len(sites) > 1:
        ranked, diagnostics = probe_ranked(config, sites, a.timeout)
        return [own(h) for h in ranked], diagnostics
    h = connect(config.resolve(sites[0]), a.timeout)
    return [own(h)], {
        "selection_reason": "explicit" if a.endpoint in SITES else "single_site",
        "sites": _probe_diagnostics(config, sites, {h.site: h}, {}),
    }


def pull_mirror(a, config, redactor, route):
    local = preflight(a, config, redactor)
    r2 = route.mirror
    result = {}
    with contextlib.ExitStack() as stack:
        ranked, info = _pull_candidates(a, config, route.download_sites, stack, result)
        info.update(schema_version=2, content_sha256=r2["content_sha256"])
        for index, (h, owner) in enumerate(ranked):
            attempt = PullAttempt(r2)
            loc, r = route.entries[h.site]
            try:
                with owner.pop_all():
                    result.update(pull(a, h, loc, r, *local, attempt=attempt))
                    result.update(info)
                break
            except OPERATION_ERRORS as exc:
                error = classify_error(exc)
                details = error_details(error)
                info["sites"][h.site].update(ok=False, error=details)
                if (
                    attempt.restoring
                    or error.unresolved_cleanup
                    or is_interrupted(exc)
                    or error.exit_code not in (4, 5, 6)
                    or index + 1 == len(ranked)
                ):
                    report = dict(error.data or {}, **info)
                    raise RelayError(error.exit_code, str(error), data=report) from exc
                info["failover"] = {
                    "from": h.site,
                    "to": ranked[index + 1][0].site,
                    "error": details,
                }
    if a.clean:
        clean_after_pull(result, clean_mirror, a, config, redactor, route)
    return result


def _visit_mirrors(
    a, config, selected, operation, hubs, stack, report, *, stop_on_error=False
):
    results, code = {}, 0
    for site, (loc, r) in selected.items():
        try:
            if site not in hubs:
                h = connect(config.resolve(site), a.timeout)
                hubs[site] = stack.enter_context(managed_hub(h, report))
            results[site] = operation(hubs[site], loc, r)
        except OPERATION_ERRORS as exc:
            error = classify_error(exc)
            results[site] = dict(
                error.data or {}, site=site, error=error_details(error)
            )
            if is_interrupted(exc):
                return results, error.exit_code
            code = max(code, error.exit_code)
            if stop_on_error:
                break
    return results, code


def status_mirror(a, config, redactor, route):
    r2 = route.mirror
    selected = {s: route.entries[s] for s in route.status_sites}

    def inspect(h, loc, r):
        tree = _files(h, loc["repo_id"], a.retries)
        m, _ = fetch(h, loc, r, retries=a.retries, mirror=r2, tree=tree)
        result = summary(m, tree)
        return dict(
            result, complete=not (result["missing_parts"] or result["unverified_parts"])
        )

    result = content_identity(r2)
    with contextlib.ExitStack() as stack:
        sites, code = _visit_mirrors(a, config, selected, inspect, {}, stack, result)
        complete = [s.get("complete", False) for s in sites.values()]
        result.update(
            schema_version=2,
            content_sha256=r2["content_sha256"],
            sites=sites,
            any_complete=any(complete),
            all_complete=all(complete),
        )
        if code:
            raise RelayError(
                code, "Some mirror sites could not be inspected", data=result
            )
        return result


def clean_mirror(a, config, redactor, route):
    selected = {s: route.entries[s] for s in route.cleanup_sites}
    options = copy(a)
    dry_run = getattr(a, "dry_run", False) or not a.yes
    hubs, snapshots, result = {}, {}, {}

    def cleanup(h, loc, r):
        return clean(options, h, loc, r, mirror=route.mirror, snapshots=snapshots)

    with contextlib.ExitStack() as stack:
        # Reuse the full v1 preflight both across sites and again at deletion.
        options.dry_run = True
        sites, code = _visit_mirrors(a, config, selected, cleanup, hubs, stack, result)
        if not code and not dry_run:
            options.dry_run = False
            sites, code = _visit_mirrors(
                a, config, selected, cleanup, hubs, stack, result, stop_on_error=True
            )
        skipped = [s for s in selected if s not in sites]
        for site in skipped:
            sites[site] = {"site": site, "skipped": True, "deleted_count": 0}
        count = sum(s.get("deleted_count", 0) for s in sites.values())
        uncertain = any(s.get("deletion_unconfirmed") for s in sites.values())
        mutated = (
            count or uncertain or any(s.get("repo_deleted") for s in sites.values())
        )
        # A lost final acknowledgement can coexist with confirmed deletion.
        complete = not uncertain and all(
            (s.get("files_deleted") or s.get("repo_deleted"))
            and not s.get("partial_deletion")
            for s in sites.values()
        )
        partial = bool(code and not options.dry_run and mutated and not complete)
        result.update(
            {
                "schema_version": 2,
                "content_sha256": route.mirror["content_sha256"],
                "selected_sites": list(selected),
                "skipped_sites": skipped,
                "sites": sites,
                "dry_run": dry_run,
                "deleted_count": count,
                "deletion_unconfirmed": uncertain,
                "partial_deletion": partial,
                "partial_site_cleanup": partial and len(selected) > 1,
            }
        )
        if code:
            raise RelayError(code, "Mirror cleanup failed", data=result)
        return result
