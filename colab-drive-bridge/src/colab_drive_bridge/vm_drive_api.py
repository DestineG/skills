#!/usr/bin/env python3
"""Standalone VM-side Google Drive v3 REST API client uploaded to `/tmp/cdb/drive_api.py`.

Zero `rclone` dependency! Uses Colab's preinstalled `requests` (with pure-stdlib `urllib.request`
fallback) and official Google OAuth2 + Drive v3 REST endpoints:
  - https://oauth2.googleapis.com/token
  - https://www.googleapis.com/drive/v3/...
  - https://www.googleapis.com/upload/drive/v3/files

Credentials are read strictly from `/tmp/cdb/drive_oauth.json` (chmod 600, outside `/content/`,
or overridden via `COLAB_DRIVE_OAUTH_JSON`). Secrets/tokens are never printed to stdout or stderr.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import hashlib
import json
import os
import posixpath
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

try:
    import requests as _requests
except ImportError:  # pragma: no cover - local dev venv fallback
    _requests = None

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows fallback
    _fcntl = None

DEFAULT_OAUTH_PATH = "/tmp/cdb/drive_oauth.json"
DEFAULT_TOKEN_CACHE_PATH = "/tmp/cdb/drive_token.json"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
_CHUNK_UNIT = 256 * 1024  # Drive resumable chunks must be multiples of 256 KiB
_DEFAULT_CHUNK_MB = 32
_DOWNLOAD_BUF_BYTES = 1024 * 1024
_FILE_FIELDS = "id,name,mimeType,size,md5Checksum,modifiedTime,parents"
_INTERNAL_TMP_EXCLUDES = (".*.cdb.*.tmp", "*.cdb.*.tmp")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NOT_FOUND = 3


class DriveApiError(RuntimeError):
    """Structured Drive API error with error_class, HTTP status, retryability, and exit code."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        exit_code: int = EXIT_ERROR,
        error_class: str = "UNKNOWN",
        retryable: bool = False,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.exit_code = exit_code
        self.error_class = error_class
        self.retryable = retryable
        self.data = data


@dataclass
class HttpResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes = b""
    stream_iter: Callable[[int], Iterator[bytes]] | None = None
    _closer: Callable[[], None] | None = None

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8")) if self.body else {}

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def iter_content(self, chunk_size: int = _DOWNLOAD_BUF_BYTES) -> Iterator[bytes]:
        if self.stream_iter is not None:
            yield from self.stream_iter(chunk_size)
        elif self.body:
            yield self.body

    def close(self) -> None:
        if self._closer is not None:
            try:
                self._closer()
            except Exception:
                pass


class HttpTransport:
    """Thin HTTP transport using `requests.Session` (when available) or stdlib `urllib.request`."""

    def __init__(self) -> None:
        self._local = threading.local()

    def _session(self) -> Any:
        if _requests is None:
            return None
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = _requests.Session()
            self._local.session = sess
        return sess

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        data: bytes | Mapping[str, Any] | None = None,
        json_body: Any = None,
        stream: bool = False,
        timeout: float = 120.0,
    ) -> HttpResponse:
        req_headers = dict(headers or {})
        sess = self._session()
        if sess is not None:
            resp = sess.request(
                method=method,
                url=url,
                headers=req_headers,
                params=params,
                data=data,
                json=json_body,
                stream=stream,
                timeout=timeout,
            )
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            if stream:
                return HttpResponse(
                    status_code=resp.status_code,
                    headers=hdrs,
                    stream_iter=lambda sz: resp.iter_content(chunk_size=sz),
                    _closer=resp.close,
                )
            body = resp.content
            resp.close()
            return HttpResponse(status_code=resp.status_code, headers=hdrs, body=body)

        # Stdlib urllib fallback
        full_url = url
        if params:
            qs = urllib.parse.urlencode([(k, str(v)) for k, v in params.items() if v is not None])
            sep = "&" if "?" in full_url else "?"
            full_url = f"{full_url}{sep}{qs}"

        payload: bytes | None = None
        if json_body is not None:
            payload = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json; charset=UTF-8")
        elif isinstance(data, Mapping):
            payload = urllib.parse.urlencode(data).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif isinstance(data, (bytes, bytearray)):
            payload = bytes(data)

        req = urllib.request.Request(full_url, data=payload, headers=req_headers, method=method.upper())
        try:
            resp_obj = urllib.request.urlopen(req, timeout=timeout)
            hdrs = {k.lower(): v for k, v in resp_obj.headers.items()}
            if stream:
                def _iter(sz: int) -> Iterator[bytes]:
                    while True:
                        chunk = resp_obj.read(sz)
                        if not chunk:
                            break
                        yield chunk

                return HttpResponse(
                    status_code=resp_obj.status,
                    headers=hdrs,
                    stream_iter=_iter,
                    _closer=resp_obj.close,
                )
            body = resp_obj.read()
            resp_obj.close()
            return HttpResponse(status_code=resp_obj.status, headers=hdrs, body=body)
        except urllib.error.HTTPError as exc:
            err_body = b""
            try:
                err_body = exc.read()
            except Exception:
                pass
            hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else ())}
            try:
                exc.close()
            except Exception:
                pass
            return HttpResponse(status_code=int(exc.code), headers=hdrs, body=err_body)


_REMOTE_PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]+:")


def normalize_drive_path(raw: str) -> str:
    """Normalize `gdrive:colab_hub/x`, `/colab_hub/x`, or `colab_hub/x` to `colab_hub/x`.

    Only strips a leading `<remote>:` prefix when the colon precedes any `/` and matches
    `^[A-Za-z0-9_-]+:`, preserving colons inside directory/file names (e.g. ISO timestamps
    such as `colab_hub/ckpt/run_2026-12-12T21:30/last.pt`).
    """
    cleaned = (raw or "").strip()
    m = _REMOTE_PREFIX_RE.match(cleaned)
    if m:
        cleaned = cleaned[m.end() :]
    cleaned = cleaned.replace("\\", "/").strip("/")
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if ".." in parts:
        raise DriveApiError(f"Drive path contains forbidden traversal '..': {raw!r}", error_class="GUARDRAIL")
    return "/".join(parts)


def parse_duration_s(raw: str | None) -> float:
    if not raw:
        return 0.0
    s = raw.strip().lower()
    if not s:
        return 0.0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", s)
    if not m:
        raise DriveApiError(f"Invalid duration: {raw!r}")
    val = float(m.group(1))
    unit = m.group(2)
    mult = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]
    return val * mult


def parse_bwlimit_bps(raw: str | None) -> float:
    """Parse rclone-style rate limit like `25M`, `500K`, `1000000` into bytes/sec (0 = unlimited)."""
    if not raw:
        return 0.0
    s = raw.strip()
    if not s or s.lower() in ("0", "off"):
        return 0.0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmg]?i?b?)?", s, re.IGNORECASE)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = (m.group(2) or "").lower().rstrip("bi")
    mult = {"": 1.0, "k": 1024.0, "m": 1024.0**2, "g": 1024.0**3}.get(unit, 1.0)
    return max(0.0, val * mult)


