"""Local routing and bounded parallel authentication of eligible sites."""

import multiprocessing
import os
import shutil
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass, replace
from multiprocessing.connection import wait as wait_probes

from .config import SITES, ResolvedSite, new_id
from .errors import (
    OPERATION_ERRORS,
    TEARDOWN_KEYS,
    ExitCode,
    RelayError,
    classify_error,
    cleanup_failure,
    error_details,
    integrity_failure,
    is_interrupted,
    record_cleanup,
    require,
)
from .hub import Hub, _authenticate_hub, managed_hub
from .manifest import MirrorReceipt, Receipt, read_receipt_entries
from .network import network_isolation

_SDK_HUB = Hub
_PROBE_INTERRUPTED = 1
_PROBE_INTEGRITY = 2


@dataclass(frozen=True)
class ReceiptRoute:
    """Validated identities and independent scopes for one local receipt."""

    entries: dict[str, tuple[dict, Receipt | None]]
    mirror: MirrorReceipt | None
    source: tuple[dict, Receipt | None] | None = None
    download_sites: tuple[str, ...] = ()
    status_sites: tuple[str, ...] = ()
    cleanup_sites: tuple[str, ...] = ()

    def check_id(self, transfer_id, sites):
        if transfer_id:
            require(
                all(self.entries[s][0]["transfer_id"] == transfer_id for s in sites),
                "Conflicting ID",
            )

    def configured(self, a, config, redactor):
        """Only automatic downloads may omit entries without credentials."""
        redactor.check(self.mirror or self.source[1] or self.source[0])
        if not self.download_sites:
            return self
        sites = self.download_sites
        if a.endpoint not in SITES:
            sites = tuple(s for s in sites if s in config.sites)
        require(sites, "No configured mirror site", 3)
        self.check_id(a.transfer_id, sites)
        return replace(self, download_sites=sites)


def _mirror_route(a, route):
    """A cleanup selector never pins the download or its possible failover."""
    site = getattr(a, "site", None)
    cleaning = a.cmd == "clean" or (a.cmd == "pull" and a.clean)
    require(not site or cleaning, "--site requires a v2 clean operation", 2)
    require(not site or a.endpoint is None, "--site conflicts with --endpoint", 2)
    require(
        not getattr(a, "force_no_manifest", False),
        "--force-no-manifest cannot use a v2 receipt",
        2,
    )
    sites = tuple(s for s in SITES if s in route.entries)
    selected = site or a.endpoint
    if selected in SITES:
        require(selected in sites, "Site absent from mirror receipt")
    if a.endpoint in SITES:
        sites = (a.endpoint,)
    if a.cmd == "status":
        route.check_id(a.transfer_id, sites)
        return replace(route, status_sites=sites)
    if cleaning and a.yes and not getattr(a, "dry_run", False):
        require(
            site or (a.cmd == "clean" and a.endpoint in SITES),
            "Choose --site cn|ai|all for mirror cleanup",
            2,
        )
    cleanup = ()
    if cleaning:
        cleanup = (site,) if site in SITES else sites
        route.check_id(a.transfer_id, cleanup)
    downloads = sites if a.cmd == "pull" else ()
    return replace(route, download_sites=downloads, cleanup_sites=cleanup)


def resolve_receipt(a):
    """Read and validate once, before loading credentials or opening clients."""
    path = getattr(a, "from_receipt", None) or getattr(a, "resume_from", None)
    a.locator = None
    if path:
        entries, mirror = read_receipt_entries(
            path, resume=a.cmd == "push", legacy=a.cmd == "pull"
        )
        if a.cmd == "replicate":
            require(a.to not in entries, "Target site already in receipt", 2)
            return ReceiptRoute(entries, mirror, source=next(iter(entries.values())))
        if mirror:
            return _mirror_route(a, ReceiptRoute(entries, mirror))
    require(not getattr(a, "site", None), "--site requires a v2 clean operation", 2)
    if a.cmd == "clean" and a.force_no_manifest:
        require(a.endpoint in SITES and a.yes, "Explicit endpoint and --yes required")
    if not path:
        return None
    a.locator = next(iter(entries.values()))
    loc, _ = a.locator
    require(
        a.endpoint not in SITES or a.endpoint == loc["site"],
        "--endpoint conflicts with receipt site",
    )
    require(not a.transfer_id or a.transfer_id == loc["transfer_id"], "Conflicting ID")
    a.transfer_id = loc["transfer_id"]
    if a.cmd == "push":
        require(a.resume, "--no-resume conflicts with --resume-from", 2)
        require(
            not a.repo or (loc["repo_mode"] == "shared" and a.repo == loc["repo_id"]),
            "Conflicting repository or mode",
        )
        require(
            not a.namespace
            or (
                loc["repo_mode"] == "ephemeral"
                and a.namespace == loc["repo_id"].split("/")[0]
            ),
            "Conflicting namespace",
        )
    return ReceiptRoute(entries, None, source=a.locator)


