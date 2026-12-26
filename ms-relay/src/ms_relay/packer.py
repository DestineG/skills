"""Bounded volume creation and streaming two-pass extraction."""

import gzip
import hashlib
import os
import shutil
import stat
import subprocess
import tarfile
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from .config import MIB
from .errors import RelayError, require
from .guardrails import atomic_output, checked, disk_check, output_path, safe_name

_ZSTD_TIMEOUT = 3600  # Whole process, including streaming up to 50 GiB per volume.
_ZSTD_REAP_TIMEOUT = 5


def zstd_backend():
    try:
        from compression import zstd

        return zstd
    except ImportError:
        try:
            import zstandard

            return zstandard
        except ImportError:
            return shutil.which("zstd")


class HashReader:
    def __init__(self, stream):
        self.stream = stream
        self.hash = hashlib.sha256()

    def read(self, size):
        block = self.stream.read(size)
        self.hash.update(block)
        return block


class HashWriter:
    def __init__(self, stream):
        self.stream = stream
        self.hash = hashlib.sha256()

    def write(self, b):
        self.hash.update(b)
        return self.stream.write(b)

    def flush(self):
        self.stream.flush()

    def tell(self):
        return self.stream.tell()


@contextmanager
def _external_zstd(z, stream, write):
    # Popen.__exit__ waits indefinitely. Own the pipe and the child separately.
    proc = subprocess.Popen(
        [z, "-q", "-c" if write else "-dc"],
        stdin=subprocess.PIPE if write else stream,
        stdout=stream.stream if write else subprocess.PIPE,
    )
    pipe = proc.stdin if write else proc.stdout
    expired = threading.Event()

    def stop():
        # Attempt both operations even if the child raced us or cleanup fails.
        with suppress(Exception):
            proc.kill()
        with suppress(Exception):
            proc.wait(timeout=_ZSTD_REAP_TIMEOUT)

    def expire():
        if proc.poll() is None:
            expired.set()
            stop()

    # A stalled child can block read, write or close before we reach wait().
    deadline = time.monotonic() + _ZSTD_TIMEOUT
    timer = threading.Timer(_ZSTD_TIMEOUT, expire)
    timer.daemon = True
    try:
        timer.start()
        try:
            yield pipe
            pipe.close()
        except (OSError, EOFError, tarfile.TarError) as exc:
            if expired.is_set():
                raise RelayError(6, "zstd timed out") from exc
            raise
        finally:
            timer.cancel()
            timer.join(timeout=_ZSTD_REAP_TIMEOUT)
        require(not expired.is_set(), "zstd timed out", 6)
        try:
            status = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as exc:
            raise RelayError(6, "zstd timed out") from exc
    except BaseException:
        if proc.returncode is None:
            stop()
        with suppress(Exception):
            pipe.close()
        raise
    require(status == 0, "zstd failed", 7)


@contextmanager
def codec(stream, compression, write):
    mode = "wb" if write else "rb"
    if compression == "none":
        yield stream
    elif compression == "gzip":
        with gzip.GzipFile(filename="", fileobj=stream, mode=mode, mtime=0) as f:
            yield f
    else:
        z = zstd_backend()
        require(z, "Install a zstd backend", 2)
        if isinstance(z, str):
            with _external_zstd(z, stream, write) as pipe:
                yield pipe
        elif hasattr(z, "ZstdFile"):
            with z.ZstdFile(stream, mode) as f:
                yield f
        else:
            ctx = (
                z.ZstdCompressor().stream_writer(stream, closefd=False)
                if write
                else z.ZstdDecompressor().stream_reader(stream, closefd=False)
            )
            with ctx as f:
                yield f


def copy_exact(src, dst, size):
    while size:
        block = src.read(min(MIB, size))
        require(block, "Unexpected EOF", 7)
        dst.write(block)
        size -= len(block)