def _escape_drive_q(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _md5_file(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _matches_exclude(rel_posix: str, name: str, patterns: Iterable[str]) -> bool:
    for pat in patterns:
        if not pat:
            continue
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel_posix, pat):
            return True
    return False


def _classify_http_error(status: int, body_text: str) -> tuple[str, bool]:
    """Return `(error_class, retryable)` for an HTTP Drive API failure."""
    low = body_text.lower()
    if status == 401:
        return "AUTH", False
    if status == 429:
        return "RATE", True
    if status in (500, 502, 503, 504):
        return "NETWORK", True
    if status == 403:
        if any(
            k in low
            for k in (
                "ratelimitexceeded",
                "userratelimitexceeded",
                "rate limit exceeded",
                "backenderror",
                "sharingratelimitexceeded",
            )
        ):
            return "RATE", True
        if "storagequotaexceeded" in low or "quota" in low:
            return "QUOTA", False
        return "AUTH", False
    if status == 404:
        return "NOT_FOUND", False
    return "UNKNOWN", False


def _is_retryable_http(status: int, body_text: str) -> bool:
    return _classify_http_error(status, body_text)[1]


class _RateLimiter:
    def __init__(self, bytes_per_sec: float = 0.0) -> None:
        self.bps = max(0.0, float(bytes_per_sec))
        self._lock = threading.Lock()
        self._next_ok = 0.0

    def consume(self, n_bytes: int) -> None:
        if self.bps <= 0 or n_bytes <= 0:
            return
        delay = float(n_bytes) / self.bps
        with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next_ok - now)
            self._next_ok = max(now, self._next_ok) + delay
        if wait > 0:
            time.sleep(wait)