def prepare_routes(a, config):
    """Return candidate sites for a single-repository command."""
    dual = config.endpoint == "auto" and len(config.sites) > 1
    if a.cmd == "push":
        if dual:
            require(
                a.locator
                or not a.resume
                or not (a.transfer_id_explicit or a.strict_resume),
                "Pin --endpoint cn|ai or use --resume-from to resume a dual-site transfer",
                2,
            )
            require(
                not a.consume or a.receipt_out,
                "Dual-site --consume requires --receipt-out outside the source tree",
                2,
            )
        require(
            not a.strict_resume or a.transfer_id,
            "--resume requires --transfer-id or --resume-from",
            2,
        )
        a.transfer_id = a.transfer_id or new_id()

    if a.locator:
        return [a.locator[0]["site"]]
    all_sites = a.cmd == "ls" and a.all_sites
    if all_sites:
        require(a.endpoint not in SITES, "Choose --all-sites or a single --endpoint", 2)
    if config.endpoint in SITES and not all_sites:
        return [config.endpoint]
    require(config.sites, "No site credentials. Configure [sites.cn] or [sites.ai]", 3)
    if dual and a.cmd not in ("doctor", "push") and not all_sites:
        option = "--all-sites" if a.cmd == "ls" else "--from-receipt"
        raise RelayError(2, f"Specify --endpoint cn|ai or use {option}")
    return [site for site in SITES if site in config.sites]


def _recommend(healthy, count):
    if len(healthy) == 1:
        reason = "single_site" if count == 1 else "fallback_only_healthy"
        return next(iter(healthy)), reason
    if round(abs(healthy["cn"].rtt_s - healthy["ai"].rtt_s), 9) < 0.05:
        return "cn", "tie_prefer_cn"
    return min(healthy, key=lambda s: healthy[s].rtt_s), "lowest_latency"


class _ProbedHub(Hub):
    """Keep the identity from the child. Only a transfer needs a local SDK."""

    def __init__(self, resolved, timeout):
        self._resolved = resolved
        self.site = resolved.site
        self.user = self.rtt_s = None
        self._timeout = timeout
        self._client = None
        self._lock = threading.Lock()

    def __getattr__(self, name):
        # Hub methods also use adapter state such as the delete lock.
        # Each authenticated profile must have exactly one local client.
        with self._lock:
            if self._client is None:
                try:
                    self._client = Hub(self._resolved, self._timeout)
                except OPERATION_ERRORS as exc:
                    # Local SDK initialization never reached a transport attempt.
                    error = classify_error(exc)
                    error.data = dict(error.data or {}, unresolved_cleanup=True)
                    if error is exc:
                        raise
                    raise error from exc
            return getattr(self._client, name)

    def set_timeout(self, timeout):
        self._timeout = timeout
        if self._client is not None:
            self._client.set_timeout(timeout)

    def close(self):
        if self._client is not None:
            self._client.close()


