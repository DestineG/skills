"""Transfer lifecycle. Remote state is authoritative only after a verified checkpoint."""

import importlib.metadata
import os
import re
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import SITES
from .errors import RelayError, classify_error, forbidden, require
from .guardrails import (
    STAGE,
    atomic_output,
    checked,
    matches,
    output_path,
    scan,
)
from .hub import retry
from .manifest import (
    Manifest,
    auto_mode,
    check_location,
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
from .packer import push_lock, restore, volume, zstd_backend


def target(a, h, c):
    if a.from_receipt:
        require(not a.target, "TARGET and receipt are mutually exclusive", 2)
        try:
            r = parse_json(Path(a.from_receipt).read_bytes())
        except FileNotFoundError:
            raise RelayError(5, "Receipt not found") from None
        loc = location(
            h.site,
            r.get("repo_id"),
            r.get("transfer_id"),
            r.get("repo_mode") == "shared",
            legacy=a.cmd == "pull",
        )
        check_location(r, loc)
        require(
            r.get("manifest_path") == loc["remote_prefix"] + "manifest.json"
            and valid_sha(r.get("manifest_sha256")),
            "Invalid receipt",
        )
        require(
            not a.transfer_id or a.transfer_id == loc["transfer_id"], "Conflicting ID"
        )
        return loc, r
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


def fetch(h, loc, r=None):
    raw = h.read(loc["repo_id"], loc["remote_prefix"] + "manifest.json")
    sha = digest(raw)
    if r is not None:
        require(sha == r["manifest_sha256"], "Receipt hash mismatch")
    m = validate(Manifest(parse_json(raw)), loc)
    if r is not None:
        require(receipt(m, sha) == r, "Receipt mismatch")
    return m, sha


def present(p, tree):
    item = tree.get(p["remote_path"])
    return bool(
        item
        and item.size == p["size_bytes"]
        and (not item.sha256 or item.sha256.lower() == p["sha256"])
    )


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

    with atomic_output(Path(path), root=root) as temp:
        with temp.open("w", encoding="utf8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())


def preflight(a, c):
    if a.cmd == "push":
        root, sources = scan(
            a.src, a.consume, c.credential_paths, a.part_size, c.token_hashes
        )
        require(
            sources or (a.resume_without_source and not a.dry_run),
            "Source missing or empty",
            7,
        )
        return root, sources
    if a.cmd == "pull" and a.require_persistent_dest:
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
        return root


BOILERPLATE = {".gitattributes", "README.md"}


def boilerplate(h, repo, items):
    if not items.keys() <= BOILERPLATE:
        return None
    records = []
    for name, item in sorted(items.items()):
        if type(item.size) is not int or item.size < 0:
            return None
        sha = (item.sha256 or "").lower()
        if not sha and item.size <= 1024 * 1024:
            raw = h.read(repo, name)
            if len(raw) != item.size:
                return None
            sha = digest(raw)
        if not valid_sha(sha):
            return None
        records.append(dict(path=name, sha256=sha, size_bytes=item.size))
    return records


def push(a, h, c, redactor, source):
    repo = a.repo or f"{a.namespace or h.user}/ms-relay-{a.transfer_id}"
    loc = location(h.site, repo, a.transfer_id, bool(a.repo))
    root, sources = source
    dest = None
    if a.receipt_out:
        dest = checked(a.receipt_out)
        require(
            not dest.is_relative_to(root)
            and dest not in [p.resolve() for p in c.credential_paths],
            "Unsafe receipt destination",
        )
    if a.note:
        require(
            not re.search(r"\\|\b(?:token|password)\s*[:=]", a.note, re.I)
            and all(a.note != p.name for p in c.credential_paths),
            "Unsafe note",
        )
        redactor.check(a.note)
    redactor.check(list(sources) + [repo, root.name])
    if a.compress == "zstd":
        require(zstd_backend(), "Install a zstd backend", 2)
    if a.dry_run:
        m = validate(plan(loc, root, sources, a), loc)
        m.encode(redactor)
        return dict(
            summary(m, {}),
            dry_run=True,
            would_consume_files=list(sources) if a.consume else [],
        )
    base = checked(a.tmp_dir or tempfile.gettempdir())
    identity = f"{h.site}\0{repo}\0{loc['remote_prefix']}\0{a.transfer_id}"
    folder = checked(
        base / (".ms-relay-push-" + digest(identity.encode())[:16]), root=base
    )
    require(
        not folder.is_relative_to(root) and not root.is_relative_to(folder),
        "Push staging overlaps source",
    )
    require(not dest or not dest.is_relative_to(folder), "Receipt overlaps staging")
    with push_lock(folder):
        return _push_locked(a, h, redactor, loc, root, sources, folder, dest)


def _push_locked(a, h, redactor, loc, root, sources, folder, dest):
    repo = loc["repo_id"]
    prefix = loc["remote_prefix"]
    control = prefix + "manifest.json"
    # An interrupted auto-pack can have only a few sources left after consume.
    # In that case consult the existing plan before re-evaluating auto mode.
    resume_pack = (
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
    created = False
    if resume_pack:
        try:
            h.verify_repo(repo, a.visibility)
        except Exception as exc:
            if classify_error(exc).exit_code == 5:
                raise RelayError(2, "Compression requires pack mode") from None
            raise
    elif sources:
        # Check local metadata before permitting a remote mutation.
        candidate = plan(loc, root, sources, a)
        validate(candidate, loc).encode(redactor)
        created = h.prepare(repo, a.visibility)
    else:
        h.verify_repo(repo, a.visibility)
    tree = h.files(repo)

    def checkpoint():
        done = all(p["state"] == "uploaded" for p in m["parts"])
        stamp = now()
        m.update(
            state="complete" if done else "in_progress",
            updated_at=stamp,
            completed_at=stamp if done else None,
            total_part_bytes=sum(p["size_bytes"] for p in m["parts"]),
        )
        raw = validate(m, loc).encode(redactor)
        retry(lambda: h.upload(repo, control, raw, a.visibility), a.retries)
        require(h.read(repo, control) == raw, "Checkpoint not confirmed", 7)
        return digest(raw)

    if control in tree:
        require(a.resume, "Transfer already exists")
        m, sha = fetch(h, loc)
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
            sources.keys() <= set(f["relpath"] for f in m["files"]),
            "New files during resume",
            7,
        )
        for p in m["parts"]:
            if p["state"] == "uploaded":
                require(
                    present(p, tree), "Previously committed part missing or changed", 7
                )
                s = sources.get(p["file_relpath"])
                if s:
                    require(
                        s.slices.get(p["offset_bytes"]) == p["sha256"],
                        "Committed slice differs from source",
                        7,
                    )
        for f in m["files"]:
            s = sources.get(f["relpath"])
            if s:
                require(
                    s.sha == f["sha256"] and s.frozen[2] == f["size_bytes"],
                    "Resume content mismatch",
                    7,
                )
            else:
                require(
                    all(
                        m["parts"][i]["state"] == "uploaded" for i in f["part_indices"]
                    ),
                    "Missing pending source",
                    7,
                )
    else:
        require(sources, "Missing source", 7)
        require(
            not any(n.startswith(prefix + "data/") for n in tree),
            "Unowned data already exists",
        )
        require(not resume_pack, "Compression requires pack mode", 2)
        m = candidate
        if created and not a.repo:
            baseline = boilerplate(h, repo, tree)
            if baseline is not None:
                m["initial_boilerplate"] = baseline
        sha = checkpoint()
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
                    require(present(p, h.files(repo)), "Uploaded part not confirmed", 7)

                retry(upload, a.retries, True)
                p.update(state="uploaded", uploaded_at=now())
                sha = checkpoint()
        if a.consume and ends.get(p["index"]):
            live = h.files(repo)
            require(digest(h.read(repo, control)) == sha, "Checkpoint changed", 7)
            for f in ends[p["index"]]:
                name = f["relpath"]
                if name in sources:
                    require(
                        all(
                            m["parts"][i]["state"] == "uploaded"
                            and present(m["parts"][i], live)
                            for i in f["part_indices"]
                        ),
                        "Unconfirmed part",
                        7,
                    )
                    if not consumed and a.receipt_out:
                        write_json(
                            dest, dict(loc, state="in_progress"), root=dest.parent
                        )
                    sources[name].unlink()
                    consumed.append(name)
    result = receipt(m, sha)
    redactor.check(result)
    if a.receipt_out:
        write_json(dest, result, root=dest.parent)
    return dict(result, consumed_files=consumed)


def clean(a, h, loc, r=None, expected=None):
    repo = loc["repo_id"]
    prefix = loc["remote_prefix"]
    control = prefix + "manifest.json"
    tree = h.files(repo)
    dry = getattr(a, "dry_run", False) or not a.yes
    sha = None
    if control in tree:
        m, sha = fetch(h, loc, r)
        require(not expected or sha == expected, "Manifest changed after pull")
        allowed = {p["remote_path"] for p in m["parts"]}
        h.verify_repo(repo, m["visibility"])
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
        allowed = {
            n
            for n in tree
            if re.fullmatch(
                re.escape(prefix) + r"data/parts/[0-9]{6}\.(?:part|tar(?:\.gz|\.zst)?)",
                n,
            )
        }

    def skip_reason():
        if a.files_only:
            return "FILES_ONLY"
        if not sha or getattr(a, "force_no_manifest", False):
            return "NO_VERIFIED_MANIFEST"
        if (
            loc["repo_mode"] != "ephemeral"
            or repo.split("/")[1] != "ms-relay-" + loc["transfer_id"]
        ):
            return "SHARED_REPOSITORY"
        baseline = m.get("initial_boilerplate")
        if not isinstance(baseline, list):
            return "NO_INITIAL_BOILERPLATE"
        extra = {n: tree[n] for n in tree.keys() - allowed - {control}}
        if not extra.keys() <= BOILERPLATE:
            return "FOREIGN_FILES"
        if baseline != boilerplate(h, repo, extra) or any(
            type(b["size_bytes"]) is not int for b in baseline
        ):
            return "BOILERPLATE_CHANGED"
        return None

    result = dict(
        **loc, dry_run=dry, repo_deleted=False, files_deleted=False, degraded=False
    )

    def unchanged():
        if sha:
            require(
                control in tree and digest(h.read(repo, control)) == sha,
                "Manifest changed during clean",
            )
        else:
            require(control not in tree, "Manifest appeared during clean")

    if not dry:
        tree = h.files(repo)
        unchanged()
    reason = skip_reason()
    url = f"{loc['endpoint']}/datasets/{repo}/settings"
    if reason:
        result.update(skip_reason=reason, manual_delete_url=url)
        if a.strict_delete and not a.files_only:
            raise RelayError(
                8, f"Repository deletion blocked ({reason}) {url}", data=result
            )
    if dry:
        return dict(
            result,
            delete_repo=not reason,
            paths=sorted(allowed & tree.keys()) + ([control] if sha else []),
        )
    if not reason:
        try:
            h.delete_repo(repo)
            return dict(result, repo_deleted=True, files_deleted=True)
        except Exception as exc:
            if not forbidden(exc):
                raise
            if a.strict_delete:
                raise RelayError(
                    3,
                    f"Repository deletion forbidden. {url}",
                    data=dict(
                        result,
                        skip_reason="DELETE_DATASET_FORBIDDEN",
                        manual_delete_url=url,
                    ),
                ) from None
            result.update(
                degraded=True,
                degrade_reason="DELETE_DATASET_FORBIDDEN",
                manual_delete_url=url,
            )
            print(
                "WARNING: repository deletion forbidden. Clearing files only. LFS history may still consume quota.",
                file=sys.stderr,
            )
            tree = h.files(repo)
    while remaining := allowed & tree.keys():
        unchanged()
        batch = sorted(remaining)[:100]
        try:
            h.delete_files(repo, batch)
        except Exception as exc:
            if classify_error(exc).exit_code == 3:
                raise
            tree = h.files(repo)
            if set(batch) <= tree.keys():
                raise
        else:
            tree = h.files(repo)
        require(not set(batch) <= tree.keys(), "No deletion progress", 7)
    if sha:
        if any(n.startswith(prefix + "data/") for n in tree):
            raise RelayError(
                8, f"Foreign payloads remain. Keeping manifest. {url}", data=result
            )
        unchanged()
        h.delete_files(repo, [control])
        require(control not in h.files(repo), "Manifest deletion failed", 7)
    return dict(result, files_deleted=True)


def pull(a, h, loc, r, persistent_root=None):
    m, sha = fetch(h, loc, r)
    require(m["state"] == "complete" or a.allow_incomplete, "Incomplete transfer", 7)
    root = checked(a.dest)
    require(
        persistent_root is None or root == persistent_root,
        "Persistent destination changed",
    )
    require(not root.exists() or root.is_dir(), "Destination must be a directory")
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
            require(
                a.overwrite or not path.exists(), "Different destination file exists"
            )
            wanted.update(f["part_indices"])
    base = checked(a.tmp_dir) if a.tmp_dir else checked(root / STAGE, root=root)
    require(
        not base.is_relative_to(root) or base == root / STAGE,
        "Staging must be separate from payloads",
    )
    stage_id = "staging-" + digest(loc["transfer_id"].encode())[:16]
    stage = checked(base / stage_id / sha[:12], root=base)
    require(
        not root.is_relative_to(stage)
        and (base == root / STAGE or not stage.is_relative_to(root)),
        "Staging overlaps destination",
    )
    stage.mkdir(parents=True, exist_ok=True)
    paths = {i: checked(stage / f"{i:06d}", root=base) for i in sorted(wanted)}
    require(
        all(
            not p.exists() or p.is_file() and p.stat().st_nlink == 1
            for p in paths.values()
        ),
        "Unsafe staging file",
    )

    def get(i):
        p = parts[i]
        path = paths[i]
        if matches(path, p):
            return

        def attempt():
            with tempfile.TemporaryDirectory(dir=stage) as folder:
                file = h.download(loc["repo_id"], p["remote_path"], folder, p)
                require(matches(file, p), "Download verification failed", 7)
                os.replace(file, path)

        retry(attempt, a.retries, True)

    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        list(pool.map(get, sorted(wanted)))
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
        for p in parts:
            path = checked(stage / f"{p['index']:06d}", root=base)
            require(
                not path.exists() or path.is_file() and path.stat().st_nlink == 1,
                "Unsafe staging file",
            )
            path.unlink(missing_ok=True)
        for folder in [stage, stage.parent] + ([] if a.tmp_dir else [base]):
            try:
                folder.rmdir()
            except OSError:
                pass
    result = dict(
        receipt(m, sha),
        restored=len(records) - len(skip),
        skipped=len(skip),
        state=m["state"],
    )
    if a.clean:
        result["clean"] = clean(a, h, loc, r, sha)
    return result


def run(a, h, c, redactor, local=None):
    if a.cmd == "doctor":
        import requests

        with requests.Session() as session:
            bypass = (
                not session.trust_env
                and not session.proxies
                and not urllib.request.getproxies()
            )
        return dict(
            sdk={
                n: importlib.metadata.version(n)
                for n in ("modelscope", "modelscope-hub")
            },
            site=h.site,
            endpoint=SITES[h.site],
            username=h.user,
            network=c.network,
            proxy_bypassed=bypass,
            token_source=c.source,
            token_preview="ms_***" + (c.token[-4:] if len(c.token) > 8 else ""),
            zstd=bool(zstd_backend()),
        )
    if a.cmd == "push":
        return push(a, h, c, redactor, local)
    if a.cmd == "ls":
        repo = repo_name(a.repo or c.default_repo)
        tree = h.files(repo)
        items = []
        for n in sorted(tree):
            match = re.fullmatch("relays/([a-z0-9][a-z0-9._-]{3,63})/manifest.json", n)
            if match:
                try:
                    items.append(
                        summary(
                            fetch(h, location(h.site, repo, match[1], True))[0], tree
                        )
                    )
                except RelayError as exc:
                    if exc.exit_code not in (7, 8):
                        raise
                    items.append(
                        dict(
                            transfer_id=match[1],
                            state="error",
                            error=exc.error_class.value,
                        )
                    )
        return dict(transfers=items)
    loc, r = target(a, h, c)
    if a.cmd == "clean":
        return clean(a, h, loc, r)
    if a.cmd == "pull":
        return pull(a, h, loc, r, local)
    return summary(fetch(h, loc, r)[0], h.files(loc["repo_id"]))
