"""Unit tests for pure-Python Google Drive v3 (`drive-api`) backend across vm_drive_api, remote, config, results, and cli."""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Iterator, Mapping

import pytest
from typer.testing import CliRunner

from colab_drive_bridge import cli, vm_drive_api
from colab_drive_bridge.cli import app
from colab_drive_bridge.config import BridgeConfig, extract_drive_oauth_from_rclone_conf
from colab_drive_bridge.remote import (
    STAGED_DRIVE_API_SCRIPT,
    STAGED_DRIVE_OAUTH_JSON,
    render_bootstrap_script,
    render_cleanup_oauth_script,
    render_job_inspect_python,
    render_pack_script,
    render_transfer_script,
    render_unpack_script,
    render_watch_start_script,
)
from colab_drive_bridge.results import BridgeError, ExitCode, classify_error
from colab_drive_bridge.vm_drive_api import (
    DRIVE_API_BASE,
    DRIVE_UPLOAD_BASE,
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    FOLDER_MIME,
    DriveApiError,
    DriveV3Client,
    HttpResponse,
    HttpTransport,
    normalize_drive_path,
)

cli_runner = CliRunner()


def _find_bash() -> str | None:
    git_bin = shutil.which("git")
    if git_bin:
        git_root = Path(git_bin).resolve().parent.parent
        for rel in ("bin/bash.exe", "usr/bin/bash.exe"):
            cand = git_root / rel
            if cand.is_file():
                return str(cand)
    bash = shutil.which("bash")
    if bash and "WindowsApps" not in bash:
        return bash
    return None


BASH_BIN = _find_bash()


def _assert_bash_syntax_ok(script: str) -> None:
    if not BASH_BIN:
        pytest.skip("No native bash available for bash -n check")
    proc = subprocess.run([BASH_BIN, "-n"], input=script, text=True, capture_output=True, encoding="utf-8")
    assert proc.returncode == 0, f"bash -n failed:\n{proc.stderr}\n--- SCRIPT ---\n{script}"


# ---------------------------------------------------------------------------
# In-memory fake Google Drive v3 HTTP server (100% offline, thread-safe)
# ---------------------------------------------------------------------------