class _LocalProbe:
    """Transfer ownership of an injected, process-local client exactly once."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancelled = False
        self.owner = ExitStack()

    def attach(self, hub, owner):
        with self._lock:
            # A constructor can return after cancellation. In that case
            # the worker still owns its stack and will close the client.
            require(not self._cancelled, "Probe cancelled", 6)
            self.hub = hub
            self.owner = owner.pop_all()

    def close(self, *exc):
        with self._lock:
            self._cancelled = True
        return self.owner.__exit__(*exc)


def _check_probe_deadline(deadline):
    require(time.monotonic() < deadline, "Probe timed out", 6)


def _record_probe_failure(status, exc):
    """One writer per probe. Ordinary SDK errors still allow a healthy peer."""
    if status is None or status[0] == _PROBE_INTEGRITY:
        return
    if integrity_failure(exc):
        status[0] = _PROBE_INTEGRITY
    elif is_interrupted(exc):
        status[0] = _PROBE_INTERRUPTED


def _probe_identity(resolved, budget, deadline, local, status):
    with ExitStack() as scope, ExitStack() as owner:
        if local is None:
            sink = scope.enter_context(open(os.devnull, "w"))
            scope.enter_context(redirect_stdout(sink))
            scope.enter_context(redirect_stderr(sink))
            scope.enter_context(network_isolation(resolved.network))
        _check_probe_deadline(deadline)
        h = owner.enter_context(managed_hub(Hub(resolved, budget), {}))
        try:
            if local is not None:
                local.attach(h, owner)
            _check_probe_deadline(deadline)
            _authenticate_hub(h, probe=True)
            return h.user, h.rtt_s
        except OPERATION_ERRORS as exc:
            # managed_hub may block in close() until the parent kills us.
            _record_probe_failure(status, exc)
            raise


def _probe_teardown(error):
    """Send only classifications and flags, never SDK cleanup messages or objects."""
    if not error.unresolved_cleanup:
        return {}

    def details(item, message="Probe cleanup failed"):
        code = ExitCode[item["class"]]
        return {
            "class": code.name,
            "message": message,
            "retryable": item.get("retryable") is True,
        }

    data = error.data or {}
    report = {"unresolved_cleanup": True, "retryable": error.retryable}
    if data.get("unreaped"):
        report["unreaped"] = True
    if "cleanup_error" in data:
        report["cleanup_error"] = details(data["cleanup_error"])
    if "cleanup_errors" in data:
        report["cleanup_errors"] = [details(item) for item in data["cleanup_errors"]]
    if "close_errors" in data:
        report["close_errors"] = [
            details(item, "Probe session close failed") for item in data["close_errors"]
        ]
    return report


def _probe_worker(
    sender, resolved, budget, deadline, local=None, *, scratch=None, status=None
):
    if scratch is not None:
        # Only set this in the isolated child. The parent removes unfinished
        # SDK setup directories even if the constructor must be killed.
        tempfile.tempdir = scratch
    with sender:
        try:
            user, rtt = _probe_identity(resolved, budget, deadline, local, status)
            result = 0, user, rtt, ()
        except OPERATION_ERRORS as exc:
            _record_probe_failure(status, exc)
            error = classify_error(exc)
            if is_interrupted(exc) and error.exit_code != ExitCode.INTEGRITY:
                # A wrapped interrupt must stop selection even with a healthy peer.
                result = None, None, None, ()
            else:
                result = int(error.exit_code), str(error), None, _probe_teardown(error)
        with suppress(OSError):  # The deadline may already have closed the receiver.
            sender.send(result)


def _receive_probe(reader, site):
    try:
        code, value, rtt, teardown = reader.recv()
    except (OSError, EOFError) as exc:
        if is_interrupted(exc):
            raise
        # Keep a control pipe EOF local to the probe transport.
        code, value, rtt, teardown = 6, "Probe connection lost", None, {}
    if code is None:
        raise KeyboardInterrupt
    if not code:
        return value, rtt
    data = dict(teardown or {})
    if data.pop("retryable", True) is False:
        data["unresolved_cleanup"] = True
    for close in data.get("close_errors", ()):
        close["site"] = site
    raise RelayError(code, value, data=data or None)


def _reap_step(operation, failures, *, timeout=None, fallback=None):
    """Retry an interrupted step once without extending the join deadline."""
    deadline = None if timeout is None else time.monotonic() + timeout
    for _ in range(2):
        try:
            return operation() if timeout is None else operation(timeout)
        except OPERATION_ERRORS as exc:
            failures.append(exc)
            if not is_interrupted(exc):
                break
            if deadline is not None:
                timeout = max(0, deadline - time.monotonic())
    return fallback


def _stop_probe(process, failures):
    """Only a never-started or confirmed dead child can release its directory."""
    if _reap_step(lambda: process.pid is None, failures):
        return True
    kill_errors, later = [], []
    if _reap_step(process.is_alive, failures, fallback=True):
        _reap_step(process.kill, kill_errors)
    _reap_step(process.join, later, timeout=5)
    stopped = not _reap_step(process.is_alive, later, fallback=True)
    # A child can exit between the liveness check and kill(). Only ignore
    # that race after confirming the child is dead.
    for exc in kill_errors:
        if (
            not stopped
            or not isinstance(exc, OSError)
            or is_interrupted(exc)
            or integrity_failure(exc)
        ):
            failures.append(exc)
    failures.extend(later)
    return stopped


def _reap_probe(process, scratch=None, primary=None):
    failures = []
    if not _stop_probe(process, failures):
        prior = classify_error(primary).data if primary is not None else None
        data = dict(prior or {}, unreaped=True)
        error = RelayError(8, "Cannot stop site probe", data=data)
        for failure in failures:
            record_cleanup(error, error_details(classify_error(failure, chained=False)))
        if integrity_failure(primary) or any(map(integrity_failure, failures)):
            raise RelayError(7, "Probe integrity check failed", data=data) from primary
        if is_interrupted(primary):
            raise RelayError(1, "KeyboardInterrupt", data=data) from primary
        if any(map(is_interrupted, failures)):
            # Keep Ctrl-C visible to callers even if the interrupted kill failed.
            error.__cause__ = primary
            raise KeyboardInterrupt from error
        raise error from primary
    _reap_step(process.close, failures)
    if scratch is not None:
        scratch_errors = []
        _reap_step(lambda: shutil.rmtree(scratch), scratch_errors)
        if scratch_errors:
            cleanup_failure(primary, *failures, *scratch_errors)
    for terminal in (integrity_failure, is_interrupted):
        for failure in failures:
            if terminal(failure):
                raise failure
    if failures:
        cleanup_failure(primary, *failures)


def _use_local_probe():
    # Never import or construct the SDK on the dispatch path. Only an
    # already injected factory can require state from this interpreter.
    module = sys.modules.get("modelscope_hub.api")
    factory = vars(module).get("HubApi") if module is not None else None
    return Hub is not _SDK_HUB or (
        factory is not None
        and getattr(factory, "__module__", None) != "modelscope_hub.api"
    )


def _start_probe(resolved, budget, deadline, waiting, threads):
    _check_probe_deadline(deadline)
    receiver, sender = multiprocessing.Pipe(duplex=False)
    waiting.enter_context(receiver)
    args = sender, resolved, budget, deadline
    local = None
    if not _use_local_probe():
        # SDK imports, constructors and DNS may all ignore socket timeouts.
        # Spawn passes only this site's profile through a private pipe.
        with sender, ExitStack() as setup:
            status = multiprocessing.RawArray("B", 1)
            # A TemporaryDirectory finalizer could delete a live child's files.
            scratch = tempfile.mkdtemp()
            setup.callback(shutil.rmtree, scratch)
            process = multiprocessing.get_context("spawn").Process(
                target=_probe_worker,
                args=args,
                kwargs={"scratch": scratch, "status": status},
            )
            waiting.push(lambda _, exc, tb: _reap_probe(process, scratch, exc))
            setup.pop_all()
            _check_probe_deadline(deadline)
            process.start()
    else:
        status = bytearray(1)
        local = _LocalProbe()
        waiting.push(local.close)
        worker = threading.Thread(
            target=_probe_worker,
            args=(*args, local),
            kwargs={"status": status},
            daemon=True,
            name=f"whoami-{resolved.site}",
        )
        try:
            _check_probe_deadline(deadline)
            worker.start()
        except OPERATION_ERRORS:
            sender.close()
            raise
        threads.append(worker)
    return receiver, local, status


def _join_probes(threads):
    # Run after closing every cancelled client. Bound even an injected SDK
    # that ignores close(), without another per-site authentication timeout.
    until = time.monotonic() + 0.05
    for worker in threads:
        worker.join(max(0, until - time.monotonic()))


def _promote_probe(resolved, local, budget, cleanup):
    if local is None:
        return cleanup.enter_context(managed_hub(_ProbedHub(resolved, budget)))
    return local.hub


def _ready_probes(pending, deadline):
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        # Short waits let Windows deliver KeyboardInterrupt promptly.
        for reader in wait_probes(pending, min(0.1, remaining)):
            if time.monotonic() >= deadline:
                return
            resolved, local = pending.pop(reader)
            yield reader, resolved, local


def _reconcile_probes(statuses, primary):
    """Check terminal failures after reaping, even if a pipe reply was lost."""
    codes = {status[0] for status in statuses}
    if integrity_failure(primary):
        return
    if _PROBE_INTEGRITY in codes:
        data = primary.data if isinstance(primary, RelayError) else None
        raise RelayError(7, "Probe integrity check failed", data=data) from primary
    if _PROBE_INTERRUPTED in codes and not is_interrupted(primary):
        if isinstance(primary, RelayError) and primary.unresolved_cleanup:
            interrupt = KeyboardInterrupt()
            interrupt.__cause__ = primary
            raise RelayError(1, "KeyboardInterrupt", data=primary.data) from interrupt
        raise KeyboardInterrupt from primary


@dataclass(frozen=True)
class _ProbeReply:
    resolved: ResolvedSite
    local: _LocalProbe | None
    user: str
    rtt_s: float


def _collect_probes(config, candidates, budget, waiting, cleanup):
    deadline = time.monotonic() + budget
    pending, replies, failures = {}, {}, {}
    threads, statuses = [], []
    # LIFO: cancel clients and reap processes, join threads, then read statuses.
    waiting.push(lambda _, exc, tb: _reconcile_probes(statuses, exc))
    waiting.callback(_join_probes, threads)
    for site in candidates:
        try:
            _check_probe_deadline(deadline)
            resolved = config.resolve(site)
            reader, local, status = _start_probe(
                resolved, budget, deadline, waiting, threads
            )
            statuses.append(status)
            pending[reader] = resolved, local
        except Exception as exc:
            if is_interrupted(exc):
                raise
            failures[site] = classify_error(exc)
    for reader, resolved, local in _ready_probes(pending, deadline):
        try:
            user, rtt = _receive_probe(reader, resolved.site)
        except RelayError as exc:
            if is_interrupted(exc) or exc.exit_code == ExitCode.INTEGRITY:
                raise
            failures[resolved.site] = exc
            continue
        if local is not None:
            # Hold a successful client through cancellation of its peers.
            # The caller closes it if reconciliation aborts selection.
            cleanup.enter_context(local.owner.pop_all())
        replies[resolved.site] = _ProbeReply(resolved, local, user, rtt)
    for resolved, _ in pending.values():
        failures[resolved.site] = RelayError(6, "Probe timed out")
    return replies, failures


def _probe_connections(config, candidates, budget, cleanup):
    """Promote clients only after every worker's terminal status is checked."""
    sites = None
    try:
        with ExitStack() as waiting:
            replies, failures = _collect_probes(
                config, candidates, budget, waiting, cleanup
            )
            # Authentication results remain useful even when reaping fails.
            sites = _probe_diagnostics(config, candidates, replies, failures)
    except RelayError as error:
        if sites is not None:
            error.data = dict(error.data or {}, sites=sites, network=config.network)
        raise
    healthy = {}
    for site, reply in replies.items():
        h = _promote_probe(reply.resolved, reply.local, budget, cleanup)
        h.user, h.rtt_s = reply.user, reply.rtt_s
        healthy[site] = h
    return healthy, sites


