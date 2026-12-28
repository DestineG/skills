"""Canonical v1 plans and validated local single-site and mirror receipts."""

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import TypedDict

from . import __version__
from .config import MIB, SITES, validate_transfer_id
from .errors import RelayError, require
from .guardrails import checked, safe_name, safe_tree


class FileRecord(TypedDict):
    relpath: str
    size_bytes: int
    mode: int
    sha256: str | None
    split: bool
    part_indices: list[int]


class PartRecord(TypedDict):
    index: int
    kind: str
    remote_path: str
    size_bytes: int
    sha256: str | None
    state: str
    uploaded_at: str | None
    file_relpath: str | None
    offset_bytes: int
    members: list[str]


class Receipt(TypedDict):
    schema_version: int
    transfer_id: str
    repo_id: str
    repo_mode: str
    site: str
    endpoint: str
    remote_prefix: str
    manifest_path: str
    manifest_sha256: str
    mode: str
    total_files: int
    total_parts: int
    total_source_bytes: int
    completed_at: str | None


class MirrorReceipt(TypedDict):
    schema_version: int
    content_sha256: str
    source_name: str
    source_kind: str
    total_files: int
    total_source_bytes: int
    replicated_at: str
    endpoints: dict[str, Receipt]


class Manifest(dict):
    def encode(self, redactor):
        redactor.check(self)
        return json.dumps(
            self, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()


def now():
    return datetime.now(UTC).isoformat()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def content_identity(m: dict) -> dict:
    """Source fields shared by a manifest, its mirror receipt and its digest."""
    return {
        key: m[key]
        for key in ("source_kind", "source_name", "total_files", "total_source_bytes")
    }


def content_digest(m: dict) -> str:
    """Hash exact file identities independently of the site and part layout."""
    inventory = content_identity(m)
    inventory["files"] = [
        {key: f[key] for key in ("relpath", "size_bytes", "mode", "sha256")}
        for f in sorted(m["files"], key=lambda f: f["relpath"])
    ]
    return digest(
        json.dumps(
            inventory, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    )


def valid_sha(s):
    return isinstance(s, str) and re.fullmatch("[a-f0-9]{64}", s)


def repo_name(repo):
    require(
        isinstance(repo, str)
        and re.fullmatch(r"[a-zA-Z0-9_][\w.-]*/[a-zA-Z0-9_][\w.-]*", repo),
        "Expected namespace/repository",
    )
    return safe_name(repo)


def location(site, repo, tid, shared, *, legacy=False):
    validate_transfer_id(tid, 8, legacy=legacy)
    # A historical trailing dot is remote metadata, never a local path.
    if legacy and not shared and isinstance(repo, str) and repo.endswith("."):
        repo_name(repo + "x")
    else:
        repo_name(repo)
    require(
        site in SITES and (shared or repo.split("/")[1] == "ms-relay-" + tid),
        "Site or repository mismatch",
    )
    return {
        "schema_version": 1,
        "site": site,
        "endpoint": SITES[site],
        "repo_id": repo,
        "transfer_id": tid,
        "repo_mode": "shared" if shared else "ephemeral",
        "remote_prefix": f"relays/{tid}/" if shared else "",
    }


def check_location(obj, loc):
    require(
        obj.get("schema_version") == 1 and type(obj["schema_version"]) is int,
        "Unsupported schema",
        7,
    )
    require(all(obj.get(k) == v for k, v in loc.items()), "Relay identity mismatch")


def receipt(m, sha):
    return Receipt(
        **{k: m[k] for k in Receipt.__annotations__ if not k.startswith("manifest_")},
        manifest_path=m["remote_prefix"] + "manifest.json",
        manifest_sha256=sha,
    )


def read_locator(path, *, resume=False, legacy=False):
    """Return (location, receipt), with no single location for a v2 mirror."""
    entries, mirror = read_receipt_entries(path, resume=resume, legacy=legacy)
    return (None, mirror) if mirror else next(iter(entries.values()))


def read_receipt_entries(path, *, resume=False, legacy=False):
    """Keep the location and receipt validated together for each site."""
    try:
        file = checked(path)
        if not file.exists():
            raise FileNotFoundError
        require(file.is_file(), "Expected a receipt file")
        with file.open("rb") as stream:
            raw = stream.read(MIB + 1)
        require(len(raw) <= MIB, "Oversized receipt")
        obj = parse_json(raw)
    except FileNotFoundError:
        raise RelayError(5, "Receipt not found") from None
    version = obj.get("schema_version")
    require(type(version) is int and version in (1, 2), "Unsupported schema", 7)
    if version == 2:
        entries = _mirror_entries(obj)
        require(not resume, "Cannot resume a push from a mirror receipt")
        return entries, obj
    loc, entry = validate_receipt(obj, resume=resume, legacy=legacy)
    return {loc["site"]: (loc, entry)}, None


def validate_receipt(obj, *, resume=False, legacy=False):
    """Validate a v1 receipt or, for push resume only, its write-ahead locator."""
    require(isinstance(obj, dict), "Expected a v1 receipt")
    site = obj.get("site")
    require(isinstance(site, str) and site in SITES, "Unknown receipt site")
    loc = location(
        site,
        obj.get("repo_id"),
        obj.get("transfer_id"),
        obj.get("repo_mode") == "shared",
        legacy=legacy,
    )
    check_location(obj, loc)
    if resume and obj.get("state") == "in_progress":
        require(obj.keys() == loc.keys() | {"state"}, "Invalid resume locator")
        return loc, None
    require(
        obj.keys() == Receipt.__annotations__.keys()
        and obj["manifest_path"] == loc["remote_prefix"] + "manifest.json"
        and valid_sha(obj["manifest_sha256"])
        and obj["mode"] in ("raw", "pack")
        and all(
            type(obj[key]) is int and obj[key] >= minimum
            for key, minimum in (
                ("total_files", 1),
                ("total_parts", 1),
                ("total_source_bytes", 0),
            )
        )
        and max(obj["total_files"], obj["total_parts"]) <= 1000000,
        "Invalid v1 receipt",
    )
    _receipt_timestamp(obj["completed_at"])
    return loc, obj


def _receipt_timestamp(value):
    try:
        require(timestamp(value), "Invalid receipt timestamp")
    except (ValueError, OverflowError):
        raise RelayError(8, "Invalid receipt timestamp") from None


def validate_mirror(obj: dict) -> MirrorReceipt:
    """Check every endpoint locally, including sites the caller will not use."""
    _mirror_entries(obj)
    return obj


def _mirror_entries(obj):
    require(
        isinstance(obj, dict)
        and type(obj.get("schema_version")) is int
        and obj["schema_version"] == 2,
        "Unsupported schema",
        7,
    )
    require(
        obj.keys() == MirrorReceipt.__annotations__.keys()
        and valid_sha(obj["content_sha256"])
        and "/" not in safe_name(obj["source_name"])
        and obj["source_kind"] in ("file", "directory")
        and type(obj["total_files"]) is int
        and 0 < obj["total_files"] <= 1000000
        and (obj["source_kind"] != "file" or obj["total_files"] == 1)
        and type(obj["total_source_bytes"]) is int
        and obj["total_source_bytes"] >= 0,
        "Invalid v2 receipt",
    )
    _receipt_timestamp(obj["replicated_at"])
    endpoints = obj["endpoints"]
    require(
        isinstance(endpoints, dict) and endpoints and endpoints.keys() <= SITES.keys(),
        "Invalid mirror endpoints",
    )
    entries = {}
    for site, entry in endpoints.items():
        loc, r = validate_receipt(entry)
        require(
            loc["site"] == site
            and r["total_files"] == obj["total_files"]
            and r["total_source_bytes"] == obj["total_source_bytes"],
            "Mirror endpoint mismatch",
        )
        entries[site] = loc, r
    return entries


def auto_mode(kind, files):
    if kind == "file":
        return "raw"
    return (
        "raw"
        if len(files) <= 20
        and all(f["relpath"].count("/") <= 3 for f in files)
        and sum(f["size_bytes"] < MIB for f in files) <= 10
        else "pack"
    )


def layout(files, mode, compress, limit, prefix):
    require(
        mode in ("raw", "pack")
        and compress in ("none", "gzip", "zstd")
        and (mode == "pack" or compress == "none"),
        "Incompatible mode",
        7,
    )
    require(
        type(limit) is int and MIB <= limit <= 50 * 1024 * MIB, "Invalid part size", 7
    )
    parts = []
    group = []
    used = 0

    def add(items, raw=False, offset=0, size=0):
        i = len(parts)
        require(i < 1000000, "Too many parts")
        ext = (
            ".part"
            if raw
            else ".tar" + {"none": "", "gzip": ".gz", "zstd": ".zst"}[compress]
        )
        for f in items:
            f["part_indices"].append(i)
        parts.append(
            PartRecord(
                index=i,
                kind=("raw_slice" if items[0]["split"] else "raw_file")
                if raw
                else "tar_volume",
                remote_path=f"{prefix}data/parts/{i:06d}{ext}",
                size_bytes=size,
                sha256=None,
                state="pending",
                uploaded_at=None,
                file_relpath=items[0]["relpath"] if raw else None,
                offset_bytes=offset,
                members=[] if raw else [f["relpath"] for f in items],
            )
        )

    for f in files:
        size = f["size_bytes"]
        f.update(split=size > limit, part_indices=[])
        if group and (used + size > limit or len(group) >= 100000):
            add(group)
            group = []
            used = 0
        if mode == "raw" or size > limit:
            require(size <= limit * 1000000, "File too large")
            for offset in range(0, max(size, 1), limit):
                add([f], True, offset, min(limit, size - offset))
        else:
            group.append(f)
            used += size
    if group:
        add(group)
    return parts


def plan(loc, root, sources, a):
    require(sources, "Source missing or empty", 7)
    kind = "file" if root.is_file() else "directory"
    files = [
        FileRecord(
            relpath=n,
            size_bytes=s.frozen[2],
            mode=s.mode,
            sha256=s.sha,
            split=False,
            part_indices=[],
        )
        for n, s in sources.items()
    ]
    mode = auto_mode(kind, files) if a.mode == "auto" else a.mode
    require(mode != "raw" or a.compress == "none", "Compression requires pack mode", 2)
    parts = layout(files, mode, a.compress, a.part_size, loc["remote_prefix"])
    stamp = now()
    return Manifest(
        **loc,
        tool="ms-relay",
        tool_version=__version__,
        state="in_progress",
        visibility=a.visibility,
        mode=mode,
        compress=a.compress,
        part_size_bytes=a.part_size,
        source_kind=kind,
        source_name=root.name,
        total_files=len(files),
        total_source_bytes=sum(f["size_bytes"] for f in files),
        total_parts=len(parts),
        total_part_bytes=sum(p["size_bytes"] for p in parts),
        created_at=stamp,
        updated_at=stamp,
        completed_at=None,
        note=a.note,
        files=files,
        parts=parts,
    )


def parse_json(raw, *, code=7):
    def unique(items):
        obj = dict(items)
        require(len(obj) == len(items), "Duplicate JSON key", code)
        return obj

    try:
        obj = json.loads(raw, object_pairs_hook=unique)
        require(isinstance(obj, dict), "Expected JSON object", code)
        return obj
    except (ValueError, RecursionError):
        raise RelayError(code, "Invalid JSON") from None


def timestamp(s):
    return isinstance(s, str) and datetime.fromisoformat(s).tzinfo == UTC


def validate(m, loc):
    check_location(m, loc)
    try:
        require(
            m["tool"] == "ms-relay"
            and isinstance(m["tool_version"], str)
            and m["tool_version"]
            and m["visibility"] in ("private", "public"),
            "Unknown manifest owner",
        )
        require(
            m["note"] is None or isinstance(m["note"], str) and "\\" not in m["note"],
            "Invalid note",
        )
        require(
            all(
                type(m[k]) is int
                for k in (
                    "total_files",
                    "total_parts",
                    "total_part_bytes",
                    "total_source_bytes",
                )
            ),
            "Invalid totals",
            7,
        )
        require(
            "/" not in safe_name(m["source_name"])
            and m["source_kind"] in ("file", "directory"),
            "Invalid source",
        )
        files, parts = m["files"], m["parts"]
        require(
            isinstance(files, list)
            and isinstance(parts, list)
            and 0 < len(files) <= 1000000
            and 0 < len(parts) <= 1000000,
            "Invalid record counts",
            7,
        )
        safe_tree(f["relpath"] for f in files)
        if m["source_kind"] == "file":
            require(
                len(files) == 1 and files[0]["relpath"] == m["source_name"],
                "Invalid file source",
                7,
            )
        for f in files:
            require(
                type(f["size_bytes"]) is int
                and f["size_bytes"] >= 0
                and type(f["mode"]) is int
                and 0 <= f["mode"] <= 511
                and (f["sha256"] is None or valid_sha(f["sha256"])),
                "Invalid file record",
                7,
            )
            require(
                type(f["split"]) is bool
                and isinstance(f["part_indices"], list)
                and all(type(i) is int for i in f["part_indices"]),
                "Invalid slice indices",
                7,
            )
            require(
                f["size_bytes"] <= len(parts) * m["part_size_bytes"],
                "Oversized source record",
                7,
            )
        expected = [dict(f) for f in files]
        canonical = layout(
            expected,
            m["mode"],
            m["compress"],
            m["part_size_bytes"],
            loc["remote_prefix"],
        )
        require(
            files == expected
            and len(parts) == len(canonical) == m["total_parts"]
            and len(files) == m["total_files"],
            "Inconsistent layout",
            7,
        )
        for p, c in zip(parts, canonical):
            require(
                p["remote_path"] == c["remote_path"]
                and p["members"] == c["members"]
                and p["file_relpath"] == c["file_relpath"],
                "Unsafe part mapping",
            )
            require(
                type(p["index"]) is int
                and type(p["offset_bytes"]) is int
                and all(p[k] == c[k] for k in ("index", "kind", "offset_bytes")),
                "Invalid part",
                7,
            )
            require(
                type(p["size_bytes"]) is int
                and (
                    p["size_bytes"] == c["size_bytes"]
                    if not c["members"]
                    else 0 <= p["size_bytes"] <= 64 * 1024 * MIB
                ),
                "Invalid size",
                7,
            )
            if p["state"] == "uploaded":
                require(
                    valid_sha(p["sha256"])
                    and timestamp(p["uploaded_at"])
                    and (not c["members"] or p["size_bytes"] > 0),
                    "Invalid upload record",
                    7,
                )
            else:
                require(
                    p["state"] == "pending"
                    and p["sha256"] is None
                    and p["uploaded_at"] is None,
                    "Invalid pending record",
                    7,
                )
        complete = all(p["state"] == "uploaded" for p in parts) and all(
            valid_sha(f["sha256"]) for f in files
        )
        require(
            m["state"] == ("complete" if complete else "in_progress")
            and timestamp(m["created_at"])
            and timestamp(m["updated_at"])
            and (
                timestamp(m["completed_at"]) if complete else m["completed_at"] is None
            ),
            "Inconsistent state",
            7,
        )
        require(
            sum(p["size_bytes"] for p in parts) == m["total_part_bytes"]
            and sum(f["size_bytes"] for f in files) == m["total_source_bytes"],
            "Inconsistent totals",
            7,
        )
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise RelayError(7, "Malformed manifest") from None
    return m