class FakeDriveTransport(HttpTransport):
    """In-memory mock of Google OAuth2 + Drive v3 REST API with fault injection."""

    def __init__(self) -> None:
        super().__init__()
        self.lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self.token_calls = 0
        self.current_token = "tok_0"
        self.next_id = 1
        # id -> {id, name, mimeType, parents, data, trashed, modifiedTime}
        self.items: dict[str, dict[str, Any]] = {
            "root": {
                "id": "root",
                "name": "",
                "mimeType": FOLDER_MIME,
                "parents": [],
                "data": b"",
                "trashed": False,
                "modifiedTime": "2026-12-12T00:00:00Z",
            }
        }
        # upload_uri -> {mode, file_id, parent_id, name, total_size, buf}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.hooks: list[Any] = []

    def _new_id(self, prefix: str = "id") -> str:
        val = f"{prefix}_{self.next_id}"
        self.next_id += 1
        return val

    def _meta(self, item: dict[str, Any]) -> dict[str, Any]:
        is_dir = item["mimeType"] == FOLDER_MIME
        raw = item.get("data") or b""
        out: dict[str, Any] = {
            "id": item["id"],
            "name": item["name"],
            "mimeType": item["mimeType"],
            "modifiedTime": item["modifiedTime"],
            "parents": list(item.get("parents") or []),
        }
        if not is_dir:
            out["size"] = str(len(raw))
            out["md5Checksum"] = hashlib.md5(raw).hexdigest()
        return out

    def add_folder(self, parent_id: str, name: str, *, fid: str | None = None) -> str:
        with self.lock:
            oid = fid or self._new_id("dir")
            self.items[oid] = {
                "id": oid,
                "name": name,
                "mimeType": FOLDER_MIME,
                "parents": [parent_id],
                "data": b"",
                "trashed": False,
                "modifiedTime": f"2026-12-12T00:00:{self.next_id:02d}Z",
            }
            return oid

    def add_file(self, parent_id: str, name: str, data: bytes, *, fid: str | None = None) -> str:
        with self.lock:
            oid = fid or self._new_id("file")
            self.items[oid] = {
                "id": oid,
                "name": name,
                "mimeType": "application/octet-stream",
                "parents": [parent_id],
                "data": bytes(data),
                "trashed": False,
                "modifiedTime": f"2026-12-12T00:00:{self.next_id:02d}Z",
            }
            return oid

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        data: bytes | Mapping[str, str] | None = None,
        json_body: Any = None,
        stream: bool = False,
        timeout: float = 120.0,
    ) -> HttpResponse:
        rec = {
            "method": method,
            "url": url,
            "headers": dict(headers or {}),
            "params": dict(params or {}),
            "json_body": json_body,
            "data_len": len(data) if isinstance(data, (bytes, bytearray)) else None,
        }
        with self.lock:
            self.calls.append(rec)
            hooks_snapshot = list(self.hooks)

        for hook in hooks_snapshot:
            res = hook(method, url, headers or {}, params or {}, data, json_body)
            if res is not None:
                return res

        # 1. OAuth token refresh
        if url.endswith("/token"):
            with self.lock:
                self.token_calls += 1
                self.current_token = f"tok_{self.token_calls}"
                tok = self.current_token
            body = json.dumps({"access_token": tok, "expires_in": 3600, "token_type": "Bearer"}).encode("utf-8")
            return HttpResponse(200, {"content-type": "application/json"}, body=body)

        # 2. Drive about
        if url == f"{DRIVE_API_BASE}/about":
            body = json.dumps({"storageQuota": {"limit": "100000", "usage": "100"}}).encode("utf-8")
            return HttpResponse(200, {"content-type": "application/json"}, body=body)

        # 3. Resumable upload session PUT
        if url.startswith("https://upload.fake/session/"):
            return self._handle_resumable_put(url, headers or {}, data if isinstance(data, bytes) else b"")

        # 4. Resumable upload init
        if url.startswith(f"{DRIVE_UPLOAD_BASE}/files"):
            with self.lock:
                sess_id = self._new_id("sess")
                sess_uri = f"https://upload.fake/session/{sess_id}"
                existing_id = url.rsplit("/", 1)[1] if method == "PATCH" else None
                meta = json_body or {}
                total = int((headers or {}).get("X-Upload-Content-Length", "0"))
                self.sessions[sess_uri] = {
                    "mode": method,
                    "file_id": existing_id,
                    "parent_id": (meta.get("parents") or ["root"])[0] if method == "POST" else None,
                    "name": meta.get("name", ""),
                    "total_size": total,
                    "buf": bytearray(),
                }
            return HttpResponse(200, {"location": sess_uri}, body=b"")

        # 5. List / query files
        if method == "GET" and url == f"{DRIVE_API_BASE}/files":
            q = str((params or {}).get("q") or "")
            m_par = re.search(r"'([^']+)' in parents", q)
            m_name = re.search(r"name = '((?:\\'|[^'])*)'", q)
            folders_only = f"mimeType = '{FOLDER_MIME}'" in q
            par_id = m_par.group(1) if m_par else None
            wanted_name = m_name.group(1).replace("\\'", "'") if m_name else None
            with self.lock:
                matched = []
                for item in self.items.values():
                    if item["trashed"]:
                        continue
                    if par_id is not None and par_id not in (item.get("parents") or []):
                        continue
                    if wanted_name is not None and item["name"] != wanted_name:
                        continue
                    if folders_only and item["mimeType"] != FOLDER_MIME:
                        continue
                    matched.append(self._meta(item))
                matched.sort(key=lambda x: x.get("modifiedTime") or "", reverse=True)
            return HttpResponse(200, {}, body=json.dumps({"files": matched}).encode("utf-8"))

        # 6. Create folder
        if method == "POST" and url == f"{DRIVE_API_BASE}/files":
            meta = json_body or {}
            fid = self.add_folder((meta.get("parents") or ["root"])[0], str(meta["name"]))
            with self.lock:
                out = self._meta(self.items[fid])
            return HttpResponse(200, {}, body=json.dumps(out).encode("utf-8"))

        # 7. Download file media (supports HTTP Range -> 206 Partial Content!)
        if method == "GET" and url.startswith(f"{DRIVE_API_BASE}/files/") and (params or {}).get("alt") == "media":
            fid = url.rsplit("/", 1)[1]
            with self.lock:
                item = self.items.get(fid)
                if item is None or item["trashed"]:
                    return HttpResponse(404, {}, body=b"not found")
                raw = bytes(item["data"])
            rng = (headers or {}).get("Range")
            if rng and rng.startswith("bytes="):
                start = int(rng.split("=", 1)[1].split("-", 1)[0])
                part = raw[start:]
                return HttpResponse(206, {"content-range": f"bytes {start}-{len(raw) - 1}/{len(raw)}"}, body=part)
            return HttpResponse(200, {}, body=raw)

        # 8. PATCH metadata (rename / move / trash)
        if method == "PATCH" and url.startswith(f"{DRIVE_API_BASE}/files/"):
            fid = url.rsplit("/", 1)[1]
            meta = json_body or {}
            with self.lock:
                item = self.items.get(fid)
                if item is None:
                    return HttpResponse(404, {}, body=b"not found")
                if meta.get("trashed") is True:
                    item["trashed"] = True
                if "name" in meta:
                    item["name"] = str(meta["name"])
                add_p = (params or {}).get("addParents")
                rem_p = (params or {}).get("removeParents")
                if rem_p:
                    for rp in str(rem_p).split(","):
                        if rp in item["parents"]:
                            item["parents"].remove(rp)
                if add_p and add_p not in item["parents"]:
                    item["parents"].append(str(add_p))
                out = self._meta(item)
            return HttpResponse(200, {}, body=json.dumps(out).encode("utf-8"))

        if method == "DELETE":
            raise AssertionError("Permanent HTTP DELETE should NEVER be called; must use PATCH {'trashed': True}!")

        return HttpResponse(404, {}, body=b"unhandled fake endpoint")

    def _handle_resumable_put(self, sess_uri: str, headers: Mapping[str, str], data: bytes) -> HttpResponse:
        with self.lock:
            sess = self.sessions.get(sess_uri)
            if sess is None:
                return HttpResponse(404, {}, body=b"session expired")
            cr = headers.get("Content-Range", "")
            total = sess["total_size"]
            if cr.startswith("bytes */"):
                if len(sess["buf"]) >= total and total > 0:
                    fid = sess["file_id"]
                    return HttpResponse(200, {}, body=json.dumps(self._meta(self.items[fid])).encode("utf-8"))
                if len(sess["buf"]) == 0:
                    return HttpResponse(308, {}, body=b"")
                return HttpResponse(308, {"range": f"bytes=0-{len(sess['buf']) - 1}"}, body=b"")

            if total == 0:
                committed = self._commit_session(sess, b"")
                return HttpResponse(200, {}, body=json.dumps(committed).encode("utf-8"))

            m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", cr)
            assert m is not None, f"Unexpected Content-Range: {cr!r}"
            start, end, tot = int(m.group(1)), int(m.group(2)), int(m.group(3))
            assert tot == total
            assert start == len(sess["buf"]), f"Chunk offset mismatch: start={start} vs committed={len(sess['buf'])}"
            assert len(data) == (end - start + 1)
            sess["buf"].extend(data)
            if len(sess["buf"]) < total:
                return HttpResponse(308, {"range": f"bytes=0-{len(sess['buf']) - 1}"}, body=b"")
            committed = self._commit_session(sess, bytes(sess["buf"]))
            return HttpResponse(200, {}, body=json.dumps(committed).encode("utf-8"))

    def _commit_session(self, sess: dict[str, Any], payload: bytes) -> dict[str, Any]:
        if sess["mode"] == "PATCH" and sess["file_id"] in self.items:
            item = self.items[sess["file_id"]]
            item["data"] = payload
            item["name"] = sess["name"] or item["name"]
            item["modifiedTime"] = f"2026-12-12T00:01:{self.next_id:02d}Z"
            self.next_id += 1
            return self._meta(item)
        fid = self._new_id("file")
        self.items[fid] = {
            "id": fid,
            "name": sess["name"],
            "mimeType": "application/octet-stream",
            "parents": [sess["parent_id"]],
            "data": payload,
            "trashed": False,
            "modifiedTime": f"2026-12-12T00:01:{self.next_id:02d}Z",
        }
        sess["file_id"] = fid
        return self._meta(self.items[fid])


