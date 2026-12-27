"""Single parser for both installations."""

import argparse
import json
import logging
import os
import sys
import time
import traceback
from contextlib import contextmanager, redirect_stderr, redirect_stdout

from .config import SITES, Config, parse_size, validate_transfer_id
from .errors import (
    RelayError,
    SecretRedactor,
    classify_error,
    error_details,
    make_error_payload,
    make_success_payload,
    require,
)
from .hub import connect
from .manifest import read_locator, repo_name
from .mirror import clean_mirror, pull_mirror, replicate, status_mirror
from .network import network_isolation
from .recipes import recipe
from .routing import mirror_scope, prepare_routes, probe_sites, replication_source
from .transfer import preflight, push_location, run

COMMANDS = ("doctor", "push", "replicate", "pull", "status", "ls", "clean", "recipe")


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise RelayError(2, "Invalid arguments. See --help")


def parser():
    common = Parser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true")
    common.add_argument("-v", "--verbose", action="store_true")
    for name in ("token-file", "token-file-cn", "token-file-ai", "config"):
        common.add_argument("--" + name)
    common.add_argument("--endpoint", choices=["auto", "cn", "ai"])
    common.add_argument("--network", choices=["direct", "env"])
    common.add_argument("--timeout", type=float)
    top = Parser(
        prog="ms-relay",
        description="Verified ModelScope dataset relay",
        parents=[common],
    )
    sub = top.add_subparsers(dest="cmd", required=True)
    for cmd in COMMANDS:
        descriptions = {
            "doctor": "Check credentials, endpoint and proxy isolation (read only)",
            "push": "Upload a file or directory with resumable checkpoints",
            "replicate": "Copy a verified transfer to the other site",
            "pull": "Verify and restore a relay to DEST",
            "status": "Compare a manifest with the repository file tree",
            "ls": "List relay manifests in a shared dataset",
            "clean": "Preview exact deletions (requires --yes to execute)",
            "recipe": "Generate an ml-orch-v2 task or workflow offline",
        }
        p = sub.add_parser(
            cmd, parents=[common], help=descriptions[cmd], description=descriptions[cmd]
        )
        _transfer_options(cmd, p)
        _command_options(cmd, p.add_argument)
    return top


def _transfer_options(cmd, p):
    add = p.add_argument
    if cmd in ("push", "recipe", "replicate", "ls"):
        group = p.add_mutually_exclusive_group()
        group.add_argument("--repo")
        if cmd != "ls":
            group.add_argument("--namespace")
        else:
            add(
                "--all-sites",
                action="store_true",
                help="Group listings by configured site",
            )
    if cmd not in ("ls", "doctor"):
        add(
            "--transfer-id",
            type=lambda value, legacy=cmd == "pull": validate_transfer_id(
                value, legacy=legacy
            ),
        )
    if cmd in ("push", "recipe"):
        add("--mode", choices=["auto", "raw", "pack"], default="auto")
        add("--compress", choices=["none", "gzip", "zstd"], default="none")
        add("--part-size", default="2GiB")
        add(
            "--consume",
            action="store_true",
            help="Delete source files only after verified remote commits",
        )
    if cmd in ("push", "pull", "replicate"):
        add("--tmp-dir")
    if cmd in ("push", "pull", "replicate", "status", "ls", "clean"):
        add("--retries", type=int, default=3, choices=range(11))
    if cmd in ("pull", "recipe", "replicate"):
        add(
            "--workers",
            type=int,
            choices=range(1, 17),
            default={"pull": 4, "replicate": 1}.get(cmd),
            help="Parallel range streams per part (default 1)"
            if cmd == "replicate"
            else "Concurrent shard downloads for pull (default 4)",
        )
        add(
            "--stall-timeout",
            type=float,
            default=None if cmd == "recipe" else 180.0,
            help="Retry a shard after N seconds without growth in payload bytes "
            "(default 180). Verification time is also bounded.",
        )
    if cmd in ("pull", "recipe"):
        add(
            "--merge",
            action="store_true",
            help="Allow unrelated files in the pull destination. "
            "Conflicting files still require --overwrite."
            if cmd == "pull"
            else "Allow unrelated files in the pull destination and reject conflicts.",
        )
    if cmd in ("push", "replicate", "clean"):
        add("--dry-run", action="store_true")
    if cmd in ("pull", "status", "clean"):
        add("target", nargs="?", help="owner/ms-relay-ID or owner/repo:ID")
        add("--from-receipt")
    if cmd in ("pull", "clean"):
        add(
            "--site",
            choices=["cn", "ai", "all"],
            help="Sites to clean for a v2 receipt",
        )
        for flag in ("yes", "files-only", "strict-delete"):
            add("--" + flag, action="store_true")


