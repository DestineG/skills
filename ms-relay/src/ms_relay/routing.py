"""Local transfer identity first. Only a new push or doctor may race sites."""

import queue
import threading
import time

from .config import SITES, new_id
from .errors import RelayError, classify_error, error_details, require
from .hub import connect
from .manifest import read_locator


def prepare_routes(a, config, redactor):
    """Return candidate sites without opening an SDK client."""
    dual = config.endpoint == "auto" and len(config.sites) > 1
    path = getattr(a, "from_receipt", None) or getattr(a, "resume_from", None)
    a.locator = None
    if path is not None:
        loc, r = read_locator(path, resume=a.cmd == "push", legacy=a.cmd == "pull")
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


def probe_sites(config, candidates, timeout):
    """One deadline across all whoami calls. Never join a blocked resolver."""
    budget = min(5.0, timeout)
    results = queue.Queue()
    deadline = time.monotonic() + budget

    def probe(profile):
        try:
            hub = connect(profile, budget, probe=True)
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - report each SDK failure in the caller
            results.put((profile.site, None, exc, time.monotonic()))
        else:
            results.put((profile.site, hub, None, time.monotonic()))

    pending = set()
    healthy, failures = {}, {}
    for site in candidates:
        try:
            profile = config.resolve(site)
        except RelayError as exc:
            failures[site] = exc
            continue
        # A ThreadPoolExecutor unconditionally waits for hung workers at exit.
        pending.add(site)
        threading.Thread(
            target=probe, args=(profile,), daemon=True, name=f"whoami-{site}"
        ).start()
    while pending:
        try:
            # Short waits also let Windows deliver KeyboardInterrupt promptly.
            site, hub, exc, finished = results.get(
                timeout=min(0.1, max(0, deadline - time.monotonic()))
            )
        except queue.Empty:
            if time.monotonic() >= deadline:
                break
            continue
        if isinstance(exc, KeyboardInterrupt):
            raise exc
        if finished > deadline:
            continue
        pending.remove(site)
        if exc is None:
            healthy[site] = hub
        else:
            failures[site] = classify_error(exc)
    for site in pending:
        failures[site] = RelayError(6, "Probe timed out")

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
    site, reason = _recommend(healthy, len(candidates))
    hub = healthy[site]
    hub.set_timeout(timeout)
    return hub, {
        "selection_reason": "explicit" if config.endpoint in SITES else reason,
        "sites": sites,
    }
