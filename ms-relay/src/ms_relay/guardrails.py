import hashlib
import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .config import MIB
from .errors import RelayError, require

STAGE = ".ms-relay-staging"


def safe_name(name):
    require(
        isinstance(name, str)
        and 0 < len(name) <= 1024
        and not re.search(r'[\x00-\x1f\ud800-\udfff\\:"<>|?*]', name),
        "Unsafe relative path",
    )
    for item in name.split("/"):
        require(
            item
            and not item.endswith((" ", "."))
            and len(item.encode("utf8")) <= 255
            and item.casefold() != STAGE
            and not re.fullmatch(
                r"(?i)con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³]",
                item.split(".")[0].rstrip(),
            ),
            "Unsafe path component",
        )
    return name


def safe_tree(names):
    seen = {}
    for name in names:
        parts = safe_name(name).split("/")
        for i in range(1, len(parts) + 1):
            p = "/".join(parts[:i])
            prev = seen.get(p.casefold())
            directory = i < len(parts)
            require(
                prev is None or (directory and prev == (p, True)),
                "Duplicate or conflicting paths",
            )
            seen[p.casefold()] = (p, directory)


def checked(path):
    path = Path(path).absolute()
    for p in (*reversed(path.parents), path):
        try:
            s = p.lstat()
        except FileNotFoundError:
            continue
        require(
            not stat.S_ISLNK(s.st_mode)
            and not getattr(s, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT,
            "Link or reparse point blocked",
        )
        require(p == path or stat.S_ISDIR(s.st_mode), "Non-directory ancestor")
    return path.resolve()


def output_path(root, name):
    path = checked(root / safe_name(name))
    require(
        path.is_relative_to(root) and (not path.exists() or path.is_file()),
        "Unsafe output target",
    )
    return path


def sha_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def matches(path, record):
    return (
        path.is_file()
        and path.stat().st_size == record["size_bytes"]
        and sha_file(path) == record["sha256"]
    )


def disk_check(folder, size):
    require(
        shutil.disk_usage(folder).free >= (size * 11 + 9) // 10 + 64 * MIB,
        "Insufficient temporary disk space",
    )


def writable(p):
    require(
        os.access(p, os.W_OK) and p.stat().st_mode & 0o222, "Read-only consume source"
    )


def protect(p):
    content = Path("/content").resolve()
    require(
        p != p.parent
        and not Path.cwd().resolve().is_relative_to(p)
        and not Path.home().resolve().is_relative_to(p)
        and p != content
        and not p.is_mount(),
        "Protected consume root",
    )
    if p.is_relative_to(content):
        require(
            not p.relative_to(content).parts[0].lower().startswith("drive"),
            "Protected Drive path",
        )
    for key in ("ML_INPUT_DIR", "ML_CODE_DIR", "ML_RESUME_DIR"):
        if os.getenv(key):
            guard = Path(os.environ[key]).resolve()
            require(
                not p.is_relative_to(guard) and not guard.is_relative_to(p),
                "Read-only sandbox",
            )
    writable(p)
    writable(p.parent)


def identity(s):
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)


@dataclass(frozen=True)
class Source:
    path: Path
    root: Path
    frozen: tuple
    sha: str
    mode: int
    slices: dict[int, str]

    def verify(self, consume=False):
        require(
            checked(self.path) == self.path and self.path.is_relative_to(self.root),
            "Source escaped root",
        )
        s = self.path.lstat()
        require(
            stat.S_ISREG(s.st_mode) and (not consume or s.st_nlink == 1),
            "Unsafe source identity",
        )
        if identity(s) != self.frozen:
            if identity(s)[2:] != self.frozen[2:]:
                require(sha_file(self.path) == self.sha, "Source content changed", 7)
            raise RelayError(7, "Source identity changed")

    def unlink(self):
        protect(self.path)
        self.verify(True)
        require(sha_file(self.path) == self.sha, "Source changed before consume", 7)
        self.verify(True)
        self.path.unlink()


def freeze(path, limit, size):
    """Bind every raw volume to the exact bytes read during the initial scan."""
    require(size <= limit * 1000000, "Too many slices")
    total = hashlib.sha256()
    slices = {}
    with path.open("rb") as stream:
        for offset in range(0, max(1, size), limit):
            remaining = min(size - offset, limit)
            part = hashlib.sha256()
            while remaining:
                block = stream.read(min(remaining, MIB))
                require(block, "Source shortened during scan", 7)
                total.update(block)
                if size > limit:
                    part.update(block)
                remaining -= len(block)
            slices[offset] = part.hexdigest() if size > limit else total.hexdigest()
        require(not stream.read(1), "Source grew during scan", 7)
    return total.hexdigest(), slices


def scan(src, consume, credentials, limit):
    root = checked(src)
    if consume and root.exists():
        protect(root)
    sources = {}
    seen = set()

    def visit(p):
        require(checked(p) == p and p.is_relative_to(root), "Source escaped root")
        if consume:
            protect(p)
        s = p.lstat()
        if stat.S_ISDIR(s.st_mode):
            for item in sorted(p.iterdir()):
                visit(item)
            return
        require(stat.S_ISREG(s.st_mode), "Only regular files allowed")
        require(
            not any(c.exists() and p.samefile(c) for c in credentials),
            "Credential file in source",
        )
        key = identity(s)[:2]
        require(
            not consume or (s.st_nlink == 1 and key not in seen),
            "Hard link or duplicate identity",
        )
        seen.add(key)
        name = p.name if p == root else p.relative_to(root).as_posix()
        sha, slices = freeze(p, limit, s.st_size)
        source = Source(p, root, identity(s), sha, s.st_mode & 0o777, slices)
        source.verify(consume)
        sources[name] = source

    if root.exists():
        visit(root)
    safe_tree(sources)
    return root, dict(sorted(sources.items()))


@contextmanager
def atomic_output(path, overwrite=True):
    checked(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        yield temp
        checked(path)
        require(overwrite or not path.exists(), "Output exists")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
