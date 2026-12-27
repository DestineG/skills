"""Verified copies between independent sites, with v1 transport on each site."""

import contextlib
import hashlib
from copy import copy

from .config import MIB, SITES
from .errors import RelayError, classify_error, error_details, require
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
from .packer import codec, push_lock
from .routing import _probe_diagnostics, probe_ranked
from .transfer import (
    PullAttempt,
    _attempt_folder,
    _DeletionPlan,
    _file_snapshot,
    _files,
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
    summary,
    tree_snapshot,
    upload_stage,
    write_json,
)


def _replica_plan(src, loc, visibility):
    # Keep the original byte layout, including POSIX modes, even on Windows.
    m = Manifest(src, **loc)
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
                remote_path=loc["remote_prefix"] + name,
                state="pending",
                uploaded_at=None,
                sha256=None,
            )
        )
    return validate(m, loc)


def _empty_target(a, dst, loc, visibility):
    repo, prefix = loc["repo_id"], loc["remote_prefix"]
    try:
        if a.dry_run:
            retry(lambda: dst.verify_repo(repo, visibility), a.retries)
        tree = _files(dst, repo, a.retries)
    except Exception as exc:
        if a.dry_run and classify_error(exc).exit_code == 5:
            return {}  # A new target repository need not exist yet.
        raise
    require(
        prefix + "manifest.json" not in tree
        and not any(n.startswith(prefix + "data/") for n in tree),
        "Target transfer already exists",
    )
    return tree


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
    with (
        managed_hub(connect(source, a.timeout)) as src,
        managed_hub(connect(target, a.timeout)) as dst,
    ):
        m, _ = fetch(src, loc, r, retries=a.retries, mirror=route.mirror, complete=True)
        redactor.check(m)
        require(
            config.token_hashes.isdisjoint(f["sha256"] for f in m["files"]),
            "Credential copy in source",
        )
        retry(lambda: src.verify_repo(loc["repo_id"], m["visibility"]), a.retries)
        csha = content_digest(m)
        out = push_location(options, dst.site, target.default_repo, dst.user)
        replica = _replica_plan(m, out, a.visibility or m["visibility"])
        replica.encode(redactor)
        if a.dry_run:
            _empty_target(a, dst, out, replica["visibility"])
            return dict(
                summary(replica, {}),
                dry_run=True,
                target=out,
                content_sha256=csha,
                visibility=replica["visibility"],
            )
        stage = upload_stage(a, out)
        require(not dest or not dest.is_relative_to(stage), "Receipt overlaps staging")
        with push_lock(stage, operation="replicate"):
            disk_check(stage, max(p["size_bytes"] for p in m["parts"]))
            secrets = {value.encode().lower() for value in redactor.secrets}
            secrets.update(data.lower() for data in config.credential_bytes)
            _check_split_sources(a, src, m, stage, secrets)
            entry = _replicate_locked(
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
            if dest:
                _publish_mirror(dest, result, out)
            return result


def _publish_mirror(dest, result, loc):
    try:
        write_json(dest, result, root=dest.parent)
    except (Exception, KeyboardInterrupt) as exc:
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
        require(hasher.hexdigest() == record["sha256"], "Split file hash mismatch", 7)


def _check_volume(path, p, m, secrets):
    if p["kind"] == "raw_slice":
        return  # Already scanned as a logical file across all its slices.
    size = p["size_bytes"]
    sha, _ = freeze(path, max(1, size), size, secrets)
    require(sha == p["sha256"], "Replica payload changed", 7)
    if p["members"] and m["compress"] != "none":
        # Bound decoded output by the same tar overhead budget as the packer.
        limit = m["part_size_bytes"] + 4096 * len(p["members"]) + 10240
        with path.open("rb") as raw, codec(raw, m["compress"], False) as stream:
            _scan_stream(stream, secrets, limit)


def _copy_part(a, src, dst, original, p, m, stage, written, secrets):
    repo, name = m["repo_id"], p["remote_path"]
    source = original["parts"][p["index"]]
    with _attempt_folder(stage) as folder:
        path = folder / "part"
        stage_part(a, src, original["repo_id"], source, folder, path)
        _check_volume(path, source, original, secrets)
        p.update(sha256=source["sha256"])
        # Remember an attempted write even if the SDK loses its acknowledgement.
        written[name] = dict(p, state="uploaded")
        retry(lambda: dst.upload(repo, name, path, m["visibility"]), a.retries, True)
        tree = _files(dst, repo, a.retries, uploaded=p)
        written[name]["snapshot"] = _file_snapshot(tree[name])
        p.update(state="uploaded", uploaded_at=now())


def _verify_replica(a, dst, m, written, stage, checkpoint_sha):
    repo, prefix = m["repo_id"], m["remote_prefix"]
    control = prefix + "manifest.json"
    tree = _files(dst, repo, a.retries)
    before = tree_snapshot(tree, prefix)
    require(
        {n for n in before if n.startswith(prefix + "data/")} == written.keys(),
        "Unexpected target payload inventory",
        7,
    )
    for name, part in written.items():
        require(before.get(name) == part["snapshot"], "Target part changed", 7)
        _verify_remote_part(a, dst, repo, part, tree, code=7, folder=stage)
    require(
        control in before
        and digest(_read(dst, repo, control, a.retries)) == checkpoint_sha
        and before == tree_snapshot(_files(dst, repo, a.retries), prefix),
        "Target changed during part verification",
        7,
    )
    del before[control]
    return before


def _confirm_publication(a, dst, loc, entry, inventory):
    repo, prefix = loc["repo_id"], loc["remote_prefix"]
    control = entry["manifest_path"]
    tree = _files(dst, repo, a.retries)
    require(control in tree, "Target manifest missing", 7)
    inventory[control] = _file_snapshot(tree[control])
    require(inventory == tree_snapshot(tree, prefix), "Target inventory changed", 7)
    raw = _read(dst, repo, control, a.retries)
    expected = {
        "remote_path": control,
        "sha256": entry["manifest_sha256"],
        "size_bytes": len(raw),
    }
    require(
        digest(raw) == expected["sha256"] and present(expected, tree),
        "Published manifest mismatch",
        7,
    )
    require(
        inventory == tree_snapshot(_files(dst, repo, a.retries), prefix),
        "Target changed during final manifest verification",
        7,
    )


def _replicate_locked(a, redactor, src, dst, original, loc, m, stage, secrets):
    repo = loc["repo_id"]
    written, journal = {}, set()
    created = False
    try:
        created = dst.prepare(repo, m["visibility"])
        tree = _empty_target(a, dst, loc, m["visibility"])
        record_boilerplate(a, dst, loc, m, tree, created)
        sha = checkpoint(a, dst, redactor, loc, m, journal=journal)
        for p in m["parts"]:
            _copy_part(a, src, dst, original, p, m, stage, written, secrets)
            if p is not m["parts"][-1]:
                sha = checkpoint(a, dst, redactor, loc, m, journal=journal)
        inventory = _verify_replica(a, dst, m, written, stage, sha)
        require(
            content_digest(m) == content_digest(original), "Replica content mismatch", 7
        )
        sha = checkpoint(a, dst, redactor, loc, m, journal=journal)
        entry = receipt(m, sha)
        _confirm_publication(a, dst, loc, entry, inventory)
        return entry
    except (Exception, KeyboardInterrupt) as exc:
        error = classify_error(exc)
        rollback = {"repo_deleted": False, "files_deleted": False}
        if created or journal:
            try:
                _rollback(a, dst, m, stage, written, journal, rollback)
            except (Exception, KeyboardInterrupt) as cleanup:  # noqa: BLE001 - keep the primary error
                rollback["error"] = error_details(classify_error(cleanup))
        error.data = dict(error.data or {}, target=loc, rollback=rollback)
        if error is exc:
            raise
        raise error from exc


def _rollback(a, dst, m, stage, written, journal, result):
    """Only reclaim our own writes. An ambiguous remote identity stops rollback."""
    repo = m["repo_id"]
    result.update(deleted_paths=[], deleted_count=0, partial_deletion=False)
    result["paths"] = result["deleted_paths"]
    dst.verify_repo(repo, m["visibility"])
    tree = _files(dst, repo, a.retries)
    snapshot = tree_snapshot(tree, m["remote_prefix"])
    plan = _DeletionPlan(a, dst, m, written, snapshot, journal, result, stage)
    for name, part in written.items():
        if "snapshot" in part:
            require(
                part["snapshot"] == snapshot.get(name),
                "Target part changed after upload",
            )
    drop = False
    baseline = m.get("initial_boilerplate")
    if baseline is not None and m["repo_mode"] == "ephemeral":
        extra = {n: tree[n] for n in tree.keys() - set(plan.paths)}
        drop = boilerplate(dst, repo, extra, a.retries) == baseline
    plan.verify(tree)
    if drop:
        try:
            plan.delete_repo_once()
            return
        except Exception as exc:
            result["repo_error"] = error_details(classify_error(exc))
            if result.get("deletion_unconfirmed"):
                raise
            plan.verify(_files(dst, repo, a.retries))
    plan.delete_batches()


def _pull_candidates(a, config, sites, stack):
    if len(sites) > 1:
        ranked, diagnostics = probe_ranked(config, sites, a.timeout)
        for h in ranked:
            stack.enter_context(managed_hub(h))
        return ranked, diagnostics
    h = stack.enter_context(managed_hub(connect(config.resolve(sites[0]), a.timeout)))
    return [h], {
        "selection_reason": "explicit" if a.endpoint in SITES else "single_site",
        "sites": _probe_diagnostics(config, sites, {h.site: h}, {}),
    }


def pull_mirror(a, config, redactor, route):
    local = preflight(a, config, redactor)
    r2 = route.mirror
    with contextlib.ExitStack() as stack:
        ranked, info = _pull_candidates(a, config, route.download_sites, stack)
        for index, h in enumerate(ranked):
            attempt = PullAttempt(r2)
            loc, r = route.entries[h.site]
            try:
                result = pull(a, h, loc, r, *local, attempt=attempt)
                break
            except (Exception, KeyboardInterrupt) as exc:
                error = classify_error(exc)
                details = error_details(error)
                info["sites"][h.site].update(ok=False, error=details)
                if (
                    attempt.restoring
                    or (error.data and "cleanup_error" in error.data)
                    or error.exit_code not in (4, 5, 6)
                    or index + 1 == len(ranked)
                ):
                    info.update(error.data or {})
                    raise RelayError(error.exit_code, str(error), data=info) from exc
                info["failover"] = {
                    "from": h.site,
                    "to": ranked[index + 1].site,
                    "error": details,
                }
    result.update(info, schema_version=2, content_sha256=r2["content_sha256"])
    if a.clean:
        clean_after_pull(result, clean_mirror, a, config, redactor, route)
    return result


def _visit_mirrors(a, config, selected, operation, hubs, stack, *, stop_on_error=False):
    results, code = {}, 0
    for site, (loc, r) in selected.items():
        try:
            if site not in hubs:
                h = connect(config.resolve(site), a.timeout)
                hubs[site] = stack.enter_context(managed_hub(h))
            results[site] = operation(hubs[site], loc, r)
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - report each site independently
            error = classify_error(exc)
            code = max(code, error.exit_code)
            results[site] = dict(
                error.data or {}, site=site, error=error_details(error)
            )
            if isinstance(exc, KeyboardInterrupt) or isinstance(
                exc.__cause__, KeyboardInterrupt
            ):
                code = 1
                break
            if stop_on_error:
                break
    return results, code


def status_mirror(a, config, redactor, route):
    r2 = route.mirror
    selected = {s: route.entries[s] for s in route.status_sites}

    def inspect(h, loc, r):
        m, _ = fetch(h, loc, r, retries=a.retries, mirror=r2)
        result = summary(m, _files(h, loc["repo_id"], a.retries))
        return dict(
            result, complete=not (result["missing_parts"] or result["unverified_parts"])
        )

    with contextlib.ExitStack() as stack:
        sites, code = _visit_mirrors(a, config, selected, inspect, {}, stack)
        complete = [s.get("complete", False) for s in sites.values()]
        result = dict(
            content_identity(r2),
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
    hubs, snapshots = {}, {}

    def cleanup(h, loc, r):
        return clean(options, h, loc, r, mirror=route.mirror, snapshots=snapshots)

    with contextlib.ExitStack() as stack:
        # Reuse the full v1 preflight both across sites and again at deletion.
        options.dry_run = True
        sites, code = _visit_mirrors(a, config, selected, cleanup, hubs, stack)
        if not code and not dry_run:
            options.dry_run = False
            sites, code = _visit_mirrors(
                a, config, selected, cleanup, hubs, stack, stop_on_error=True
            )
        skipped = [s for s in selected if s not in sites]
        for site in skipped:
            sites[site] = {"site": site, "skipped": True, "deleted_count": 0}
        count = sum(s.get("deleted_count", 0) for s in sites.values())
        uncertain = any(s.get("deletion_unconfirmed") for s in sites.values())
        partial = bool(code and not options.dry_run and (count or skipped or uncertain))
        result = {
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
        if code:
            raise RelayError(code, "Mirror cleanup failed", data=result)
        return result