def _command_options(cmd, add):
    if cmd == "replicate":
        add("--from-receipt", required=True)
        add("--to", choices=["cn", "ai"], required=True)
        add("--receipt-out")
        add("--visibility", choices=["private", "public"])
    elif cmd == "push":
        add("src")
        add("--visibility", choices=["private", "public"], default="private")
        add(
            "--resume",
            action=argparse.BooleanOptionalAction,
            help="Require the original manifest. --no-resume requires a new transfer.",
        )
        add(
            "--resume-from",
            metavar="PATH",
            help="Pin a v1 receipt or in-progress locator",
        )
        add("--receipt-out")
        add("--note")
    elif cmd == "pull":
        add("dest")
        add(
            "--require-persistent-dest",
            action="store_true",
            help="Require a host-native absolute DEST outside the task sandbox",
        )
        for flag in (
            "overwrite",
            "keep-staging",
            "allow-incomplete",
            "clean",
        ):
            add("--" + flag, action="store_true")
    elif cmd == "clean":
        add(
            "--force-no-manifest",
            action="store_true",
            help="Only numeric orphan parts, requires explicit site and --yes",
        )
    if cmd == "recipe":
        _recipe_options(add)


def _recipe_options(add):
    add(
        "kind",
        choices=[
            "drive-to-ms",
            "preprocess-to-ms",
            "ms-to-drive",
            "colab-to-remote",
        ],
    )
    for flag in ("token-uri", "token-uri-cn", "token-uri-ai"):
        add("--" + flag)
    add("--code-uri", default="store://data/code/ms_relay_standalone.py")
    add("--input-root", action="append", default=[])
    for name in ("prep-cmd", "pull-dest", "out"):
        add("--" + name)
    add("--output-archive", default="payload.tar")
    add("--python", metavar="EXE", help="Node interpreter (default: python3)")
    add("--push-needs", default="CPU")
    add("--pull-needs", help="Required for colab-to-remote")
    for k, v in (("duration-s", 3600), ("disk-gb", 60), ("ram-gb", 12)):
        add("--" + k, type=int, default=v)
    add("--ensure-modelscope", action="store_true")


def arguments(argv):
    ns = argparse.Namespace(
        token_file=None,
        token_file_cn=None,
        token_file_ai=None,
        config=None,
        endpoint=None,
        network=None,
        timeout=60,
        verbose=False,
        json=False,
    )
    a = parser().parse_args(argv, namespace=ns)
    # argparse silently discards earlier values, even across a subcommand.
    # That could lose a credential path or rebind a generic token.
    supplied = set()
    for arg in argv:
        if arg == "--":
            break
        key = arg.partition("=")[0]
        if key in (
            "--token-file",
            "--token-file-cn",
            "--token-file-ai",
            "--config",
            "--endpoint",
            "--site",
        ):
            require(key not in supplied, f"Specify {key} only once", 2)
            supplied.add(key)
    require(0 < a.timeout < float("inf"), "Invalid timeout", 2)
    require(
        "" not in (a.token_file, a.token_file_cn, a.token_file_ai, a.config),
        "Empty credential or configuration path",
        2,
    )
    if a.cmd == "replicate":
        require(a.endpoint is None, "Use --to instead of --endpoint", 2)
        require(a.receipt_out != "", "Empty receipt path", 2)
    if getattr(a, "from_receipt", None) is not None:
        require(a.from_receipt, "Empty receipt path", 2)
        require(not getattr(a, "target", None), "TARGET conflicts with receipt", 2)
    if getattr(a, "stall_timeout", None) is not None:
        require(0 < a.stall_timeout < float("inf"), "Invalid stall timeout", 2)
    if a.cmd == "pull" and a.clean:
        require(
            a.yes and not a.allow_incomplete, "Clean requires --yes and complete pull"
        )
    if a.cmd in ("push", "recipe"):
        require(a.mode != "raw" or a.compress == "none", "Cannot compress raw mode", 2)
        parse_size(a.part_size)
    if a.cmd == "push":
        a.part_size = parse_size(a.part_size)
        require(a.resume_from != "" and a.receipt_out != "", "Empty receipt path", 2)
        a.transfer_id_explicit = a.transfer_id is not None
        a.strict_resume = a.resume is True or bool(a.resume_from)
        a.resume = a.resume is not False
    return a