def _make_client(
    transport: FakeDriveTransport,
    *,
    max_retries: int = 3,
    clock_fn: Any = None,
    wall_clock_fn: Any = None,
    token_cache_path: Path | None = None,
) -> DriveV3Client:
    return DriveV3Client(
        {"client_id": "cid-1", "client_secret": "csec-1", "refresh_token": "rtok-1"},
        transport=transport,
        max_retries=max_retries,
        sleep_fn=lambda _: None,
        clock_fn=clock_fn or (lambda: 1000.0),
        wall_clock_fn=wall_clock_fn or (lambda: 1_700_000_000.0),
        token_cache_path=token_cache_path,
    )


# ---------------------------------------------------------------------------
# 1. Path normalization (Opus P0 #1 colon regression)
# ---------------------------------------------------------------------------


def test_normalize_drive_path_preserves_colons_inside_path() -> None:
    assert normalize_drive_path("gdrive:colab_hub/ckpt/run_1") == "colab_hub/ckpt/run_1"
    assert normalize_drive_path("/colab_hub/outputs/a") == "colab_hub/outputs/a"
    assert normalize_drive_path("colab_hub/outputs/a") == "colab_hub/outputs/a"
    # Opus P0 #1: ISO timestamps with colons inside path MUST NOT be truncated!
    assert (
        normalize_drive_path("colab_hub/ckpt/run_2026-12-12T21:30/last.pt")
        == "colab_hub/ckpt/run_2026-12-12T21:30/last.pt"
    )
    assert (
        normalize_drive_path("gdrive:colab_hub/ckpt/run_2026-12-12T21:30/last.pt")
        == "colab_hub/ckpt/run_2026-12-12T21:30/last.pt"
    )
    with pytest.raises(DriveApiError):
        normalize_drive_path("colab_hub/../etc/passwd")


# ---------------------------------------------------------------------------
# 2. OAuth refresh, 120s early refresh, concurrent 401 dedup, token cache, AUTH_EXPIRED
# ---------------------------------------------------------------------------


def test_oauth_token_cache_early_refresh_concurrent_401_and_invalid_grant(tmp_path: Path) -> None:
    tr = FakeDriveTransport()
    now_mono = [1000.0]
    now_wall = [1_700_000_000.0]
    cache_file = tmp_path / "drive_token.json"

    c1 = _make_client(tr, clock_fn=lambda: now_mono[0], wall_clock_fn=lambda: now_wall[0], token_cache_path=cache_file)
    c1.about()
    assert tr.token_calls == 1
    assert cache_file.is_file()

    # Cross-process cache reuse: a brand new client reads cached token -> 0 extra OAuth calls!
    c2 = _make_client(tr, clock_fn=lambda: now_mono[0], wall_clock_fn=lambda: now_wall[0], token_cache_path=cache_file)
    c2.about()
    assert tr.token_calls == 1

    # Early refresh 120s before expiry (expires_in=3600 -> at +3490s must refresh)
    now_mono[0] += 3490.0
    now_wall[0] += 3490.0
    c1.about()
    assert tr.token_calls == 2

    # Concurrent 401 storm across 4 threads -> deduplicated to 1 refresh!
    expired_tok = tr.current_token
    barrier = threading.Barrier(4)

    def _reject_old_token(method, url, headers, params, data, json_body):
        if url.endswith("/about") and headers.get("Authorization") == f"Bearer {expired_tok}":
            return HttpResponse(401, {}, body=b"token expired")
        return None

    tr.hooks.append(_reject_old_token)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        def _worker():
            barrier.wait(timeout=5.0)
            return c1.about()

        results = list(pool.map(lambda _: _worker(), range(4)))
    assert len(results) == 4
    assert tr.token_calls == 3  # only ONE refresh for all 4 concurrent 401s!

    # invalid_grant -> AUTH_EXPIRED (non-retryable)
    tr_bad = FakeDriveTransport()
    tr_bad.hooks.append(
        lambda m, u, h, p, d, jb: (
            HttpResponse(400, {}, body=json.dumps({"error": "invalid_grant"}).encode("utf-8"))
            if u.endswith("/token")
            else None
        )
    )
    c_bad = _make_client(tr_bad)
    with pytest.raises(DriveApiError) as exc_info:
        c_bad.about()
    assert exc_info.value.error_class == "AUTH_EXPIRED"
    assert exc_info.value.retryable is False
    # Structured error classification maps AUTH_EXPIRED -> AUTH (exit 3)
    err_json = json.dumps({"error_class": "AUTH_EXPIRED", "status": 400, "retryable": False})
    assert classify_error(err_json) == ("AUTH", ExitCode.AUTH, False)