def _probe_diagnostics(config, candidates, healthy, failures):
    sites = {}
    for site in candidates:
        ok = site in healthy
        info = sites[site] = {
            "endpoint": SITES[site],
            "ok": ok,
            "authenticated": ok,
            "token_source": getattr(config.sites.get(site), "source", None),
            "rtt_ms": None,
        }
        if ok:
            h = healthy[site]
            info.update(username=h.user, rtt_ms=round(h.rtt_s * 1000, 2))
        else:
            failure = failures[site]
            info["error"] = error_details(failure)
            if failure.unresolved_cleanup:
                info["unresolved_cleanup"] = True
                data = failure.data or {}
                info.update({key: data[key] for key in TEARDOWN_KEYS & data.keys()})
    if not healthy:
        # Safety failures take priority. A transient failure on either site
        # makes a later retry useful even when the other rejected its token.
        codes = {e.exit_code for e in failures.values()}
        code = next(
            (n for n in (8, 6, 4) if n in codes), failures[candidates[0]].exit_code
        )
        message = (
            str(failures[candidates[0]]) if len(candidates) == 1 else "No healthy site"
        )
        data = {"sites": sites, "network": config.network}
        error = RelayError(code, message, data=data)
        for info in sites.values():
            if close := info.get("close_errors"):
                data.setdefault("close_errors", []).extend(close)
            if info.get("unreaped"):
                data["unreaped"] = True
            if "cleanup_error" in info:
                for details in info.get("cleanup_errors", [info["cleanup_error"]]):
                    record_cleanup(error, details)
        raise error
    return sites


def probe_ranked(config, candidates, timeout) -> tuple[list[Hub], dict]:
    """Return every authenticated hub in preference order, owned by the caller."""
    candidates = list(dict.fromkeys(candidates))
    require(candidates, "No eligible sites", 3)
    with ExitStack() as cleanup:
        healthy, sites = _probe_connections(
            config, candidates, min(5.0, timeout), cleanup
        )
        first, reason = _recommend(healthy, len(candidates))
        ranked = [healthy.pop(first), *healthy.values()]
        for hub in ranked:
            hub.set_timeout(timeout)
        cleanup.pop_all()
    return ranked, {"selection_reason": reason, "sites": sites}


def probe_sites(config, candidates, timeout):
    ranked, diagnostics = probe_ranked(config, candidates, timeout)
    with ExitStack() as selected:
        selected.enter_context(managed_hub(ranked[0]))
        with ExitStack() as others:
            for hub in ranked[1:]:
                others.enter_context(managed_hub(hub))
            if config.endpoint in SITES:
                diagnostics["selection_reason"] = "explicit"
        selected.pop_all()
    return ranked[0], diagnostics
