"""Safety guardrails for VM paths, Drive paths, and destructive operations."""

from __future__ import annotations

import posixpath
import re

from colab_drive_bridge.results import GuardrailError

_TAG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_FUSE_PREFIX = "/content/drive"


def _has_dotdot(path: str) -> bool:
    normalized = path.replace("\\", "/")
    return ".." in [seg for seg in normalized.split("/") if seg]


def validate_vm_path(path: str, *, label: str = "VM path") -> str:
    """Validate a Colab VM filesystem path.

    Rejects empty paths, `..` traversal, and any `/content/drive` FUSE path.
    """
    cleaned = path.strip()
    if not cleaned:
        raise GuardrailError(f"{label} must not be empty.")
    if _has_dotdot(cleaned):
        raise GuardrailError(f"{label} must not contain '..' path traversal: {path!r}")

    posix_path = re.sub(r"^/+", "/", cleaned.replace("\\", "/"))
    norm = posixpath.normpath(posix_path)
    if norm == _FUSE_PREFIX or norm.startswith(_FUSE_PREFIX + "/"):
        raise GuardrailError(
            f"{label} targets FUSE mount '{_FUSE_PREFIX}' ({path!r}); "
            "always operate on Colab local SSD (e.g. /content/...)."
        )
    return cleaned


def validate_remote_path_no_traversal(path: str, *, label: str = "remote path") -> str:
    """Reject `..` traversal segments in a Google Drive / rclone path."""
    cleaned = path.strip()
    subpath = cleaned.split(":", 1)[1] if ":" in cleaned else cleaned
    if _has_dotdot(subpath):
        raise GuardrailError(f"{label} must not contain '..' path traversal: {path!r}")
    return cleaned


def validate_drive_rm_target(
    raw_path: str,
    resolved_target: str,
    *,
    remote_name: str,
    hub_root: str,
) -> None:
    """Block catastrophic `drive rm` targets (empty, `/`, remote root, hub root, `..`)."""
    raw = raw_path.strip()
    if not raw or raw in ("/", "\\", "."):
        raise GuardrailError(
            f"Refusing to delete empty or root path {raw_path!r}. Specify a concrete subpath."
        )
    if _has_dotdot(raw):
        raise GuardrailError(f"Refusing to delete path containing '..': {raw_path!r}")

    if ":" not in resolved_target:
        raise GuardrailError(f"Invalid resolved remote target: {resolved_target!r}")

    _remote, subpath = resolved_target.split(":", 1)
    if _has_dotdot(subpath):
        raise GuardrailError(f"Refusing to delete path containing '..': {resolved_target!r}")

    stripped_subpath = posixpath.normpath(subpath).strip("/")
    if not stripped_subpath or stripped_subpath == ".":
        raise GuardrailError(
            f"Refusing to delete Drive remote root {resolved_target!r}."
        )

    hub_clean = hub_root.strip("/")
    if hub_clean and stripped_subpath == hub_clean:
        raise GuardrailError(
            f"Refusing to delete hub root {resolved_target!r}. Specify a child path inside {hub_clean}/."
        )


def require_sync_confirmation(sync: bool, yes: bool) -> None:
    """Require explicit `--yes` when `--sync` (destructive mirror) is requested."""
    if sync and not yes:
        raise GuardrailError(
            "--sync can permanently delete files at the destination; pass --yes to confirm."
        )


def validate_tag(tag: str) -> str:
    """Validate a job/watcher tag identifier."""
    cleaned = tag.strip()
    if not cleaned or not _TAG_RE.match(cleaned) or cleaned in (".", ".."):
        raise GuardrailError(
            f"Invalid tag {tag!r}: must match [A-Za-z0-9._-]+ and not be '.' or '..'."
        )
    return cleaned


def validate_snapshot_name(name: str) -> str:
    """Validate a snapshot name."""
    cleaned = name.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or _has_dotdot(cleaned) or cleaned == ".":
        raise GuardrailError(
            f"Invalid snapshot name {name!r}: must be a single path segment without '/' or '..'."
        )
    return cleaned