# ---------------------------------------------------------------------------
# 3. Concurrent ensure_folder + idempotent POST + DUPLICATE_PARENT fail-fast
# ---------------------------------------------------------------------------


def test_ensure_folder_thread_safe_idempotent_and_duplicate_parent_failfast() -> None:
    tr = FakeDriveTransport()
    client = _make_client(tr)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        fids = list(pool.map(lambda _: client.ensure_folder("colab_hub/outputs/s4a/run1"), range(8)))
    assert len(set(fids)) == 1
    post_folder_calls = [c for c in tr.calls if c["method"] == "POST" and c["url"] == f"{DRIVE_API_BASE}/files"]
    assert len(post_folder_calls) == 4  # colab_hub, outputs, s4a, run1 created once each

    # Idempotent retry: POST succeeds server-side, then simulates network timeout -> re-check adopts ID without dup!
    tr2 = FakeDriveTransport()
    c2 = _make_client(tr2)
    injected = {"done": False}

    def _timeout_after_create(method, url, headers, params, data, json_body):
        if method == "POST" and url == f"{DRIVE_API_BASE}/files" and not injected["done"]:
            injected["done"] = True
            tr2.add_folder((json_body.get("parents") or ["root"])[0], json_body["name"])
            raise TimeoutError("simulated read timeout after server committed folder")
        return None

    tr2.hooks.append(_timeout_after_create)
    fid = c2.ensure_folder("solo_dir")
    assert fid
    folders = [it for it in tr2.items.values() if it["name"] == "solo_dir" and not it["trashed"]]
    assert len(folders) == 1

    # Duplicate folders on Drive -> DUPLICATE_PARENT fail-fast (Opus P0 #4c)
    tr3 = FakeDriveTransport()
    tr3.add_folder("root", "split_dir", fid="d1")
    tr3.add_folder("root", "split_dir", fid="d2")
    c3 = _make_client(tr3)
    with pytest.raises(DriveApiError) as exc_dup:
        c3.resolve_path("split_dir/file.pt")
    assert exc_dup.value.error_class == "DUPLICATE_PARENT"
    assert classify_error(str(exc_dup.value)) == ("GUARDRAIL", ExitCode.GUARDRAIL, False)


# ---------------------------------------------------------------------------
# 4. Upload: equal-size MD5 overwrite, multi-chunk resume, no infinite loop, 410 rebuild, quota fast-fail, integrity
# ---------------------------------------------------------------------------


def test_upload_equal_size_overwrite_patch_and_skip_identical(tmp_path: Path) -> None:
    tr = FakeDriveTransport()
    client = _make_client(tr)

    ckpt = tmp_path / "model_latest.pt"
    ckpt.write_bytes(b"EPOCH_01_WEIGHTS" * 100)  # 1600 bytes

    # put <file> <new_dir> (without --file-to-file) creates folder and puts inside! (#364/#365 contract)
    r1 = client.put(ckpt, "gdrive:colab_hub/ckpt/run1")
    assert r1 == {"uploaded": 1, "skipped": 0}
    info1 = client.stat("colab_hub/ckpt/run1/model_latest.pt")
    assert info1["exists"] is True and info1["size"] == 1600

    # Same content + same MD5 -> skipped!
    r2 = client.put(ckpt, "gdrive:colab_hub/ckpt/run1")
    assert r2 == {"uploaded": 0, "skipped": 1}

    # Critic P0 #1: Overwrite with DIFFERENT content of the EXACT SAME byte size (1600 B)!
    ckpt.write_bytes(b"EPOCH_20_WEIGHTS" * 100)
    assert ckpt.stat().st_size == 1600
    r3 = client.put(ckpt, "gdrive:colab_hub/ckpt/run1")
    assert r3 == {"uploaded": 1, "skipped": 0}
    info3 = client.stat("colab_hub/ckpt/run1/model_latest.pt")
    assert info3["id"] == info1["id"]  # PATCH in-place, ZERO duplicates!
    assert info3["md5"] == hashlib.md5(b"EPOCH_20_WEIGHTS" * 100).hexdigest()