class DriveV3Client:
    """Thread-safe Google Drive v3 client with token auto-refresh, folder lock, and resumable upload."""

    def __init__(
        self,
        oauth_cfg: Mapping[str, Any],
        *,
        transport: HttpTransport | None = None,
        max_retries: int = 6,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        wall_clock_fn: Callable[[], float] = time.time,
        bwlimit_bps: float = 0.0,
        token_cache_path: str | Path | None = None,
    ) -> None:
        self.client_id = str(oauth_cfg.get("client_id") or "").strip()
        self.client_secret = str(oauth_cfg.get("client_secret") or "").strip()
        self.refresh_token = str(oauth_cfg.get("refresh_token") or "").strip()
        self.token_uri = str(oauth_cfg.get("token_uri") or DEFAULT_TOKEN_URI).strip()
        self.root_folder_id = str(oauth_cfg.get("root_folder_id") or "root").strip() or "root"
        if not self.refresh_token:
            raise DriveApiError(
                "OAuth config missing refresh_token (HTTP 401 Unauthorized).",
                status_code=401,
                error_class="AUTH",
            )
        self._transport = transport or HttpTransport()
        self._max_retries = max(0, int(max_retries))
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._wall_clock = wall_clock_fn
        self._limiter = _RateLimiter(bwlimit_bps)
        self._token_cache_path = Path(token_cache_path) if token_cache_path else None
        self._cache_fingerprint = hashlib.sha256(
            f"{self.client_id}:{self.refresh_token}".encode("utf-8")
        ).hexdigest()[:16]

        self._token_lock = threading.Lock()
        self._access_token: str = ""
        self._token_expires_at: float = 0.0

        self._folder_lock = threading.Lock()
        self._folder_cache: dict[str, str] = {"": self.root_folder_id}

        self._file_locks_guard = threading.Lock()
        self._file_locks: dict[tuple[str, str], threading.Lock] = {}

    def _file_lock(self, parent_id: str, filename: str) -> threading.Lock:
        key = (parent_id, filename)
        with self._file_locks_guard:
            lk = self._file_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._file_locks[key] = lk
            return lk

    @classmethod
    def from_oauth_file(
        cls,
        path: str | Path | None = None,
        *,
        transport: HttpTransport | None = None,
        bwlimit_bps: float = 0.0,
        token_cache_path: str | Path | None = None,
    ) -> "DriveV3Client":
        p = Path(path or os.environ.get("COLAB_DRIVE_OAUTH_JSON") or DEFAULT_OAUTH_PATH)
        if not p.is_file():
            raise DriveApiError(
                f"Drive OAuth credentials file not found at '{p}' (run bootstrap --backend drive-api first).",
                status_code=401,
                error_class="AUTH",
            )
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise DriveApiError(
                f"Failed to parse Drive OAuth config '{p}': {exc}",
                status_code=401,
                error_class="AUTH",
            ) from exc
        cache_p = (
            Path(token_cache_path)
            if token_cache_path
            else (
                Path(os.environ["COLAB_DRIVE_TOKEN_CACHE"])
                if os.environ.get("COLAB_DRIVE_TOKEN_CACHE")
                else p.with_name("drive_token.json")
            )
        )
        return cls(data, transport=transport, bwlimit_bps=bwlimit_bps, token_cache_path=cache_p)

    def _read_token_cache_unlocked(self) -> tuple[str, float] | None:
        if self._token_cache_path is None or not self._token_cache_path.is_file():
            return None
        try:
            cached = json.loads(self._token_cache_path.read_text(encoding="utf-8"))
            if not isinstance(cached, dict):
                return None
            if cached.get("fingerprint") != self._cache_fingerprint:
                return None
            tok = str(cached.get("access_token") or "").strip()
            exp_wall = float(cached.get("expires_at_wall") or 0.0)
            remaining = exp_wall - self._wall_clock()
            if tok and remaining > 120.0:
                return tok, self._clock() + remaining
        except Exception:
            return None
        return None

    def _write_token_cache_unlocked(self, token: str, expires_in_s: float) -> None:
        if self._token_cache_path is None:
            return
        try:
            self._token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "fingerprint": self._cache_fingerprint,
                "access_token": token,
                "expires_at_wall": self._wall_clock() + expires_in_s,
            }
            tmp_p = self._token_cache_path.with_name(
                f".{self._token_cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            with tmp_p.open("w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            try:
                os.chmod(tmp_p, 0o600)
            except OSError:
                pass
            os.replace(tmp_p, self._token_cache_path)
            try:
                os.chmod(self._token_cache_path, 0o600)
            except OSError:
                pass
        except Exception:
            pass

    def _get_access_token(self, *, force_refresh: bool = False, failed_token: str | None = None) -> str:
        with self._token_lock:
            now = self._clock()
            if (
                failed_token is not None
                and self._access_token
                and self._access_token != failed_token
                and now < (self._token_expires_at - 120.0)
            ):
                return self._access_token
            if not force_refresh and self._access_token and now < (self._token_expires_at - 120.0):
                return self._access_token

            # Cross-process token cache + flock (prevents OAuth refresh storms across CLI invocations)
            lock_fh = None
            try:
                if self._token_cache_path is not None:
                    self._token_cache_path.parent.mkdir(parents=True, exist_ok=True)
                    lock_path = self._token_cache_path.with_suffix(".lock")
                    if _fcntl is not None:
                        lock_fh = lock_path.open("a+", encoding="utf-8")
                        _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_EX)

                cached = self._read_token_cache_unlocked()
                if cached is not None:
                    c_tok, c_exp = cached
                    if (not force_refresh) or (failed_token is not None and c_tok != failed_token):
                        self._access_token = c_tok
                        self._token_expires_at = c_exp
                        return self._access_token

                form: dict[str, str] = {
                    "grant_type": "refresh_token",
                    "refresh_token": self.refresh_token,
                }
                if self.client_id:
                    form["client_id"] = self.client_id
                if self.client_secret:
                    form["client_secret"] = self.client_secret

                last_err = ""
                for attempt in range(self._max_retries + 1):
                    try:
                        resp = self._transport.request("POST", self.token_uri, data=form, timeout=30.0)
                    except Exception as exc:
                        last_err = str(exc)
                        if attempt < self._max_retries:
                            self._sleep(min(30.0, 1.5 * (2**attempt)))
                            continue
                        raise DriveApiError(
                            f"OAuth token refresh network error: {last_err}",
                            error_class="NETWORK",
                            retryable=True,
                        ) from exc

                    if resp.status_code == 200:
                        payload = resp.json()
                        tok = str(payload.get("access_token") or "").strip()
                        if not tok:
                            raise DriveApiError(
                                "OAuth token endpoint returned empty access_token.",
                                status_code=401,
                                error_class="AUTH",
                            )
                        expires_in = max(180.0, float(payload.get("expires_in") or 3600.0))
                        self._access_token = tok
                        self._token_expires_at = self._clock() + expires_in
                        self._write_token_cache_unlocked(tok, expires_in)
                        return self._access_token

                    body_txt = resp.text()
                    if resp.status_code in (400, 401, 403):
                        err_code = ""
                        try:
                            err_code = str(resp.json().get("error") or "")
                        except Exception:
                            pass
                        if err_code == "invalid_grant" or "invalid_grant" in body_txt.lower():
                            raise DriveApiError(
                                "HTTP 400 OAuth refresh failed (invalid_grant: token expired or revoked; "
                                "re-authenticate with `rclone config reconnect` and ensure your GCP OAuth app "
                                "publishing status is 'In production' to avoid 7-day Testing token expiry).",
                                status_code=resp.status_code,
                                error_class="AUTH_EXPIRED",
                                retryable=False,
                            )
                        raise DriveApiError(
                            f"HTTP {resp.status_code} OAuth refresh failed ({err_code or 'unauthorized'}).",
                            status_code=resp.status_code,
                            error_class="AUTH",
                            retryable=False,
                        )
                    err_cls, retryable = _classify_http_error(resp.status_code, body_txt)
                    if retryable and attempt < self._max_retries:
                        self._sleep(min(30.0, 1.5 * (2**attempt)))
                        continue
                    raise DriveApiError(
                        f"HTTP {resp.status_code} OAuth token refresh failed.",
                        status_code=resp.status_code,
                        error_class=err_cls,
                        retryable=retryable,
                    )
                raise DriveApiError(
                    f"OAuth token refresh exhausted retries: {last_err}",
                    error_class="NETWORK",
                    retryable=True,
                )
            finally:
                if lock_fh is not None:
                    try:
                        if _fcntl is not None:
                            _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_UN)
                    except OSError:
                        pass
                    try:
                        lock_fh.close()
                    except OSError:
                        pass

    def _api_request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        data: bytes | None = None,
        json_body: Any = None,
        stream: bool = False,
        timeout: float = 120.0,
        ok_statuses: tuple[int, ...] = (200, 201, 204),
        max_retries: int | None = None,
    ) -> HttpResponse:
        eff_max_retries = self._max_retries if max_retries is None else max(0, int(max_retries))
        refreshed_after_401 = False
        attempt = 0
        while True:
            token = self._get_access_token(force_refresh=False)
            req_headers = dict(headers or {})
            req_headers["Authorization"] = f"Bearer {token}"
            try:
                resp = self._transport.request(
                    method,
                    url,
                    headers=req_headers,
                    params=params,
                    data=data,
                    json_body=json_body,
                    stream=stream,
                    timeout=timeout,
                )
            except Exception as exc:
                if attempt < eff_max_retries:
                    self._sleep(min(60.0, 1.5 * (2**attempt)) + random.uniform(0.0, 0.5))
                    attempt += 1
                    continue
                raise DriveApiError(
                    f"Network error during Drive API {method}: {exc}",
                    error_class="NETWORK",
                    retryable=True,
                ) from exc

            if resp.status_code in ok_statuses:
                return resp

            # Read error body safely (close stream if stream=True)
            err_txt = ""
            if stream:
                try:
                    chunks: list[bytes] = []
                    for c in resp.iter_content(8192):
                        chunks.append(c)
                        if sum(len(x) for x in chunks) >= 4096:
                            break
                    err_txt = b"".join(chunks).decode("utf-8", errors="replace")
                except Exception:
                    err_txt = ""
                finally:
                    resp.close()
            else:
                err_txt = resp.text()

            if resp.status_code == 401 and not refreshed_after_401:
                refreshed_after_401 = True
                self._get_access_token(force_refresh=True, failed_token=token)
                continue

            err_cls, is_retryable = _classify_http_error(resp.status_code, err_txt)
            if is_retryable and attempt < eff_max_retries:
                ra = resp.headers.get("retry-after")
                delay = min(60.0, 1.5 * (2**attempt)) + random.uniform(0.0, 0.5)
                if ra:
                    try:
                        delay = min(60.0, max(1.0, float(ra)))
                    except ValueError:
                        pass
                self._sleep(delay)
                attempt += 1
                continue

            snippet = err_txt.strip().replace("\n", " ")[:300]
            # Exit code 3 is reserved strictly for missing user-requested paths in resolve_path,
            # NEVER for arbitrary HTTP 404s (expired upload session, invalid parent ID, etc.).
            raise DriveApiError(
                f"HTTP {resp.status_code} Drive API {method} failed: {snippet}",
                status_code=resp.status_code,
                exit_code=EXIT_ERROR,
                error_class=err_cls,
                retryable=is_retryable,
            )

    # --- Metadata & folder helpers ---

    def about(self) -> dict[str, Any]:
        resp = self._api_request(
            "GET",
            f"{DRIVE_API_BASE}/about",
            params={"fields": "storageQuota,user(emailAddress)"},
            timeout=30.0,
        )
        return resp.json()

    def _find_child(self, parent_id: str, name: str, *, folders_only: bool = False) -> dict[str, Any] | None:
        q = f"'{_escape_drive_q(parent_id)}' in parents and name = '{_escape_drive_q(name)}' and trashed = false"
        if folders_only:
            q += f" and mimeType = '{FOLDER_MIME}'"
        resp = self._api_request(
            "GET",
            f"{DRIVE_API_BASE}/files",
            params={
                "q": q,
                "fields": f"files({_FILE_FIELDS})",
                "pageSize": 10,
                "orderBy": "modifiedTime desc",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
            timeout=60.0,
        )
        files = resp.json().get("files") or []
        if len(files) > 1:
            if folders_only or any(f.get("mimeType") == FOLDER_MIME for f in files):
                ids = [str(f.get("id") or "") for f in files]
                raise DriveApiError(
                    f"DUPLICATE_PARENT: found {len(files)} duplicate Drive folders named '{name}' "
                    f"under parent '{parent_id}' (ids={ids}); run `colab-drive-bridge drive dedupe` to merge them.",
                    error_class="DUPLICATE_PARENT",
                    retryable=False,
                )
            sys.stderr.write(
                f"[drive-api] WARNING: found {len(files)} duplicate Drive files named '{name}' "
                f"in parent '{parent_id}'; using newest ({files[0].get('id')})\n"
            )
        return files[0] if files else None

    def resolve_path(self, drive_path: str) -> dict[str, Any] | None:
        norm = normalize_drive_path(drive_path)
        if not norm:
            return {"id": self.root_folder_id, "name": "", "mimeType": FOLDER_MIME}
        parts = norm.split("/")
        parent_id = self.root_folder_id
        cur_rel = ""
        meta: dict[str, Any] | None = None
        for idx, seg in enumerate(parts):
            cur_rel = f"{cur_rel}/{seg}" if cur_rel else seg
            is_last = idx == len(parts) - 1
            if not is_last:
                with self._folder_lock:
                    cached = self._folder_cache.get(cur_rel)
                if cached:
                    parent_id = cached
                    continue
            found = self._find_child(parent_id, seg, folders_only=not is_last)
            if found is None:
                return None
            meta = found
            if found.get("mimeType") == FOLDER_MIME:
                with self._folder_lock:
                    self._folder_cache[cur_rel] = str(found["id"])
                parent_id = str(found["id"])
            elif not is_last:
                return None
        return meta

    def ensure_folder(self, drive_dir: str) -> str:
        norm = normalize_drive_path(drive_dir)
        if not norm:
            return self.root_folder_id
        with self._folder_lock:
            cached = self._folder_cache.get(norm)
            if cached:
                return cached
            parts = norm.split("/")
            parent_id = self.root_folder_id
            cur_rel = ""
            for seg in parts:
                cur_rel = f"{cur_rel}/{seg}" if cur_rel else seg
                hit = self._folder_cache.get(cur_rel)
                if hit:
                    parent_id = hit
                    continue
                existing = self._find_child(parent_id, seg, folders_only=True)
                if existing is not None:
                    fid = str(existing["id"])
                else:
                    fid = ""
                    for mk_attempt in range(max(1, min(self._max_retries, 3) + 1)):
                        try:
                            # Use max_retries=0 on folder POST so a timed-out request that succeeded server-side
                            # never blindly retries into a duplicate folder; re-check _find_child before retrying!
                            resp = self._api_request(
                                "POST",
                                f"{DRIVE_API_BASE}/files",
                                params={"fields": "id,name,mimeType", "supportsAllDrives": "true"},
                                json_body={"name": seg, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                                timeout=60.0,
                                max_retries=0,
                            )
                            fid = str(resp.json()["id"])
                            break
                        except DriveApiError as exc:
                            recheck = self._find_child(parent_id, seg, folders_only=True)
                            if recheck is not None:
                                fid = str(recheck["id"])
                                break
                            if not exc.retryable or mk_attempt >= min(self._max_retries, 3):
                                raise
                            self._sleep(min(15.0, 1.5 * (2**mk_attempt)))
                self._folder_cache[cur_rel] = fid
                parent_id = fid
            return parent_id

    def list_children(self, folder_id: str) -> list[dict[str, Any]]:
        q = f"'{_escape_drive_q(folder_id)}' in parents and trashed = false"
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {
                "q": q,
                "fields": f"nextPageToken,files({_FILE_FIELDS})",
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            resp = self._api_request("GET", f"{DRIVE_API_BASE}/files", params=params, timeout=60.0)
            payload = resp.json()
            items.extend(payload.get("files") or [])
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        return items

    def list_tree(
        self,
        drive_path: str,
        *,
        recursive: bool = True,
        allow_missing: bool = False,
    ) -> list[dict[str, Any]]:
        meta = self.resolve_path(drive_path)
        if meta is None:
            if allow_missing:
                return []
            raise DriveApiError(
                f"Drive path not found: {drive_path}",
                status_code=404,
                exit_code=EXIT_NOT_FOUND,
                error_class="NOT_FOUND",
            )
        if meta.get("mimeType") != FOLDER_MIME:
            return [self._to_lsjson_entry(meta, str(meta.get("name") or ""))]

        results: list[dict[str, Any]] = []

        def _walk(fid: str, prefix: str) -> None:
            children = self.list_children(fid)
            # Deduplicate same-name items keeping latest modifiedTime
            by_name: dict[str, dict[str, Any]] = {}
            for item in children:
                nm = str(item.get("name") or "")
                prev = by_name.get(nm)
                if prev is None or str(item.get("modifiedTime") or "") > str(prev.get("modifiedTime") or ""):
                    by_name[nm] = item
            for nm in sorted(by_name.keys()):
                item = by_name[nm]
                rel = f"{prefix}/{nm}" if prefix else nm
                results.append(self._to_lsjson_entry(item, rel))
                if recursive and item.get("mimeType") == FOLDER_MIME:
                    _walk(str(item["id"]), rel)

        _walk(str(meta["id"]), "")
        return results

    @staticmethod
    def _to_lsjson_entry(item: Mapping[str, Any], rel_path: str) -> dict[str, Any]:
        is_dir = item.get("mimeType") == FOLDER_MIME
        raw_size = item.get("size")
        size = -1 if is_dir else int(raw_size or 0)
        return {
            "Path": rel_path,
            "Name": str(item.get("name") or posixpath.basename(rel_path)),
            "Size": size,
            "IsDir": is_dir,
            "ModTime": str(item.get("modifiedTime") or ""),
            "ID": str(item.get("id") or ""),
            "MD5": item.get("md5Checksum"),
        }

    def stat(self, drive_path: str) -> dict[str, Any]:
        meta = self.resolve_path(drive_path)
        if meta is None:
            return {"exists": False, "is_dir": None, "size": None, "id": None, "md5": None}
        is_dir = meta.get("mimeType") == FOLDER_MIME
        size = None if is_dir else int(meta.get("size") or 0)
        return {
            "exists": True,
            "is_dir": is_dir,
            "size": size,
            "id": str(meta.get("id") or ""),
            "md5": meta.get("md5Checksum"),
        }

    # --- File transfers ---

    def cat_to_stream(self, drive_path: str, out_stream: Any) -> None:
        meta = self.resolve_path(drive_path)
        if meta is None:
            raise DriveApiError(
                f"Drive file not found: {drive_path}",
                status_code=404,
                exit_code=EXIT_NOT_FOUND,
                error_class="NOT_FOUND",
            )
        if meta.get("mimeType") == FOLDER_MIME:
            raise DriveApiError(f"Cannot cat a Drive folder: {drive_path}")
        resp = self._api_request(
            "GET",
            f"{DRIVE_API_BASE}/files/{meta['id']}",
            params={"alt": "media", "supportsAllDrives": "true"},
            stream=True,
            timeout=300.0,
        )
        try:
            for chunk in resp.iter_content(_DOWNLOAD_BUF_BYTES):
                if chunk:
                    out_stream.write(chunk)
                    self._limiter.consume(len(chunk))
            out_stream.flush()
        finally:
            resp.close()

    @staticmethod
    def _cleanup_stale_tmp_files(root: Path) -> None:
        """Remove orphaned `.*.cdb.<dead_pid>.*.tmp` files left by killed/preempted workers."""
        if not root.is_dir():
            return
        cur_pid = os.getpid()
        for p in root.rglob(".*.cdb.*.tmp"):
            if not p.is_file():
                continue
            m = re.search(r"\.cdb\.(\d+)\.\d+\.tmp$", p.name)
            if not m:
                continue
            pid = int(m.group(1))
            if pid == cur_pid:
                continue
            alive = False
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
            if not alive:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

    def download_file_meta(
        self,
        meta: Mapping[str, Any],
        dest_file: Path,
        *,
        checksum: bool = False,
        dry_run: bool = False,
    ) -> bool:
        expected_size = int(meta["size"]) if meta.get("size") is not None else None
        remote_md5 = str(meta.get("md5Checksum") or "").lower()
        if dest_file.is_file() and expected_size is not None and dest_file.stat().st_size == expected_size:
            # Always compare MD5 when remote_md5 is present so equal-size overwrites (e.g. PyTorch ckpts)
            # are NEVER silently skipped!
            if remote_md5:
                if _md5_file(dest_file).lower() == remote_md5:
                    return False  # exact match (size + MD5)
            elif expected_size == 0 and not checksum:
                return False
        if dry_run:
            return True

        dest_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_file.with_name(f".{dest_file.name}.cdb.{os.getpid()}.{threading.get_ident()}.tmp")
        max_stream_attempts = max(1, min(self._max_retries, 3) + 1)
        written = 0
        resumed = False
        try:
            for dl_attempt in range(max_stream_attempts):
                dl_headers = {"Range": f"bytes={written}-"} if written > 0 else None
                ok_codes = (200, 206) if written > 0 else (200,)
                try:
                    resp = self._api_request(
                        "GET",
                        f"{DRIVE_API_BASE}/files/{meta['id']}",
                        headers=dl_headers,
                        params={"alt": "media", "supportsAllDrives": "true"},
                        stream=True,
                        timeout=300.0,
                        ok_statuses=ok_codes,
                    )
                except DriveApiError as exc:
                    if not exc.retryable or dl_attempt >= max_stream_attempts - 1:
                        raise
                    self._sleep(min(30.0, 1.5 * (2**dl_attempt)))
                    continue

                if written > 0 and resp.status_code == 200:
                    # Server ignored Range and returned the full payload from byte 0
                    written = 0
                    open_mode = "wb"
                elif written > 0 and resp.status_code == 206:
                    resumed = True
                    open_mode = "ab"
                else:
                    open_mode = "wb"

                try:
                    with tmp_path.open(open_mode) as fh:
                        for chunk in resp.iter_content(_DOWNLOAD_BUF_BYTES):
                            if chunk:
                                fh.write(chunk)
                                written += len(chunk)
                                self._limiter.consume(len(chunk))
                except Exception as exc:
                    if dl_attempt >= max_stream_attempts - 1:
                        raise DriveApiError(
                            f"Download stream failed for '{dest_file.name}' after {written} bytes: {exc}",
                            error_class="NETWORK",
                            retryable=True,
                        ) from exc
                    self._sleep(min(30.0, 1.5 * (2**dl_attempt)))
                    continue
                finally:
                    resp.close()

                if expected_size is not None and written < expected_size:
                    if dl_attempt < max_stream_attempts - 1:
                        self._sleep(min(30.0, 1.5 * (2**dl_attempt)))
                        continue
                    raise DriveApiError(
                        f"Incomplete download for '{dest_file.name}': got {written} bytes, expected {expected_size}",
                        error_class="NETWORK",
                        retryable=True,
                    )
                if expected_size is not None and written > expected_size:
                    raise DriveApiError(
                        f"Oversized download for '{dest_file.name}': got {written} bytes, expected {expected_size}",
                        error_class="INTEGRITY",
                    )
                break

            if remote_md5 and (checksum or resumed):
                actual_md5 = _md5_file(tmp_path).lower()
                if actual_md5 != remote_md5:
                    raise DriveApiError(
                        f"INTEGRITY_ERROR: md5 mismatch downloading '{dest_file.name}': "
                        f"expected={remote_md5} actual={actual_md5}",
                        error_class="INTEGRITY",
                    )
            os.replace(tmp_path, dest_file)
            return True
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def get(
        self,
        drive_path: str,
        local_path: str | Path,
        *,
        file_to_file: bool = False,
        workers: int = 8,
        checksum: bool = False,
        exclude: Iterable[str] = (),
        mirror: bool = False,
        max_delete: int = 20,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        meta = self.resolve_path(drive_path)
        if meta is None:
            raise DriveApiError(
                f"Drive path not found: {drive_path}",
                status_code=404,
                exit_code=EXIT_NOT_FOUND,
                error_class="NOT_FOUND",
            )
        dest = Path(local_path)
        excludes = list(exclude) + [p for p in _INTERNAL_TMP_EXCLUDES if p not in exclude]

        if meta.get("mimeType") != FOLDER_MIME:
            fname = str(meta.get("name") or posixpath.basename(normalize_drive_path(drive_path)))
            if file_to_file:
                target_file = dest
            elif dest.is_dir() or str(local_path).endswith(("/", "\\")):
                target_file = dest / fname
            else:
                target_file = dest
            transferred = self.download_file_meta(meta, target_file, checksum=checksum, dry_run=dry_run)
            return {"downloaded": 1 if transferred else 0, "skipped": 0 if transferred else 1}

        # Directory download
        dest.mkdir(parents=True, exist_ok=True)
        if not dry_run:
            self._cleanup_stale_tmp_files(dest)
        entries = self.list_tree(drive_path, recursive=True, allow_missing=False)
        tasks: list[tuple[dict[str, Any], Path, str]] = []
        for entry in entries:
            if entry["IsDir"]:
                if not dry_run:
                    (dest / entry["Path"]).mkdir(parents=True, exist_ok=True)
                continue
            if _matches_exclude(entry["Path"], entry["Name"], excludes):
                continue
            item_meta = {
                "id": entry["ID"],
                "name": entry["Name"],
                "size": entry["Size"],
                "md5Checksum": entry.get("MD5"),
            }
            tasks.append((item_meta, dest / entry["Path"], entry["Path"]))

        downloaded = 0
        skipped = 0
        failed: list[dict[str, Any]] = []
        first_err: DriveApiError | None = None
        max_w = max(1, min(int(workers), max(1, len(tasks))))
        if max_w == 1 or len(tasks) <= 1:
            for item_meta, out_file, rel_path in tasks:
                try:
                    if self.download_file_meta(item_meta, out_file, checksum=checksum, dry_run=dry_run):
                        downloaded += 1
                    else:
                        skipped += 1
                except Exception as exc:
                    if isinstance(exc, DriveApiError) and first_err is None:
                        first_err = exc
                    failed.append({"path": rel_path, "error": str(exc)})
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
                fut_map = {
                    pool.submit(self.download_file_meta, item_meta, out_file, checksum=checksum, dry_run=dry_run): rel_path
                    for item_meta, out_file, rel_path in tasks
                }
                for fut in concurrent.futures.as_completed(fut_map):
                    rel_path = fut_map[fut]
                    try:
                        if fut.result():
                            downloaded += 1
                        else:
                            skipped += 1
                    except Exception as exc:
                        if isinstance(exc, DriveApiError) and first_err is None:
                            first_err = exc
                        failed.append({"path": rel_path, "error": str(exc)})

        if failed:
            res_fail: dict[str, Any] = {"downloaded": downloaded, "skipped": skipped, "failed": failed}
            raise DriveApiError(
                f"Download failed for {len(failed)}/{len(tasks)} file(s): {failed[0]['path']}: {failed[0]['error']}",
                status_code=first_err.status_code if first_err else None,
                error_class=first_err.error_class if first_err else "UNKNOWN",
                retryable=first_err.retryable if first_err else False,
                data=res_fail,
            )

        deleted = 0
        if mirror:
            remote_rels = {
                e["Path"]
                for e in entries
                if not e["IsDir"] and not _matches_exclude(e["Path"], e["Name"], excludes)
            }
            if not remote_rels:
                sys.stderr.write(
                    f"[drive-api] WARNING: skipping mirror local deletions because remote dir '{drive_path}' "
                    "has no eligible files.\n"
                )
            else:
                local_extras: list[Path] = []
                for lp in sorted(dest.rglob("*")):
                    if not lp.is_file():
                        continue
                    rel = lp.relative_to(dest).as_posix()
                    if rel not in remote_rels and not _matches_exclude(rel, lp.name, excludes):
                        local_extras.append(lp)
                if len(local_extras) > int(max_delete):
                    sys.stderr.write(
                        f"[drive-api] WARNING: mirror local delete count ({len(local_extras)}) exceeds "
                        f"--max-delete ({max_delete}); skipping local deletions.\n"
                    )
                else:
                    for lp in local_extras:
                        if not dry_run:
                            try:
                                lp.unlink()
                            except OSError:
                                continue
                        deleted += 1
            return {"downloaded": downloaded, "skipped": skipped, "deleted": deleted}
        return {"downloaded": downloaded, "skipped": skipped}

    def upload_file(
        self,
        local_file: Path,
        dest_drive_file: str,
        *,
        chunk_mb: int = _DEFAULT_CHUNK_MB,
        checksum: bool = False,
        dry_run: bool = False,
    ) -> bool:
        if not local_file.is_file():
            raise DriveApiError(f"Local source file not found: {local_file}", error_class="NOT_FOUND")
        norm = normalize_drive_path(dest_drive_file)
        if not norm:
            raise DriveApiError("Destination Drive file path cannot be empty.", error_class="GUARDRAIL")
        parent_rel = posixpath.dirname(norm)
        filename = posixpath.basename(norm)

        st_before = local_file.stat()
        local_size = st_before.st_size
        before_sig = (st_before.st_size, st_before.st_mtime_ns)
        local_md5 = _md5_file(local_file).lower()

        parent_id = self.ensure_folder(parent_rel)
        with self._file_lock(parent_id, filename):
            existing = self._find_child(parent_id, filename, folders_only=False)
            existing_id: str | None = None
            if existing is not None and existing.get("mimeType") != FOLDER_MIME:
                existing_id = str(existing["id"])
                remote_size = int(existing["size"]) if existing.get("size") is not None else None
                remote_md5 = str(existing.get("md5Checksum") or "").lower()
                if remote_size == local_size:
                    # Always compare MD5 when remote_md5 is present so equal-size PyTorch ckpt overwrites
                    # (e.g. *_latest.pt / *_best.pt) are NEVER silently skipped!
                    if remote_md5:
                        if local_md5 == remote_md5:
                            return False  # exact match (size + MD5)
                    elif local_size == 0 and not checksum:
                        return False

            if dry_run:
                return True

            raw_chunk = max(_CHUNK_UNIT, int(chunk_mb) * 1024 * 1024)
            chunk_size = (raw_chunk // _CHUNK_UNIT) * _CHUNK_UNIT
            max_session_rebuilds = 2

            for session_attempt in range(max_session_rebuilds + 1):
                # Initiate resumable upload session (PATCH existing in-place to avoid duplicates; POST if new)
                init_headers = {
                    "X-Upload-Content-Type": "application/octet-stream",
                    "X-Upload-Content-Length": str(local_size),
                }
                if existing_id:
                    init_url = f"{DRIVE_UPLOAD_BASE}/files/{existing_id}"
                    init_method = "PATCH"
                    init_meta: dict[str, Any] = {"name": filename}
                else:
                    init_url = f"{DRIVE_UPLOAD_BASE}/files"
                    init_method = "POST"
                    init_meta = {"name": filename, "parents": [parent_id]}

                init_resp = self._api_request(
                    init_method,
                    init_url,
                    headers=init_headers,
                    params={"uploadType": "resumable", "fields": _FILE_FIELDS, "supportsAllDrives": "true"},
                    json_body=init_meta,
                    timeout=60.0,
                    ok_statuses=(200,),
                )
                session_uri = init_resp.headers.get("location")
                if not session_uri:
                    raise DriveApiError(
                        f"Drive resumable upload init returned no Location header for '{filename}'.",
                        error_class="UNKNOWN",
                    )

                final_meta: dict[str, Any] | None = None
                if local_size == 0:
                    resp0 = self._api_request(
                        "PUT",
                        session_uri,
                        headers={"Content-Length": "0", "Content-Type": "application/octet-stream"},
                        data=b"",
                        timeout=60.0,
                        ok_statuses=(200, 201),
                    )
                    final_meta = resp0.json() if resp0.body else {}
                    self._verify_uploaded_file(local_file, filename, before_sig, local_size, local_md5, final_meta)
                    return True

                offset = 0
                stall_count = 0
                session_expired = False

                with local_file.open("rb") as fh:
                    while offset < local_size:
                        fh.seek(offset)
                        chunk = fh.read(chunk_size)
                        if not chunk:
                            break
                        end_byte = offset + len(chunk) - 1
                        self._limiter.consume(len(chunk))

                        chunk_headers = {
                            "Content-Length": str(len(chunk)),
                            "Content-Type": "application/octet-stream",
                            "Content-Range": f"bytes {offset}-{end_byte}/{local_size}",
                        }
                        try:
                            # max_retries=0 prevents blind re-PUT of the same Content-Range on timeout/5xx;
                            # 401 refresh still runs once inside _api_request, and transient failures fall
                            # into outer backoff + _query_resume_offset.
                            resp = self._api_request(
                                "PUT",
                                session_uri,
                                headers=chunk_headers,
                                data=chunk,
                                timeout=300.0,
                                ok_statuses=(200, 201, 308),
                                max_retries=0,
                            )
                        except DriveApiError as exc:
                            if exc.status_code in (404, 410):
                                session_expired = True
                                break
                            if not exc.retryable:
                                raise
                            stall_count += 1
                            if stall_count > self._max_retries:
                                raise DriveApiError(
                                    f"Resumable upload stalled for '{filename}' at offset {offset}/{local_size}: {exc}",
                                    status_code=exc.status_code,
                                    error_class=exc.error_class,
                                    retryable=True,
                                ) from exc
                            self._sleep(min(30.0, 1.5 * (2 ** (stall_count - 1))))
                            try:
                                resumed_offset, resumed_meta = self._query_resume_offset(session_uri, local_size)
                            except DriveApiError as q_exc:
                                if q_exc.status_code in (404, 410):
                                    session_expired = True
                                    break
                                if not q_exc.retryable:
                                    raise
                                continue
                            if resumed_offset >= local_size:
                                final_meta = resumed_meta
                                offset = local_size
                                break
                            if resumed_offset > offset:
                                stall_count = 0
                            offset = resumed_offset
                            continue

                        if resp.status_code in (200, 201):
                            final_meta = resp.json() if resp.body else {}
                            offset = local_size
                            break
                        if resp.status_code == 308:
                            rng = resp.headers.get("range")
                            if rng and "-" in rng:
                                try:
                                    new_offset = int(rng.rsplit("-", 1)[1]) + 1
                                except ValueError:
                                    new_offset = end_byte + 1
                            else:
                                new_offset = end_byte + 1
                            if new_offset > offset:
                                stall_count = 0
                                offset = new_offset
                            else:
                                stall_count += 1
                                if stall_count > self._max_retries:
                                    raise DriveApiError(
                                        f"Resumable upload made no progress for '{filename}' at offset {offset}/{local_size}",
                                        error_class="NETWORK",
                                        retryable=True,
                                    )
                                self._sleep(min(30.0, 1.5 * (2 ** (stall_count - 1))))

                if session_expired:
                    if session_attempt < max_session_rebuilds:
                        self._sleep(min(10.0, 2.0 * (session_attempt + 1)))
                        continue
                    raise DriveApiError(
                        f"Resumable upload session expired (404/410) {max_session_rebuilds + 1} times for '{filename}'.",
                        status_code=410,
                        error_class="NETWORK",
                        retryable=True,
                    )

                self._verify_uploaded_file(local_file, filename, before_sig, local_size, local_md5, final_meta)
                return True
            raise DriveApiError(f"Resumable upload failed for '{filename}'.", error_class="NETWORK", retryable=True)

    @staticmethod
    def _verify_uploaded_file(
        local_file: Path,
        filename: str,
        before_sig: tuple[int, int],
        local_size: int,
        local_md5: str,
        remote_meta: Mapping[str, Any] | None,
    ) -> None:
        """Verify local file did not mutate mid-upload and remote size/MD5 match when returned."""
        try:
            st_after = local_file.stat()
            after_sig = (st_after.st_size, st_after.st_mtime_ns)
        except OSError as exc:
            raise DriveApiError(
                f"INTEGRITY_ERROR: source file '{filename}' vanished during upload: {exc}",
                error_class="INTEGRITY",
            ) from exc
        if after_sig != before_sig:
            raise DriveApiError(
                f"INTEGRITY_ERROR: source file '{filename}' changed during upload "
                f"(before={before_sig}, after={after_sig}); write to a temp file and atomically rename instead.",
                error_class="INTEGRITY",
            )
        if not remote_meta:
            return
        remote_size_raw = remote_meta.get("size")
        if remote_size_raw is not None and int(remote_size_raw) != local_size:
            raise DriveApiError(
                f"INTEGRITY_ERROR: uploaded size mismatch for '{filename}': "
                f"local={local_size} remote={remote_size_raw}",
                error_class="INTEGRITY",
            )
        remote_md5 = str(remote_meta.get("md5Checksum") or "").lower()
        if remote_md5 and remote_md5 != local_md5:
            raise DriveApiError(
                f"INTEGRITY_ERROR: uploaded md5 mismatch for '{filename}': "
                f"local={local_md5} remote={remote_md5}",
                error_class="INTEGRITY",
            )

    def _query_resume_offset(self, session_uri: str, total_size: int) -> tuple[int, dict[str, Any] | None]:
        resp = self._api_request(
            "PUT",
            session_uri,
            headers={"Content-Length": "0", "Content-Range": f"bytes */{total_size}"},
            data=b"",
            timeout=60.0,
            ok_statuses=(200, 201, 308),
            max_retries=1,
        )
        if resp.status_code in (200, 201):
            return total_size, (resp.json() if resp.body else {})
        rng = resp.headers.get("range")
        if rng and "-" in rng:
            try:
                return int(rng.rsplit("-", 1)[1]) + 1, None
            except ValueError:
                pass
        return 0, None

    def put(
        self,
        local_path: str | Path,
        drive_path: str,
        *,
        file_to_file: bool = False,
        into_dir: bool = False,
        workers: int = 4,
        chunk_mb: int = _DEFAULT_CHUNK_MB,
        checksum: bool = False,
        exclude: Iterable[str] = (),
        min_age_s: float = 0.0,
        dry_run: bool = False,
    ) -> dict[str, int]:
        src = Path(local_path)
        if not src.exists():
            raise DriveApiError(f"Local source path not found: {local_path}")
        excludes = list(exclude)

        if src.is_file():
            if file_to_file:
                target_file = drive_path
            else:
                # Default matches `rclone copy <file> <remote_dir>`: place file inside <drive_path>
                # even if <drive_path> does not exist yet on Drive.
                norm_dir = normalize_drive_path(drive_path)
                target_file = f"{norm_dir}/{src.name}" if norm_dir else src.name
            uploaded = self.upload_file(src, target_file, chunk_mb=chunk_mb, checksum=checksum, dry_run=dry_run)
            return {"uploaded": 1 if uploaded else 0, "skipped": 0 if uploaded else 1}

        # Directory upload
        dir_excludes = list(excludes) + [p for p in _INTERNAL_TMP_EXCLUDES if p not in excludes]
        norm_dest = normalize_drive_path(drive_path)
        self.ensure_folder(norm_dest)
        now = time.time()
        tasks: list[tuple[Path, str, str]] = []
        for p in sorted(src.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(src).as_posix()
            if _matches_exclude(rel, p.name, dir_excludes):
                continue
            if min_age_s > 0:
                try:
                    if (now - p.stat().st_mtime) < min_age_s:
                        continue
                except OSError:
                    continue
            dest_rel = f"{norm_dest}/{rel}" if norm_dest else rel
            tasks.append((p, dest_rel, rel))

        uploaded = 0
        skipped = 0
        failed: list[dict[str, Any]] = []
        first_err: DriveApiError | None = None
        max_w = max(1, min(int(workers), max(1, len(tasks))))
        if max_w == 1 or len(tasks) <= 1:
            for lf, dr, rel in tasks:
                try:
                    if self.upload_file(lf, dr, chunk_mb=chunk_mb, checksum=checksum, dry_run=dry_run):
                        uploaded += 1
                    else:
                        skipped += 1
                except Exception as exc:
                    if isinstance(exc, DriveApiError) and first_err is None:
                        first_err = exc
                    failed.append({"path": rel, "error": str(exc)})
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
                fut_map = {
                    pool.submit(self.upload_file, lf, dr, chunk_mb=chunk_mb, checksum=checksum, dry_run=dry_run): rel
                    for lf, dr, rel in tasks
                }
                for fut in concurrent.futures.as_completed(fut_map):
                    rel = fut_map[fut]
                    try:
                        if fut.result():
                            uploaded += 1
                        else:
                            skipped += 1
                    except Exception as exc:
                        if isinstance(exc, DriveApiError) and first_err is None:
                            first_err = exc
                        failed.append({"path": rel, "error": str(exc)})

        if failed:
            res_fail: dict[str, Any] = {"uploaded": uploaded, "skipped": skipped, "failed": failed}
            raise DriveApiError(
                f"Upload failed for {len(failed)}/{len(tasks)} file(s): {failed[0]['path']}: {failed[0]['error']}",
                status_code=first_err.status_code if first_err else None,
                error_class=first_err.error_class if first_err else "UNKNOWN",
                retryable=first_err.retryable if first_err else False,
                data=res_fail,
            )
        return {"uploaded": uploaded, "skipped": skipped}

    def mv(self, src_drive_path: str, dest_drive_path: str) -> dict[str, Any]:
        src_meta = self.resolve_path(src_drive_path)
        if src_meta is None:
            raise DriveApiError(
                f"Drive source not found for mv: {src_drive_path}",
                status_code=404,
                exit_code=EXIT_NOT_FOUND,
                error_class="NOT_FOUND",
            )
        src_id = str(src_meta["id"])
        dest_norm = normalize_drive_path(dest_drive_path)
        dest_parent_rel = posixpath.dirname(dest_norm)
        dest_name = posixpath.basename(dest_norm)
        dest_parent_id = self.ensure_folder(dest_parent_rel)

        with self._file_lock(dest_parent_id, dest_name):
            # Record any existing target BEFORE rename, but NEVER trash it until PATCH succeeds!
            # Google Drive allows temporary duplicate names in a folder, eliminating preemption data-loss windows.
            existing_dest = self._find_child(dest_parent_id, dest_name, folders_only=False)
            old_dest_id = (
                str(existing_dest["id"])
                if existing_dest is not None and str(existing_dest["id"]) != src_id
                else None
            )

            old_parents = [str(p) for p in (src_meta.get("parents") or [])]
            params: dict[str, Any] = {"fields": _FILE_FIELDS, "supportsAllDrives": "true"}
            if dest_parent_id not in old_parents:
                params["addParents"] = dest_parent_id
                if old_parents:
                    params["removeParents"] = ",".join(old_parents)

            resp = self._api_request(
                "PATCH",
                f"{DRIVE_API_BASE}/files/{src_id}",
                params=params,
                json_body={"name": dest_name},
                timeout=60.0,
            )
            moved = resp.json()

            if old_dest_id is not None:
                try:
                    self.delete_by_id(old_dest_id)
                except DriveApiError as exc:
                    sys.stderr.write(
                        f"[drive-api] WARNING: failed to trash superseded file '{dest_name}' ({old_dest_id}): {exc}\n"
                    )
            return moved

    def delete_by_id(self, file_id: str) -> None:
        """Move a Drive file/folder to Trash (`trashed=true`, 30-day recoverable) instead of permanent DELETE."""
        self._api_request(
            "PATCH",
            f"{DRIVE_API_BASE}/files/{file_id}",
            params={"supportsAllDrives": "true"},
            json_body={"trashed": True},
            timeout=60.0,
            ok_statuses=(200, 204, 404),
        )

    def rm(self, drive_path: str) -> bool:
        meta = self.resolve_path(drive_path)
        if meta is None:
            return False
        self.delete_by_id(str(meta["id"]))
        return True

    def sync_copy(
        self,
        local_dir: str | Path,
        drive_dir: str,
        *,
        mode: str = "copy",
        max_delete: int = 20,
        min_age_s: float = 0.0,
        workers: int = 4,
        chunk_mb: int = _DEFAULT_CHUNK_MB,
        checksum: bool = False,
        exclude: Iterable[str] = (),
        dry_run: bool = False,
    ) -> dict[str, int]:
        src = Path(local_dir)
        if not src.is_dir():
            return {"uploaded": 0, "skipped": 0, "deleted": 0}
        excludes = list(exclude)

        if mode == "mirror":
            # Empty-source guard: never wipe Drive if local dir has zero eligible files
            has_any = any(
                p.is_file() and not _matches_exclude(p.relative_to(src).as_posix(), p.name, excludes)
                for p in src.rglob("*")
            )
            if not has_any:
                sys.stderr.write(f"[drive-api] WARNING: skipping mirror sync for empty source dir {src}\n")
                return {"uploaded": 0, "skipped": 0, "deleted": 0}

        res = self.put(
            src,
            drive_dir,
            workers=workers,
            chunk_mb=chunk_mb,
            checksum=checksum,
            exclude=excludes,
            min_age_s=min_age_s,
            dry_run=dry_run,
        )
        deleted = 0
        if mode == "mirror":
            local_rels = {
                p.relative_to(src).as_posix()
                for p in src.rglob("*")
                if p.is_file() and not _matches_exclude(p.relative_to(src).as_posix(), p.name, excludes)
            }
            remote_entries = self.list_tree(drive_dir, recursive=True, allow_missing=True)
            extras = [
                e
                for e in remote_entries
                if not e["IsDir"]
                and e["Path"] not in local_rels
                and not _matches_exclude(e["Path"], e["Name"], excludes)
            ]
            if len(extras) > int(max_delete):
                sys.stderr.write(
                    f"[drive-api] WARNING: mirror delete count ({len(extras)}) exceeds --max-delete ({max_delete}); "
                    "skipping remote deletions.\n"
                )
            elif not dry_run:
                for extra in extras:
                    self.delete_by_id(extra["ID"])
                    deleted += 1
        return {**res, "deleted": deleted}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="drive_api.py", description="VM-side Google Drive v3 REST client")
    parser.add_argument("--oauth", default=None, help="Path to drive_oauth.json (default /tmp/cdb/drive_oauth.json)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("about", help="Verify OAuth & Drive quota")

    p_mk = sub.add_parser("mkdir", help="Ensure Drive folder exists")
    p_mk.add_argument("drive_path")

    for name in ("exists", "stat"):
        p_ex = sub.add_parser(name, help="Check Drive path existence and print JSON metadata (exit 0/3)")
        p_ex.add_argument("drive_path")

    p_ls = sub.add_parser("ls", help="List Drive folder")
    p_ls.add_argument("drive_path")
    p_ls.add_argument("--recursive", "-R", action="store_true")
    p_ls.add_argument("--json", dest="as_json", action="store_true")
    p_ls.add_argument("--allow-missing", action="store_true")

    p_cat = sub.add_parser("cat", help="Print Drive file content to stdout")
    p_cat.add_argument("drive_path")

    for name in ("get", "pull"):
        p_get = sub.add_parser(name, help="Download Drive file or directory to local VM path")
        p_get.add_argument("drive_path")
        p_get.add_argument("local_path")
        p_get.add_argument("--file-to-file", action="store_true")
        p_get.add_argument("--workers", type=int, default=8)
        p_get.add_argument("--checksum", action="store_true")
        p_get.add_argument("--exclude", action="append", default=[])
        p_get.add_argument("--mirror", action="store_true")
        p_get.add_argument("--max-delete", type=int, default=20)
        p_get.add_argument("--bwlimit", default=None)
        p_get.add_argument("--dry-run", action="store_true")

    p_put = sub.add_parser("put", help="Upload local VM file or directory to Drive")
    p_put.add_argument("local_path")
    p_put.add_argument("drive_path")
    p_put.add_argument("--file-to-file", action="store_true")
    p_put.add_argument("--into-dir", action="store_true")
    p_put.add_argument("--workers", type=int, default=4)
    p_put.add_argument("--chunk-mb", type=int, default=_DEFAULT_CHUNK_MB)
    p_put.add_argument("--checksum", action="store_true")
    p_put.add_argument("--exclude", action="append", default=[])
    p_put.add_argument("--min-age", default=None)
    p_put.add_argument("--bwlimit", default=None)
    p_put.add_argument("--dry-run", action="store_true")

    p_mv = sub.add_parser("mv", help="Atomically rename/move Drive file")
    p_mv.add_argument("src_drive_path")
    p_mv.add_argument("dest_drive_path")

    p_sc = sub.add_parser("sync-copy", help="Upload local directory to Drive (copy or mirror)")
    p_sc.add_argument("local_dir")
    p_sc.add_argument("drive_dir")
    p_sc.add_argument("--mode", choices=["copy", "mirror"], default="copy")
    p_sc.add_argument("--max-delete", type=int, default=20)
    p_sc.add_argument("--min-age", default=None)
    p_sc.add_argument("--workers", type=int, default=4)
    p_sc.add_argument("--chunk-mb", type=int, default=_DEFAULT_CHUNK_MB)
    p_sc.add_argument("--checksum", action="store_true")
    p_sc.add_argument("--exclude", action="append", default=[])
    p_sc.add_argument("--bwlimit", default=None)
    p_sc.add_argument("--dry-run", action="store_true")

    p_rm = sub.add_parser("rm", help="Delete Drive file or folder")
    p_rm.add_argument("drive_path")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        bwlimit_bps = parse_bwlimit_bps(getattr(args, "bwlimit", None))
        client = DriveV3Client.from_oauth_file(args.oauth, bwlimit_bps=bwlimit_bps)

        if args.cmd == "about":
            print(json.dumps(client.about(), ensure_ascii=False))
            return EXIT_OK
        if args.cmd == "mkdir":
            fid = client.ensure_folder(args.drive_path)
            print(json.dumps({"id": fid, "path": normalize_drive_path(args.drive_path)}, ensure_ascii=False))
            return EXIT_OK
        if args.cmd in ("exists", "stat"):
            info = client.stat(args.drive_path)
            print(json.dumps(info, ensure_ascii=False))
            return EXIT_OK if info["exists"] else EXIT_NOT_FOUND
        if args.cmd == "ls":
            entries = client.list_tree(args.drive_path, recursive=args.recursive, allow_missing=args.allow_missing)
            if args.as_json:
                print(json.dumps(entries, ensure_ascii=False))
            else:
                for entry in entries:
                    print(entry["Path"])
            return EXIT_OK
        if args.cmd == "cat":
            client.cat_to_stream(args.drive_path, sys.stdout.buffer)
            return EXIT_OK
        if args.cmd in ("get", "pull"):
            res = client.get(
                args.drive_path,
                args.local_path,
                file_to_file=args.file_to_file,
                workers=args.workers,
                checksum=args.checksum,
                exclude=args.exclude,
                mirror=args.mirror,
                max_delete=args.max_delete,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False))
            return EXIT_OK
        if args.cmd == "put":
            res = client.put(
                args.local_path,
                args.drive_path,
                file_to_file=args.file_to_file,
                into_dir=args.into_dir,
                workers=args.workers,
                chunk_mb=args.chunk_mb,
                checksum=args.checksum,
                exclude=args.exclude,
                min_age_s=parse_duration_s(args.min_age),
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False))
            return EXIT_OK
        if args.cmd == "mv":
            meta = client.mv(args.src_drive_path, args.dest_drive_path)
            print(json.dumps({"id": meta.get("id"), "name": meta.get("name")}, ensure_ascii=False))
            return EXIT_OK
        if args.cmd == "sync-copy":
            res = client.sync_copy(
                args.local_dir,
                args.drive_dir,
                mode=args.mode,
                max_delete=args.max_delete,
                min_age_s=parse_duration_s(args.min_age),
                workers=args.workers,
                chunk_mb=args.chunk_mb,
                checksum=args.checksum,
                exclude=args.exclude,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False))
            return EXIT_OK
        if args.cmd == "rm":
            deleted = client.rm(args.drive_path)
            print(json.dumps({"deleted": deleted}, ensure_ascii=False))
            return EXIT_OK
    except DriveApiError as exc:
        if exc.data is not None:
            print(json.dumps(exc.data, ensure_ascii=False))
        sys.stderr.write(f"[drive-api] ERROR: {exc}\n")
        err_obj = {
            "error_class": exc.error_class,
            "status": exc.status_code,
            "retryable": exc.retryable,
            "message": str(exc)[:300],
        }
        sys.stderr.write(json.dumps(err_obj, ensure_ascii=False) + "\n")
        return exc.exit_code
    except Exception as exc:
        sys.stderr.write(f"[drive-api] ERROR: {exc}\n")
        err_obj = {
            "error_class": "UNKNOWN",
            "status": None,
            "retryable": False,
            "message": str(exc)[:300],
        }
        sys.stderr.write(json.dumps(err_obj, ensure_ascii=False) + "\n")
        return EXIT_ERROR
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