@contextmanager
def push_lock(folder, *, operation="push"):
    # Keep the empty lock file between runs. Unlinking it could let another
    # process lock a new inode while a contender still has the old one open.
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = checked(folder / ".active.lock", root=folder)
    require(not path.exists() or path.is_file(), f"Unsafe {operation} lock")
    with path.open("a+b") as lock:
        fd = lock.fileno()
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == 0,
            f"Unsafe {operation} lock",
        )
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RelayError(8, f"Cannot acquire exclusive {operation} lock") from None
        try:
            yield
        finally:
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def volume(folder, p, sources, compression, consume):
    names = p["members"]
    expected = (
        sum(sources[n].frozen[2] + 4096 for n in names) + 10240
        if names
        else p["size_bytes"]
    )
    path = checked(folder / Path(p["remote_path"]).name, root=folder)
    disk_check(folder.parent, expected)
    try:
        out = path.open("xb")
    except FileExistsError:
        raise RelayError(8, "Push staging file exists") from None
    created = os.fstat(out.fileno())

    def cleanup():
        checked(path, root=folder)
        if path.exists():
            require(os.path.samestat(created, path.stat()), "Push staging file changed")
            path.unlink()

    try:
        with out:
            writer = HashWriter(out)
            if names:
                with (
                    codec(writer, compression, True) as stream,
                    tarfile.open(
                        fileobj=stream, mode="w|", format=tarfile.PAX_FORMAT
                    ) as tar,
                ):
                    for name in names:
                        s = sources[name]
                        s.verify(consume)
                        info = tarfile.TarInfo(name)
                        info.mode = s.mode
                        info.size = s.frozen[2]
                        with s.path.open("rb") as file:
                            reader = HashReader(file)
                            tar.addfile(info, reader)
                            require(
                                reader.hash.hexdigest() == s.sha,
                                "Source changed while packing",
                                7,
                            )
                        s.verify(consume)
            else:
                s = sources[p["file_relpath"]]
                s.verify(consume)
                with s.path.open("rb") as file:
                    file.seek(p["offset_bytes"])
                    copy_exact(file, writer, p["size_bytes"])
                require(
                    writer.hash.hexdigest() == s.slices[p["offset_bytes"]],
                    "Slice changed since scan",
                    7,
                )
                s.verify(consume)
        # CLI zstd writes to a file descriptor, bypassing Python's write hook.
        if names and compression == "zstd" and isinstance(zstd_backend(), str):
            with path.open("rb") as file:
                writer.hash = hashlib.file_digest(file, "sha256")
        yield path, writer.hash.hexdigest()
    except BaseException:
        with suppress(Exception):
            cleanup()
        raise
    else:
        cleanup()


class BoundedTar(tarfile.TarInfo):
    def _proc_member(self, tar):
        require(
            self.type
            in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE, tarfile.XHDTYPE),
            "Unsafe tar member type",
        )
        if self.type == tarfile.XHDTYPE:
            require(0 <= self.size <= 65536, "Oversized PAX header")
        return super()._proc_member(tar)


@contextmanager
def publish(root, f, overwrite):
    path = output_path(root, f["relpath"])
    with atomic_output(path, overwrite, root=root) as tmp:
        with tmp.open("wb") as stream:
            writer = HashWriter(stream)
            yield writer
            require(
                writer.tell() == f["size_bytes"]
                and writer.hash.hexdigest() == f["sha256"],
                "Output verification failed",
                7,
            )
        require(output_path(root, f["relpath"]) == path, "Target changed")
        if os.name != "nt":
            tmp.chmod(f["mode"] | 0o400)


def tar_pass(path, p, compression, records, root=None, skip=(), overwrite=False):
    remaining = set(p["members"])
    dirs = set()
    for name in remaining:
        components = name.split("/")
        dirs.update("/".join(components[:i]) for i in range(1, len(components)))
    try:
        with (
            path.open("rb") as raw,
            codec(raw, compression, False) as stream,
            tarfile.open(fileobj=stream, mode="r|", tarinfo=BoundedTar) as tar,
        ):
            for i, item in enumerate(tar):
                require(
                    i < 200000 and not item.sparse,
                    "Unsafe tar member count or sparse file",
                )
                name = safe_name(item.name)
                if item.isdir():
                    require(name in dirs and item.size == 0, "Unexpected tar directory")
                    dirs.remove(name)
                    continue
                require(
                    item.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
                    and name in remaining
                    and item.size == records[name]["size_bytes"],
                    "Unexpected tar member or size",
                )
                remaining.remove(name)
                if root is None:
                    with tar.extractfile(item) as src:
                        require(
                            hashlib.file_digest(src, "sha256").hexdigest()
                            == records[name]["sha256"],
                            "Tar content mismatch",
                            7,
                        )
                elif name not in skip:
                    with (
                        tar.extractfile(item) as src,
                        publish(root, records[name], overwrite) as dst,
                    ):
                        copy_exact(src, dst, item.size)
            require(not remaining, "Missing tar members")
            # Drain the bounded, zero-filled record padding and verify the codec trailer.
            tail = stream.read(10241)
            require(len(tail) <= 10240 and not any(tail), "Unexpected archive trailer")
    except (tarfile.TarError, EOFError, gzip.BadGzipFile, RecursionError) as exc:
        raise RelayError(7, "Damaged archive") from exc


def restore(root, parts, records, paths, skip, compression, overwrite):
    for i, path in paths.items():
        if parts[i]["members"]:
            tar_pass(path, parts[i], compression, records)
    for i, path in paths.items():
        if parts[i]["members"]:
            tar_pass(path, parts[i], compression, records, root, skip, overwrite)
    for name, f in records.items():
        if name in skip or parts[f["part_indices"][0]]["members"]:
            continue
        with publish(root, f, overwrite) as dst:
            for i in f["part_indices"]:
                with paths[i].open("rb") as src:
                    copy_exact(src, dst, parts[i]["size_bytes"])
