"""Local routing and bounded parallel authentication of eligible sites."""

import multiprocessing
import os
import threading
import time
from contextlib import ExitStack, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass, replace
from multiprocessing.connection import wait as wait_probes

from .config import SITES, new_id
from .errors import RelayError, classify_error, error_details, require
from .hub import Hub, _authenticate_hub, connect, managed_hub
from .manifest import MirrorReceipt, Receipt, read_receipt_entries
from .network import network_isolation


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


def _isolated_probe(resolved, budget):
    # A DNS lookup can outlive both the socket timeout and Session.close().
    # Spawn passes only this site's profile through a private pipe.
    with (
        open(os.devnull, "w") as sink,
        redirect_stdout(sink),
        redirect_stderr(sink),
        network_isolation(resolved.network),
        managed_hub(connect(resolved, budget, probe=True)) as h,
    ):
        return h.user, h.rtt_s


def _probe_worker(sender, resolved, budget, hub=None):
    with sender:
        try:
            if hub is None:
                user, rtt = _isolated_probe(resolved, budget)
            else:
                _authenticate_hub(hub, probe=True)
                user, rtt = hub.user, hub.rtt_s
            result = 0, user, rtt
        except KeyboardInterrupt:
            result = None, None, None
        except Exception as exc:  # noqa: BLE001 - only send classified SDK errors
            error = classify_error(exc)
            result = int(error.exit_code), str(error), None
        with suppress(OSError):  # The deadline may already have closed the receiver.
            sender.send(result)


def _reap_probe(process):
    if process.pid is not None:
        if process.is_alive():
            with suppress(OSError):
                process.kill()
        process.join(0.2)
        require(not process.is_alive(), "Cannot stop site probe")
    process.close()


def _start_probe(resolved, budget, waiting, threads):
    owner = waiting.enter_context(ExitStack())
    h = owner.enter_context(managed_hub(Hub(resolved, budget)))
    receiver, sender = multiprocessing.Pipe(duplex=False)
    waiting.enter_context(receiver)
    args = sender, resolved, budget
    if h.worker and type(h.api).__module__ == "modelscope_hub.api":
        with sender:
            process = multiprocessing.get_context("spawn").Process(
                target=_probe_worker, args=args
            )
            waiting.callback(_reap_probe, process)
            process.start()
    else:
        # Injected clients have process-local state. The caller owns the Hub
        # before whoami starts, so closing it can interrupt a blocked call.
        worker = threading.Thread(
            target=_probe_worker, args=(*args, h), daemon=True, name=f"whoami-{h.site}"
        )
        try:
            worker.start()
        except (Exception, KeyboardInterrupt):
            sender.close()
            raise
        threads.append(worker)
    return receiver, h, owner


def _join_probes(threads):
    # Run after closing every cancelled client. Bound even an injected SDK
    # that ignores close(), without another per-site authentication timeout.
    until = time.monotonic() + 0.05
    for worker in threads:
        worker.join(max(0, until - time.monotonic()))


def _probe_connections(config, candidates, budget, cleanup):
    """Use one deadline. Promote ownership only for successful probes."""
    deadline = time.monotonic() + budget
    pending, healthy, failures = {}, {}, {}
    threads = []
    with ExitStack() as waiting:
        waiting.callback(_join_probes, threads)
        for site in candidates:
            try:
                reader, h, owner = _start_probe(
                    config.resolve(site), budget, waiting, threads
                )
                pending[reader] = h, owner
            except Exception as exc:  # noqa: BLE001 - a peer may still be usable
                failures[site] = classify_error(exc)
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # Short waits let Windows deliver KeyboardInterrupt promptly.
            for reader in wait_probes(pending, min(0.1, remaining)):
                if time.monotonic() > deadline:
                    break
                h, owner = pending.pop(reader)
                try:
                    code, value, rtt = reader.recv()
                except (OSError, EOFError):
                    code, value, rtt = 6, "Probe connection lost", None
                if code is None:
                    raise KeyboardInterrupt
                if code:
                    failures[h.site] = RelayError(code, value)
                else:
                    h.user, h.rtt_s = value, rtt
                    healthy[h.site] = h
                    cleanup.enter_context(owner.pop_all())
        for h, _ in pending.values():
            failures[h.site] = RelayError(6, "Probe timed out")
        sites = _probe_diagnostics(config, candidates, healthy, failures)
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
            info["error"] = error_details(failures[site])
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
        raise RelayError(
            code, message, data={"sites": sites, "network": config.network}
        )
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