def test_resumable_upload_multichunk_recovery_410_rebuild_stall_cap_and_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Shrink _CHUNK_UNIT to 1024 bytes so multi-chunk upload tests stay fast & tiny
    monkeypatch.setattr(vm_drive_api, "_CHUNK_UNIT", 1024)
    tr = FakeDriveTransport()
    client = _make_client(tr, max_retries=3)

    blob = os.urandom(3000)  # 3 chunks of 1024 + 1024 + 952 when chunk_mb -> 1024 B? Note: chunk_mb*1024*1024 >= _CHUNK_UNIT
    # Force chunk_size = 1024 by passing chunk_mb=0 -> raw_chunk = max(_CHUNK_UNIT, 0) = 1024!
    f = tmp_path / "weights.bin"
    f.write_bytes(blob)

    # Inject: chunk #2 returns 503 after server actually committed chunk #2 -> _query_resume_offset advances!
    injected_503 = {"done": False}

    def _drop_chunk2(method, url, headers, params, data, json_body):
        if (
            method == "PUT"
            and url.startswith("https://upload.fake/session/")
            and headers.get("Content-Range") == "bytes 1024-2047/3000"
            and not injected_503["done"]
        ):
            injected_503["done"] = True
            # Simulate server receiving bytes 1024-2047 but returning 503 before client got 308
            tr.sessions[url]["buf"].extend(data)
            return HttpResponse(503, {}, body=b"temporary backend error")
        return None

    tr.hooks.append(_drop_chunk2)
    assert client.upload_file(f, "colab_hub/weights.bin", chunk_mb=0) is True
    fid = client.stat("colab_hub/weights.bin")["id"]
    assert tr.items[fid]["data"] == blob

    # 410 Gone session expiry -> rebuilds session from offset 0 and succeeds!
    tr.hooks.clear()
    f2 = tmp_path / "weights2.bin"
    f2.write_bytes(blob)
    injected_410 = {"done": False}

    def _expire_session(method, url, headers, params, data, json_body):
        if (
            method == "PUT"
            and url.startswith("https://upload.fake/session/")
            and headers.get("Content-Range", "").startswith("bytes 1024-")
            and not injected_410["done"]
        ):
            injected_410["done"] = True
            return HttpResponse(410, {}, body=b"upload session expired")
        return None

    tr.hooks.append(_expire_session)
    assert client.upload_file(f2, "colab_hub/weights2.bin", chunk_mb=0) is True
    assert tr.items[client.stat("colab_hub/weights2.bin")["id"]]["data"] == blob

    # Critic P0 #2: Persistent 503 with offset stuck at 0 -> terminates cleanly (NO infinite loop!)
    tr.hooks.clear()
    f3 = tmp_path / "stall.bin"
    f3.write_bytes(blob)
    put_count = {"n": 0}

    def _always_503_chunk(method, url, headers, params, data, json_body):
        if method == "PUT" and url.startswith("https://upload.fake/session/") and not headers.get("Content-Range", "").startswith("bytes */"):
            put_count["n"] += 1
            return HttpResponse(503, {}, body=b"service unavailable")
        return None

    tr.hooks.append(_always_503_chunk)
    with pytest.raises(DriveApiError, match="stalled"):
        client.upload_file(f3, "colab_hub/stall.bin", chunk_mb=0)
    assert put_count["n"] == 4  # initial + max_retries(3)

    # Permanent 403 storageQuotaExceeded -> fast-fail (ZERO _query_resume_offset calls!)
    tr.hooks.clear()
    tr.hooks.append(
        lambda m, u, h, p, d, jb: (
            HttpResponse(403, {}, body=b"storageQuotaExceeded")
            if m == "PUT" and u.startswith("https://upload.fake/session/")
            else None
        )
    )
    before_calls = len(tr.calls)
    with pytest.raises(DriveApiError) as exc_q:
        client.upload_file(f3, "colab_hub/quota.bin", chunk_mb=0)
    assert exc_q.value.error_class == "QUOTA"
    query_calls = [
        c for c in tr.calls[before_calls:] if c["headers"].get("Content-Range", "").startswith("bytes */")
    ]
    assert query_calls == []


def test_upload_integrity_check_rejects_corrupted_server_md5(tmp_path: Path) -> None:
    tr = FakeDriveTransport()
    client = _make_client(tr)
    f = tmp_path / "good.bin"
    f.write_bytes(b"hello world")

    def _bad_md5_commit(method, url, headers, params, data, json_body):
        if method == "PUT" and url.startswith("https://upload.fake/session/"):
            return HttpResponse(
                200,
                {},
                body=json.dumps({"id": "f_bad", "name": "good.bin", "size": "11", "md5Checksum": "0" * 32}).encode("utf-8"),
            )
        return None

    tr.hooks.append(_bad_md5_commit)
    with pytest.raises(DriveApiError) as exc_int:
        client.upload_file(f, "colab_hub/good.bin")
    assert exc_int.value.error_class == "INTEGRITY"


# ---------------------------------------------------------------------------
# 5. Download: Range 206 resume on mid-stream drop, equal-size MD5 check, mirror guardrails, exit code 3
# ---------------------------------------------------------------------------