def _local_receipt(a):
    """Resolve and validate the entire local request before opening credential files."""
    path = getattr(a, "from_receipt", None) or getattr(a, "resume_from", None)
    a.locator = (
        read_locator(path, resume=a.cmd == "push", legacy=a.cmd == "pull")
        if path
        else None
    )
    mirror = a.locator[1] if a.locator and a.locator[0] is None else None
    if a.cmd == "replicate":
        replication_source(a)
    elif mirror:
        mirror_scope(a, mirror)
    else:
        require(not getattr(a, "site", None), "--site requires a v2 clean operation", 2)
        if a.cmd == "clean" and a.force_no_manifest:
            require(
                a.endpoint in SITES and a.yes, "Explicit endpoint and --yes required"
            )
    return mirror


@contextmanager
def redact_logs(redactor):
    # Existing handlers can retain the original stderr across invocations.
    original = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = original(*args, **kwargs)
        record.msg = redactor.scrub(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = redactor.scrub(
                logging.Formatter().formatException(record.exc_info)
            )
        return record

    logging.setLogRecordFactory(factory)
    try:
        yield
    finally:
        logging.setLogRecordFactory(original)


class Diagnostics:
    def __init__(self, stream, redactor):
        self.stream, self.redactor = stream, redactor

    def write(self, text):
        return self.stream.write(self.redactor.scrub(text))

    def flush(self):
        self.stream.flush()

    def __getattr__(self, key):
        return getattr(self.stream, key)


def push_recovery(a, c, site, hub):
    tid = getattr(a, "transfer_id", None) if c else None
    result = {
        "transfer_id": tid,
        "repo_id": None,
        "site": site,
        "endpoint": SITES.get(site),
        "resume_hint": "Check the original site and repository before retrying.",
    }
    if not tid or site not in SITES:
        return result
    hint = f"--endpoint {site} --resume --transfer-id {tid}"
    default = getattr(c.sites.get(site), "default_repo", None)
    if a.locator or a.namespace or a.repo or default or hub:
        try:
            loc = push_location(a, site, default, getattr(hub, "user", None))
        except RelayError:
            return result
        result.update(loc)
        repo = loc["repo_id"]
        if loc["repo_mode"] == "shared":
            hint += f" --repo {repo}"
        else:
            hint += f" --namespace {repo.split('/')[0]}"
    target = result["repo_id"] or "the original repository"
    result["resume_hint"] = (
        f"Check {target} for the original manifest. If present, repeat push "
        f"with the same source and options plus {hint}"
    )
    return result


def list_sites(a, c, sites, redactor):
    profiles = [c.resolve(site) for site in sites]
    for profile in profiles:
        repo = a.repo or profile.default_repo
        require(repo, f"Specify --repo or sites.{profile.site}.default_repo", 2)
        redactor.check(repo_name(repo))
    groups = {}
    failure = None
    for profile in profiles:
        try:
            h = connect(profile, a.timeout)
            groups[profile.site] = run(a, h, profile, redactor)
        except Exception as exc:
            if not a.all_sites:
                raise
            error = classify_error(exc)
            failure = failure or error
            groups[profile.site] = {"site": profile.site, "error": error_details(error)}
    if failure:
        raise RelayError(
            failure.exit_code, "Some sites could not be listed", data={"sites": groups}
        )
    return {"sites": groups} if a.all_sites else groups[sites[0]]


class _CommandRun:
    """Keep the selected v1 site available for push recovery on interruption."""

    def __init__(self):
        self.hub = self.site = None
        self.diagnostics = {}

    def execute(self, a, c, redactor, mirror):
        if a.cmd == "recipe":
            return recipe(a, c, redactor)
        if a.cmd == "replicate" or mirror:
            with network_isolation(c.network):
                if a.cmd == "replicate":
                    return replicate(a, c, redactor)
                handlers = {
                    "pull": pull_mirror,
                    "clean": clean_mirror,
                    "status": status_mirror,
                }
                return handlers[a.cmd](a, c, redactor, mirror)

        candidates = prepare_routes(a, c, redactor)
        if len(candidates) == 1:
            self.site = candidates[0]
        with network_isolation(c.network):
            local = preflight(a, c, redactor)
            if a.cmd == "ls":
                return list_sites(a, c, candidates, redactor)
            self.hub, self.diagnostics = _select_hub(a, c, candidates)
            self.site = self.hub.site
            data = run(a, self.hub, c.resolve(self.site), redactor, local)
            data.update(self.diagnostics)
            return data


def _select_hub(a, c, candidates):
    if a.cmd == "doctor" or len(candidates) > 1:
        return probe_sites(c, candidates, a.timeout)
    return connect(c.resolve(candidates[0]), a.timeout), {}


def _emit(payload, machine, code, cmd, render, redactor):
    def safe(obj):
        if isinstance(obj, str):
            return redactor.scrub(obj)
        if isinstance(obj, list):
            return [safe(v) for v in obj]
        if isinstance(obj, dict):
            return {redactor.scrub(k): safe(v) for k, v in obj.items()}
        return obj

    clean = safe(payload)
    if machine:
        print(json.dumps(clean, separators=(",", ":")))
    elif code:
        print(clean["error"]["class"], clean["error"]["message"], file=sys.stderr)
        if "data" in clean:
            print(json.dumps(clean["data"]), file=sys.stderr)
    elif render and cmd != "recipe":
        render(clean["data"])
    else:
        print(json.dumps(clean["data"], indent=2))


def main(argv=None, render=None):
    argv = sys.argv[1:] if argv is None else argv
    start = time.monotonic()
    cmd = next((v for v in argv if v in COMMANDS), "")
    machine = "--json" in argv
    verbose = "--verbose" in argv or "-v" in argv
    a = c = None
    command = _CommandRun()
    redactor = SecretRedactor()
    code = 0
    try:
        a = arguments(argv)
        machine, verbose = a.json, a.verbose
        cmd = a.cmd
        mirror = _local_receipt(a)
        redactor = SecretRedactor(
            os.getenv("MODELSCOPE_API_TOKEN" + suffix, "").strip()
            for suffix in ("", "_CN", "_AI")
        )
        c = Config.load(a)
        redactor = SecretRedactor(c.secret_values)
        diag = Diagnostics(sys.stderr, redactor)
        with redirect_stdout(diag), redirect_stderr(diag), redact_logs(redactor):
            data = command.execute(a, c, redactor, mirror)
        payload = make_success_payload(cmd, data, time.monotonic() - start)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - always emit recovery data
        error = classify_error(exc)
        if verbose:
            print(
                redactor.scrub("".join(traceback.format_tb(exc.__traceback__))),
                file=sys.stderr,
            )
        payload = make_error_payload(cmd, error)
        if cmd == "push":
            extra = payload.setdefault("data", {})
            extra.update(command.diagnostics)
            extra.update(push_recovery(a, c, command.site, command.hub))
        code = error.exit_code

    _emit(payload, machine, code, cmd, render, redactor)
    return int(code)
