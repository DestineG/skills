"""Local routing and bounded parallel authentication of eligible sites."""

import threading
import time
from contextlib import ExitStack

from .config import SITES, new_id
from .errors import RelayError, classify_error, error_details, require
from .hub import Hub, connect
from .manifest import read_locator, validate_receipt


def replication_source(a):
    loc, receipt = getattr(a, "locator", None) or read_locator(a.from_receipt)
    mirror = receipt if loc is None else None
    entries = mirror["endpoints"] if mirror else {loc["site"]: receipt}
    require(a.to not in entries, "Target site already in receipt", 2)
    if mirror:
        loc, receipt = validate_receipt(next(iter(entries.values())))
    return loc, receipt, mirror


def mirror_scope(a, r2):
    """Only explicit CLI selectors authorize a mirror deletion."""
    site = getattr(a, "site", None)
    cleaning = a.cmd == "clean" or (a.cmd == "pull" and a.clean)
    require(not site or cleaning, "--site requires a v2 clean operation", 2)
    require(not site or a.endpoint is None, "--site conflicts with --endpoint", 2)
    require(
        not getattr(a, "force_no_manifest", False),
        "--force-no-manifest cannot use a v2 receipt",
        2,
    )
    selected = site or a.endpoint
    entries = r2["endpoints"]
    if selected in SITES:
        require(selected in entries, "Site absent from mirror receipt")
    if cleaning and a.yes and not getattr(a, "dry_run", False):
        require(
            site or (a.cmd == "clean" and a.endpoint in SITES),
            "Choose --site cn|ai|all for mirror cleanup",
            2,
        )
    sites = [selected] if selected in SITES else [s for s in SITES if s in entries]
    if a.transfer_id:
        require(
            all(entries[s]["transfer_id"] == a.transfer_id for s in sites),
            "Conflicting ID",
        )
    return sites


def prepare_routes(a, config, redactor):
    """Return candidate sites without opening an SDK client."""
    dual = config.endpoint == "auto" and len(config.sites) > 1
    path = getattr(a, "from_receipt", None) or getattr(a, "resume_from", None)
    a.locator = getattr(a, "locator", None)
    if path is not None:
        loc, r = a.locator or read_locator(
            path, resume=a.cmd == "push", legacy=a.cmd == "pull"
        )
        require(loc is not None, "Expected a single-site receipt")
        redactor.check(loc)
        require(
            a.endpoint not in SITES or a.endpoint == loc["site"],
            "--endpoint conflicts with receipt site",
        )
        require(
            not a.transfer_id or a.transfer_id == loc["transfer_id"], "Conflicting ID"
        )
        if a.cmd == "push":
            require(a.resume, "--no-resume conflicts with --resume-from", 2)
            require(
                not a.repo
                or (loc["repo_mode"] == "shared" and a.repo == loc["repo_id"]),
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
        a.locator = loc, r
        a.transfer_id = loc["transfer_id"]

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


def _probe_connections(config, candidates, budget, cleanup):
    """One deadline across all whoami calls. Never join a blocked resolver."""
    deadline = time.monotonic() + budget
    ready = threading.Condition()
    pending = set(candidates)
    results = {}

    def probe(site):
        try:
            result = connect(config.resolve(site), budget, probe=True)
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - report each SDK failure in the caller
            result = exc
        with ready:
            if site in pending and time.monotonic() <= deadline:
                if not isinstance(result, BaseException):
                    cleanup.callback(result.close)
                results[site] = result
                pending.remove(site)
                ready.notify()
                return
        # The caller has stopped waiting. This worker still owns the session.
        if not isinstance(result, BaseException):
            result.close()

    try:
        # A ThreadPoolExecutor unconditionally waits for hung workers at exit.
        for site in candidates:
            threading.Thread(
                target=probe, args=(site,), daemon=True, name=f"whoami-{site}"
            ).start()
        with ready:
            while pending and not any(
                isinstance(r, KeyboardInterrupt) for r in results.values()
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                # Short waits let Windows deliver KeyboardInterrupt promptly.
                ready.wait(min(0.1, remaining))
    finally:
        with ready:
            pending.clear()

    healthy, failures = {}, {}
    for site in candidates:
        result = results.get(site)
        if isinstance(result, KeyboardInterrupt):
            raise result
        if result is None:
            failures[site] = RelayError(6, "Probe timed out")
        elif isinstance(result, Exception):
            failures[site] = classify_error(result)
        else:
            healthy[site] = result
    return healthy, failures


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
        healthy, failures = _probe_connections(
            config, candidates, min(5.0, timeout), cleanup
        )
        sites = _probe_diagnostics(config, candidates, healthy, failures)
        first, reason = _recommend(healthy, len(candidates))
        ranked = [healthy.pop(first), *healthy.values()]
        for hub in ranked:
            hub.set_timeout(timeout)
        cleanup.pop_all()
    return ranked, {"selection_reason": reason, "sites": sites}


def probe_sites(config, candidates, timeout):
    ranked, diagnostics = probe_ranked(config, candidates, timeout)
    if config.endpoint in SITES:
        diagnostics["selection_reason"] = "explicit"
    for hub in ranked[1:]:
        hub.close()
    return ranked[0], diagnostics