def test_download_range_resume_equal_size_md5_and_mirror_guardrails(tmp_path: Path) -> None:
    tr = FakeDriveTransport()
    folder_id = tr.add_folder("root", "snap")
    payload = b"ABCD1234" * 200  # 1600 bytes
    file_id = tr.add_file(folder_id, "archive.bin", payload)
    client = _make_client(tr)

    # Critic P1 #3: First stream drops mid-download after 600 bytes -> retries with Range: bytes=600- (206)!
    dropped = {"done": False}
    seen_ranges: list[str | None] = []

    def _drop_first_stream(method, url, headers, params, data, json_body):
        if method == "GET" and url == f"{DRIVE_API_BASE}/files/{file_id}" and params.get("alt") == "media":
            seen_ranges.append(headers.get("Range"))
            if not dropped["done"]:
                dropped["done"] = True

                def _broken_iter(_sz: int) -> Iterator[bytes]:
                    yield payload[:600]
                    raise ConnectionResetError("TCP reset mid-stream")

                return HttpResponse(200, {}, stream_iter=_broken_iter)
        return None

    tr.hooks.append(_drop_first_stream)
    out_file = tmp_path / "archive.bin"
    res = client.get("snap/archive.bin", out_file, file_to_file=True)
    assert res == {"downloaded": 1, "skipped": 0}
    assert out_file.read_bytes() == payload
    assert seen_ranges == [None, "bytes=600-"]

    # Re-download identical file -> skipped
    tr.hooks.clear()
    assert client.get("snap/archive.bin", out_file, file_to_file=True) == {"downloaded": 0, "skipped": 1}

    # Critic P0 #1: Corrupted local file with SAME byte length -> MUST NOT skip!
    out_file.write_bytes(b"ZZZZ9999" * 200)
    assert client.get("snap/archive.bin", out_file, file_to_file=True) == {"downloaded": 1, "skipped": 0}
    assert out_file.read_bytes() == payload

    # Opus P0 #3: get --mirror max-delete guardrail + empty-remote guardrail
    local_dir = tmp_path / "mirror_dir"
    local_dir.mkdir()
    for i in range(5):
        (local_dir / f"extra_{i}.txt").write_text("keep-me", encoding="utf-8")
    # max_delete=2 < 5 extras -> skips deletions!
    m_res = client.get("snap", local_dir, mirror=True, max_delete=2)
    assert m_res["deleted"] == 0
    assert (local_dir / "extra_0.txt").is_file()

    # max_delete=10 >= 5 extras -> deletes extras!
    m_res2 = client.get("snap", local_dir, mirror=True, max_delete=10)
    assert m_res2["deleted"] == 5
    assert not (local_dir / "extra_0.txt").exists()

    # Empty remote folder -> refuses to delete local files!
    tr.add_folder("root", "empty_remote")
    (local_dir / "precious.pt").write_text("keep", encoding="utf-8")
    m_empty = client.get("empty_remote", local_dir, mirror=True, max_delete=100)
    assert m_empty["deleted"] == 0
    assert (local_dir / "precious.pt").is_file()


def test_exit_code_3_reserved_only_for_missing_user_path() -> None:
    tr = FakeDriveTransport()
    client = _make_client(tr)

    # Genuine missing path -> exit code 3 (EXIT_NOT_FOUND)
    with pytest.raises(DriveApiError) as exc_missing:
        client.get("colab_hub/does_not_exist.pt", "/tmp/x")
    assert exc_missing.value.exit_code == EXIT_NOT_FOUND

    # Opus P0 #5: Arbitrary HTTP 404 from API endpoint -> exit code 1 (EXIT_ERROR), NOT 3!
    tr.hooks.append(
        lambda m, u, h, p, d, jb: HttpResponse(404, {}, body=b"parent id invalid") if u.endswith("/about") else None
    )
    with pytest.raises(DriveApiError) as exc_404:
        client.about()
    assert exc_404.value.exit_code == EXIT_ERROR


# ---------------------------------------------------------------------------
# 6. Atomic mv ordering (PATCH before trash) & Trash instead of permanent DELETE
# ---------------------------------------------------------------------------


def test_mv_patches_before_trashing_and_never_uses_permanent_delete() -> None:
    tr = FakeDriveTransport()
    dir_id = tr.add_folder("root", "snaps")
    old_id = tr.add_file(dir_id, "archive.tar.zst", b"old-archive")
    new_id = tr.add_file(dir_id, "archive.tar.zst.partial", b"new-archive")
    client = _make_client(tr)

    before = len(tr.calls)
    moved = client.mv("snaps/archive.tar.zst.partial", "snaps/archive.tar.zst")
    assert moved["id"] == new_id

    patch_calls = [c for c in tr.calls[before:] if c["method"] == "PATCH"]
    assert len(patch_calls) == 2
    # FIRST PATCH renames new_id -> archive.tar.zst; SECOND PATCH trashes old_id!
    assert patch_calls[0]["url"].endswith(f"/files/{new_id}")
    assert patch_calls[0]["json_body"] == {"name": "archive.tar.zst"}
    assert patch_calls[1]["url"].endswith(f"/files/{old_id}")
    assert patch_calls[1]["json_body"] == {"trashed": True}

    # rm also soft-trashes via PATCH, never DELETE
    assert client.rm("snaps/archive.tar.zst") is True
    assert tr.items[new_id]["trashed"] is True
    assert not any(c["method"] == "DELETE" for c in tr.calls)


# ---------------------------------------------------------------------------
# 7. ThreadPool failure aggregation & structured stderr JSON
# ---------------------------------------------------------------------------


def test_put_directory_aggregates_failures_and_cli_emits_structured_error_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tr = FakeDriveTransport()
    src_dir = tmp_path / "batch"
    src_dir.mkdir()
    (src_dir / "a.txt").write_text("ok", encoding="utf-8")
    (src_dir / "bad.txt").write_text("fail", encoding="utf-8")
    (src_dir / ".hidden.cdb.123.1.tmp").write_text("internal-tmp", encoding="utf-8")

    def _fail_bad(method, url, headers, params, data, json_body):
        if method == "POST" and url.startswith(f"{DRIVE_UPLOAD_BASE}/files") and (json_body or {}).get("name") == "bad.txt":
            return HttpResponse(403, {}, body=b"storageQuotaExceeded")
        return None

    tr.hooks.append(_fail_bad)
    client = _make_client(tr)
    with pytest.raises(DriveApiError) as exc_batch:
        client.put(src_dir, "colab_hub/batch", workers=2)
    assert exc_batch.value.data is not None
    assert exc_batch.value.data["uploaded"] == 1
    assert len(exc_batch.value.data["failed"]) == 1
    assert exc_batch.value.data["failed"][0]["path"] == "bad.txt"
    # Internal .cdb.*.tmp must have been auto-excluded
    assert client.stat("colab_hub/batch/.hidden.cdb.123.1.tmp")["exists"] is False

    # CLI main() emits structured JSON on last line of stderr
    oauth_path = tmp_path / "missing_oauth.json"
    rc = vm_drive_api.main(["--oauth", str(oauth_path), "about"])
    assert rc == EXIT_ERROR
    err_lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
    err_obj = json.loads(err_lines[-1])
    assert err_obj["error_class"] == "AUTH"
    assert err_obj["status"] == 401


