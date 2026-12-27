"""Verified copies between independent sites, with v1 transport on each site."""

import contextlib
from copy import copy

from .config import SITES
from .errors import RelayError, classify_error, error_details, require
from .guardrails import disk_check
from .hub import connect, retry
from .manifest import (
    Manifest,
    content_digest,
    content_identity,
    digest,
    now,
    receipt,
    validate,
    validate_mirror,
    validate_receipt,
)
from .packer import push_lock
from .routing import mirror_scope, probe_ranked, replication_source
from .transfer import (
    PullAttempt,
    _attempt_folder,
    _files,
    _read,
    _verify_remote_part,
    boilerplate,
    checkpoint,
    clean,
    fetch,
    preflight,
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


def _empty_target(a, dst, loc):
    repo, prefix = loc["repo_id"], loc["remote_prefix"]
    try:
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


def replicate(a, config, redactor):
    dest = receipt_destination(a.receipt_out, config)
    loc, r, mirror = replication_source(a)
    redactor.check(mirror or r)
    source, target = config.resolve(loc["site"]), config.resolve(a.to)
    options = copy(a)
    options.locator = None
    options.transfer_id = a.transfer_id or loc["transfer_id"]
    with (
        contextlib.closing(connect(source, a.timeout)) as src,
        contextlib.closing(connect(target, a.timeout)) as dst,
    ):
        m, _ = fetch(src, loc, r, retries=a.retries, mirror=mirror, complete=True)
        redactor.check(m)
        retry(lambda: src.verify_repo(loc["repo_id"], m["visibility"]), a.retries)
        csha = content_digest(m)
        out = push_location(options, dst.site, target.default_repo, dst.user)
        replica = _replica_plan(m, out, a.visibility or m["visibility"])
        replica.encode(redactor)
        if a.dry_run:
            _empty_target(a, dst, out)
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
            entry = _replicate_locked(
                a, redactor, src, dst, m, out, replica, stage, csha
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


def _copy_part(a, src, dst, original, p, m, stage, written):
    repo, name = m["repo_id"], p["remote_path"]
    source = original["parts"][p["index"]]
    with _attempt_folder(stage) as folder:
        path = folder / "part"
        stage_part(a, src, original["repo_id"], source, folder, path)
        p.update(sha256=source["sha256"])
        # Remember an attempted write even if the SDK loses its acknowledgement.
        written[name] = dict(p, state="uploaded")
        retry(lambda: dst.upload(repo, name, path, m["visibility"]), a.retries, True)
        _files(dst, repo, a.retries, uploaded=p)
        p.update(state="uploaded", uploaded_at=now())


def _replicate_locked(a, redactor, src, dst, original, loc, m, stage, csha):
    repo = loc["repo_id"]
    written, journal = {}, set()
    created = False
    try:
        created = dst.prepare(repo, m["visibility"])
        tree = _empty_target(a, dst, loc)
        record_boilerplate(a, dst, loc, m, tree, created)
        checkpoint(a, dst, redactor, loc, m, journal=journal)
        for p in m["parts"]:
            _copy_part(a, src, dst, original, p, m, stage, written)
            sha = checkpoint(a, dst, redactor, loc, m, journal=journal)
        entry = receipt(m, sha)
        verified, _ = fetch(dst, loc, entry, retries=a.retries, complete=True)
        require(content_digest(verified) == csha, "Replica content mismatch", 7)
        tree = _files(dst, repo, a.retries)
        for p in verified["parts"]:
            _verify_remote_part(a, dst, repo, p, tree, code=7, folder=stage)
        require(
            digest(_read(dst, repo, entry["manifest_path"], a.retries)) == sha,
            "Target manifest changed during verification",
            7,
        )
        return entry
    except (Exception, KeyboardInterrupt) as exc:
        error = classify_error(exc)
        rollback = {"repo_deleted": False, "files_deleted": False}
        if created or journal:
            try:
                _rollback(a, dst, m, stage, written, journal, rollback)
            except (Exception, KeyboardInterrupt) as cleanup:  # noqa: BLE001 - keep the primary error
                rollback["error"] = error_details(classify_error(cleanup))
        raise RelayError(
            error.exit_code, str(error), data={"target": loc, "rollback": rollback}
        ) from exc


def _rollback(a, dst, m, stage, written, journal, result):
    """Only reclaim our own writes. An ambiguous remote identity stops rollback."""
    repo = m["repo_id"]
    control = m["remote_prefix"] + "manifest.json"
    dst.verify_repo(repo, m["visibility"])

    def unchanged(tree):
        prefix = m["remote_prefix"]
        return tree_snapshot(tree, prefix) == tree_snapshot(
            _files(dst, repo, a.retries), prefix
        )

    def owned_paths():
        tree = _files(dst, repo, a.retries)
        paths = sorted(written.keys() & tree.keys())
        for name in paths:
            _verify_remote_part(a, dst, repo, written[name], tree, code=8, folder=stage)
        if control in tree:
            require(
                digest(_read(dst, repo, control, a.retries)) in journal,
                "Target manifest changed during rollback",
            )
            paths.append(control)
        require(unchanged(tree), "Target changed during rollback verification")
        return tree, paths

    tree, paths = owned_paths()
    baseline = m.get("initial_boilerplate")
    if baseline is not None:
        extra = {n: tree[n] for n in tree.keys() - set(paths)}
        if boilerplate(dst, repo, extra, a.retries) == baseline:
            require(unchanged(tree), "Target changed before repository rollback")
            try:
                dst.delete_repo(repo)
            except Exception as exc:  # noqa: BLE001 - record the cause before the narrower fallback
                result["repo_error"] = error_details(classify_error(exc))
                _, paths = owned_paths()
            else:
                result.update(repo_deleted=True, files_deleted=True)
                return
    for i in range(0, len(paths), 100):
        batch = paths[i : i + 100]
        if i:
            _, remaining = owned_paths()
            require(remaining == paths[i:], "Rollback targets changed")
        dst.delete_files(repo, batch)
        require(
            set(batch).isdisjoint(_files(dst, repo, a.retries)), "Partial rollback", 7
        )
    result.update(files_deleted=bool(paths), paths=paths)


def _pull_candidates(a, config, entries):
    pinned = a.endpoint in SITES
    sites = (
        [a.endpoint]
        if pinned
        else [s for s in entries if s in config.sites and config.sites[s].token]
    )
    require(sites, "No configured mirror site", 3)
    if len(sites) > 1:
        return probe_ranked(config, sites, a.timeout)
    h = connect(config.resolve(sites[0]), a.timeout)
    return [h], {
        "selection_reason": "explicit" if pinned else "single_site",
        "sites": {
            h.site: {"endpoint": SITES[h.site], "ok": True, "authenticated": True}
        },
    }


def pull_mirror(a, config, redactor, r2):
    redactor.check(r2)
    mirror_scope(a, r2)
    local = preflight(a, config, redactor)
    entries = r2["endpoints"]
    with contextlib.ExitStack() as stack:
        ranked, info = _pull_candidates(a, config, entries)
        for h in ranked:
            stack.callback(h.close)
        for index, h in enumerate(ranked):
            attempt = PullAttempt(r2)
            loc, r = validate_receipt(entries[h.site])
            try:
                result = pull(a, h, loc, r, *local, attempt=attempt)
                break
            except Exception as exc:
                error = classify_error(exc)
                details = error_details(error)
                info["sites"][h.site].update(ok=False, error=details)
                if (
                    attempt.restoring
                    or error.exit_code not in (4, 5, 6)
                    or index + 1 == len(ranked)
                ):
                    raise RelayError(error.exit_code, str(error), data=info) from exc
                info["failover"] = {
                    "from": h.site,
                    "to": ranked[1].site,
                    "error": details,
                }
    result.update(info, schema_version=2, content_sha256=r2["content_sha256"])
    if a.clean:
        result["clean"] = clean_mirror(a, config, redactor, r2)
    return result


def _visit_mirrors(a, config, r2, operation, hubs, stack):
    results, code = {}, 0
    for site in mirror_scope(a, r2):
        try:
            if site not in hubs:
                h = connect(config.resolve(site), a.timeout)
                hubs[site] = stack.enter_context(contextlib.closing(h))
            loc, r = validate_receipt(r2["endpoints"][site])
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
                break  # A user interrupt cancels pending deletions as well.
    return results, code


def status_mirror(a, config, redactor, r2):
    redactor.check(r2)

    def inspect(h, loc, r):
        m, _ = fetch(h, loc, r, retries=a.retries, mirror=r2)
        result = summary(m, _files(h, loc["repo_id"], a.retries))
        return dict(result, complete=not result["missing_parts"])

    with contextlib.ExitStack() as stack:
        sites, code = _visit_mirrors(a, config, r2, inspect, {}, stack)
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
        raise RelayError(code, "Some mirror sites could not be inspected", data=result)
    return result


def clean_mirror(a, config, redactor, r2):
    redactor.check(r2)
    options = copy(a)
    dry_run = getattr(a, "dry_run", False) or not a.yes
    hubs = {}

    def cleanup(h, loc, r):
        return clean(options, h, loc, r, mirror=r2)

    with contextlib.ExitStack() as stack:
        # Reuse the full v1 preflight both across sites and again at deletion.
        options.dry_run = True
        sites, code = _visit_mirrors(a, config, r2, cleanup, hubs, stack)
        if not code and not dry_run:
            options.dry_run = False
            sites, code = _visit_mirrors(a, config, r2, cleanup, hubs, stack)
    count = sum(s.get("deleted_count", 0) for s in sites.values())
    partial = bool(code and count)
    result = {
        "schema_version": 2,
        "content_sha256": r2["content_sha256"],
        "sites": sites,
        "dry_run": dry_run,
        "deleted_count": count,
        "partial_deletion": partial,
        "partial_site_cleanup": partial and len(sites) > 1,
    }
    if code:
        raise RelayError(code, "Mirror cleanup failed", data=result)
    return result