# ---------------------------------------------------------------------------
# 8. All remote.py scripts under backend="drive-api": bash -n + ZERO rclone!
# ---------------------------------------------------------------------------


def test_remote_scripts_drive_api_pass_bash_n_and_contain_zero_rclone() -> None:
    boot = render_bootstrap_script(
        remote_name="gdrive",
        hub_dirs=["gdrive:colab_hub/snapshots", "gdrive:colab_hub/files", "gdrive:colab_hub/outputs"],
        backend="drive-api",
        expected_script_sha256="a" * 64,
    )
    _assert_bash_syntax_ok(boot)
    assert "rclone" not in boot.lower()
    assert "chmod 600 /tmp/cdb/drive_oauth.json" in boot
    assert "chmod 700 /tmp/cdb/drive_api.py" in boot
    assert "sha256sum" in boot
    assert "BOOTSTRAP_OK" in boot

    push_s = render_transfer_script(
        op="copy",
        src="/content/mlr/out/run 1",
        dest="gdrive:colab_hub/outputs/run 1",
        backend="drive-api",
        checksum=True,
        exclude=["*.tmp"],
    )
    _assert_bash_syntax_ok(push_s)
    assert "rclone" not in push_s.lower()
    assert "/tmp/cdb/drive_api.py" in push_s
    assert "put" in push_s and "--chunk-mb=32" in push_s

    pull_s = render_transfer_script(
        op="copy",
        src="gdrive:colab_hub/inputs/ds",
        dest="/content/mlr/inputs/ds",
        mkdir_dest=True,
        backend="drive-api",
    )
    _assert_bash_syntax_ok(pull_s)
    assert "rclone" not in pull_s.lower()
    assert "get" in pull_s and "mkdir -p" in pull_s

    pack_s = render_pack_script(
        src="/content/.venv",
        name="env-py312",
        snap_dir="gdrive:colab_hub/snapshots/env-py312",
        created_at="2026-12-12T00:00:00Z",
        backend="drive-api",
    )
    _assert_bash_syntax_ok(pack_s)
    assert "rclone" not in pack_s.lower()
    assert "/tmp/cdb/drive_api.py" in pack_s
    assert "--file-to-file" in pack_s

    unpack_s = render_unpack_script(
        snap_dir="gdrive:colab_hub/snapshots/env-py312",
        dest="/content",
        verify=True,
        backend="drive-api",
    )
    _assert_bash_syntax_ok(unpack_s)
    assert "rclone" not in unpack_s.lower()
    assert "/tmp/cdb/drive_api.py" in unpack_s

    watch_s = render_watch_start_script(
        tag="ckpt-sync",
        src="/content/mlr/ckpt",
        target="gdrive:colab_hub/ckpt/run1",
        interval=180,
        mode="mirror",
        max_delete=15,
        bwlimit="25M",
        backend="drive-api",
    )
    _assert_bash_syntax_ok(watch_s)
    assert "rclone" not in watch_s.lower()
    m = re.search(r"printf '%s' ([A-Za-z0-9+/=']+) \| base64 -d > \"\$JOB_DIR/run\.sh\"", watch_s)
    assert m is not None
    inner = base64.b64decode(m.group(1).strip("'")).decode("utf-8")
    _assert_bash_syntax_ok(inner)
    assert "rclone" not in inner.lower()
    assert "sync-copy" in inner
    assert "--mode=mirror" in inner
    assert "--max-delete=15" in inner
    assert "--bwlimit=25M" in inner
    assert "last_ok" in inner
    assert "consecutive_failures" in inner

    cleanup_s = render_cleanup_oauth_script()
    _assert_bash_syntax_ok(cleanup_s)
    assert "/tmp/cdb/drive_oauth.json" in cleanup_s
    assert "/tmp/cdb/drive_token.json" in cleanup_s

    inspect_py = render_job_inspect_python(tag="ckpt-sync", only_kind="watch")
    compile(inspect_py, "<inspect_py>", "exec")
    assert "last_ok_age_s" in inspect_py
    assert "consecutive_failures" in inspect_py


# ---------------------------------------------------------------------------
# 9. Config extraction & CLI bootstrap/finish --backend drive-api (Windows lock hygiene!)
# ---------------------------------------------------------------------------


def test_cli_bootstrap_and_finish_drive_api_windows_lock_and_secret_hygiene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_conf = tmp_path / "rclone.conf"
    fake_conf.write_text(
        "[gdrive]\n"
        "type = drive\n"
        "client_id = my-client-id.apps.googleusercontent.com\n"
        "client_secret = SUPER_SECRET_VALUE\n"
        "root_folder_id = root123\n"
        'token = {"access_token":"at","refresh_token":"REFRESH_SECRET_XYZ","expiry":"2026-12-12T00:00:00Z"}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("COLAB_BRIDGE_RCLONE_CONF", str(fake_conf))
    monkeypatch.delenv("COLAB_BRIDGE_BACKEND", raising=False)

    uploaded: list[tuple[str, str, str]] = []
    temp_paths_seen: list[Path] = []
    exec_scripts: list[str] = []

    def fake_upload(session: str, local_path: Path | str, remote_path: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        p = Path(local_path)
        uploaded.append((session, p.name, remote_path))
        if remote_path == STAGED_DRIVE_OAUTH_JSON:
            temp_paths_seen.append(p)
            # Windows WinError 32 check: handle MUST already be closed before colab_upload!
            probe = p.with_name(p.name + ".lockprobe")
            os.replace(p, probe)
            os.replace(probe, p)
            payload = json.loads(p.read_text(encoding="utf-8"))
            assert payload["client_id"] == "my-client-id.apps.googleusercontent.com"
            assert payload["client_secret"] == "SUPER_SECRET_VALUE"
            assert payload["refresh_token"] == "REFRESH_SECRET_XYZ"
            assert payload["root_folder_id"] == "root123"
        return subprocess.CompletedProcess(["colab", "upload"], 0, stdout="ok", stderr="")

    def fake_exec_bash(session: str, script: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        exec_scripts.append(script)
        return subprocess.CompletedProcess(["colab", "exec"], 0, stdout="BOOTSTRAP_OK\n", stderr="")

    def fake_stop(session: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["colab", "stop"], 0, stdout="stopped", stderr="")

    monkeypatch.setattr(cli, "colab_upload", fake_upload)
    monkeypatch.setattr(cli, "colab_exec_bash", fake_exec_bash)
    monkeypatch.setattr(cli, "colab_stop", fake_stop)

    res = cli_runner.invoke(app, ["bootstrap", "-s", "work", "--backend", "drive-api", "--json"])
    assert res.exit_code == 0, res.stdout
    out = json.loads(res.stdout)
    assert out["ok"] is True
    assert out["data"]["backend"] == "drive-api"

    # Both oauth JSON and vm_drive_api.py uploaded; local temp oauth deleted in finally!
    assert [u[2] for u in uploaded] == [STAGED_DRIVE_OAUTH_JSON, STAGED_DRIVE_API_SCRIPT]
    assert len(temp_paths_seen) == 1 and not temp_paths_seen[0].exists()

    # Zero secrets or rclone in exec script or stdout!
    assert "SUPER_SECRET_VALUE" not in exec_scripts[0]
    assert "REFRESH_SECRET_XYZ" not in exec_scripts[0]
    assert "SUPER_SECRET_VALUE" not in res.stdout
    assert "REFRESH_SECRET_XYZ" not in res.stdout
    assert "rclone" not in exec_scripts[0].lower()

    # finish --backend drive-api scrubs /tmp/cdb/drive_oauth.json before stopping!
    exec_scripts.clear()
    res_fin = cli_runner.invoke(app, ["--backend", "drive-api", "finish", "-s", "work", "--json"])
    assert res_fin.exit_code == 0, res_fin.stdout
    assert any("/tmp/cdb/drive_oauth.json" in s and "/tmp/cdb/drive_token.json" in s for s in exec_scripts)

    # Invalid backend -> USAGE (exit 2)
    res_bad = cli_runner.invoke(app, ["--backend", "bogus", "bootstrap", "-s", "work", "--json"])
    assert res_bad.exit_code == int(ExitCode.USAGE)

    # Missing client_secret -> AUTH (exit 3)
    bad_conf = tmp_path / "no_secret.conf"
    bad_conf.write_text('[gdrive]\ntype = drive\ntoken = {"refresh_token":"rt"}\n', encoding="utf-8")
    with pytest.raises(BridgeError) as exc_auth:
        extract_drive_oauth_from_rclone_conf(bad_conf, "gdrive")
    assert exc_auth.value.exit_code == ExitCode.AUTH
    assert BridgeConfig.from_env(backend="drive-api").backend == "drive-api"


def test_drive_api_pull_workers_default_and_caps() -> None:
    """Pull defaults to --workers=8 (capped at 16); uploads stay capped at 4."""
    pull_default = render_transfer_script(
        op="copy",
        src="gdrive:colab_hub/inputs/ds",
        dest="/content/mlr/inputs/ds",
        backend="drive-api",
    )
    assert "--workers=8" in pull_default

    pull_12 = render_transfer_script(
        op="copy",
        src="gdrive:colab_hub/inputs/ds",
        dest="/content/mlr/inputs/ds",
        transfers=12,
        backend="drive-api",
    )
    assert "--workers=12" in pull_12

    pull_clamped = render_transfer_script(
        op="copy",
        src="gdrive:colab_hub/inputs/ds",
        dest="/content/mlr/inputs/ds",
        transfers=32,
        backend="drive-api",
    )
    assert "--workers=16" in pull_clamped

    push_clamped = render_transfer_script(
        op="copy",
        src="/content/mlr/out/run1",
        dest="gdrive:colab_hub/outputs/run1",
        transfers=12,
        backend="drive-api",
    )
    assert "--workers=4" in push_clamped

    parser = vm_drive_api._build_parser()
    assert parser.parse_args(["get", "colab_hub/a", "/tmp/a"]).workers == 8
    assert parser.parse_args(["pull", "colab_hub/a", "/tmp/a"]).workers == 8
    assert parser.parse_args(["put", "/tmp/a", "colab_hub/a"]).workers == 4
    assert parser.parse_args(["sync-copy", "/tmp/a", "colab_hub/a"]).workers == 4

