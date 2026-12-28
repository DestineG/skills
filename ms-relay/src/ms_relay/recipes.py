"""Generate ml-orch-v2 argv templates without materializing any credential."""

import re
import shlex
from pathlib import PurePosixPath, PureWindowsPath

from .config import new_id, parse_size
from .errors import require
from .guardrails import checked, safe_name
from .manifest import repo_name
from .transfer import write_json

RECEIPT = "relay_receipt.json"
ARCHIVER = """import sys,subprocess,tarfile
code = subprocess.run([sys.executable,*sys.argv[3:]]).returncode
if code:
    sys.exit(code)
def payload_only(info):
    if info.name != './.ms-relay-staging':
        return info
with tarfile.open(sys.argv[1],'w') as archive:
    archive.add('../work/payload',arcname='.',filter=payload_only)
"""
COLLECT = """import os,sys,subprocess,shutil,stat
from pathlib import Path
payload = Path('../work/payload')
payload.mkdir()
for name in sys.argv[2:2+int(sys.argv[1])]:
    src = Path('../inputs') / name
    if src.is_symlink():
        raise ValueError('linked input')
    shutil.copytree(src,payload/name,symlinks=True)
for directory, dirs, files in os.walk(payload):
    for path in [Path(directory), *(Path(directory)/n for n in dirs+files)]:
        mode = path.lstat().st_mode
        if stat.S_ISREG(mode) or stat.S_ISDIR(mode):
            path.chmod(mode | 0o600 | (0o100 if stat.S_ISDIR(mode) or mode & 0o111 else 0))
sys.exit(subprocess.run([sys.executable,*sys.argv[3+int(sys.argv[1]):]]).returncode)
"""


def basename(uri):
    require(
        uri.startswith("store://") and "/" in uri[8:] and not re.search(r"[@%#?]", uri),
        "Expected store:// URI",
    )
    return safe_name(uri[8:]).split("/")[-1]


def recipe(a, c, redactor):
    require(
        a.endpoint in ("cn", "ai"),
        "Offline recipes require --endpoint cn or --endpoint ai. Cannot probe auto",
        2,
    )
    token_uri = getattr(a, f"token_uri_{a.endpoint}") or a.token_uri
    require(token_uri, f"Provide --token-uri-{a.endpoint} or --token-uri", 2)
    other = a.token_uri_ai if a.endpoint == "cn" else a.token_uri_cn
    require(
        not other or token_uri.casefold() != other.casefold(),
        "Use different token URIs for cn and ai",
    )
    token = basename(token_uri)
    code = basename(a.code_uri)
    roots = [basename(uri) for uri in a.input_root]
    names = [token, RECEIPT, *roots]
    require(
        len({n.casefold() for n in names}) == len(names),
        "Ambiguous sandbox basenames",
    )
    for credential in (a.token_uri, a.token_uri_cn, a.token_uri_ai):
        if credential:
            basename(credential)
            require(
                credential.casefold() != a.code_uri.casefold()
                and not any(
                    (credential.casefold() + "/").startswith(uri.casefold() + "/")
                    for uri in a.input_root
                ),
                "Credential overlaps code or data tree",
            )
    if a.repo:
        repo_name(a.repo)
    if a.namespace:
        repo_name(a.namespace + "/relay")
    if a.prep_cmd:
        require(
            a.kind in ("preprocess-to-ms", "colab-to-remote"),
            "Use preprocessing recipe",
            2,
        )
        flattened = re.sub(r"""['"\\]""", "", a.prep_cmd)
        require(
            not re.search(r"(?i)(?<!\w)" + re.escape(token) + r"(?!\w)", flattened)
            and not re.search(
                r"(?i)(?<![a-z0-9])(?:token|secret|password|authorization)(?![a-z0-9])|\$\{?ML_INPUT_DIR\b"
                r"|\.\./+inputs\b(?!/[a-z0-9_-])|\.\./+inputs/\S*/\.\.(?:/|\s|$)",
                flattened,
            ),
            "Unsafe preprocessing command",
        )
    require(
        min(a.disk_gb, a.ram_gb, a.duration_s) > 0, "Expected positive resources", 2
    )
    common = [
        "--token-file",
        "../inputs/" + token,
        "--endpoint",
        c.endpoint,
        "--network",
        c.network,
    ]
    pull_options = []
    if a.workers is not None:
        pull_options += ["--workers", str(a.workers)]
    if a.stall_timeout is not None:
        pull_options += ["--stall-timeout", str(a.stall_timeout)]
    if a.merge:
        pull_options.append("--merge")
    require(
        not pull_options or a.kind in ("ms-to-drive", "colab-to-remote"),
        "Download options require a recipe with a pull step",
        2,
    )
    python = a.python or "python3"
    script = [python, "../code/" + code]

    def node(argv, outputs, push=False):
        steps = []
        if a.ensure_modelscope:
            steps.append(
                "\"$PY\" -m pip install 'modelscope>=1.40.3' 'modelscope-hub>=0.7.3'"
            )
        if push and a.prep_cmd:
            steps.append("(" + a.prep_cmd + ")")
        if steps:
            select = (
                "PY=" + shlex.quote(python)
                if a.python
                else "PY=$(command -v python3 || command -v python)"
            )
            argv = [
                "sh",
                "-c",
                " && ".join([select, *steps, 'exec "$PY" ' + shlex.join(argv[1:])]),
            ]
        prefs = (
            a.push_needs
            if push
            else (a.pull_needs if a.pull_needs is not None else "CPU")
        ).split(",")
        require(all(v.strip() for v in prefs), "Empty preferences", 2)
        return {
            "command": argv,
            "code": a.code_uri,
            "inputs": [token_uri],
            "input_roots": a.input_root if push else [],
            "required_outputs": outputs,
            "env": {},
            "input_cache": "off",
            "duration_s": a.duration_s,
            "needs": {
                "preferences": [v.strip() for v in prefs],
                "disk_gb": a.disk_gb,
                "ram_gb": a.ram_gb,
            },
        }

    if a.kind == "ms-to-drive":
        require(
            a.transfer_id and (a.repo or a.namespace),
            "Provide transfer ID and repository or namespace",
            2,
        )
        require(
            not a.consume and not a.prep_cmd and not roots, "Unexpected push options", 2
        )
        require("/" not in safe_name(a.output_archive), "Archive must be a basename")
        target = (
            f"{a.repo}:{a.transfer_id}"
            if a.repo
            else f"{a.namespace}/ms-relay-{a.transfer_id}"
        )
        argv = script + ["pull", target, "../work/payload", *common, *pull_options]
        result = node(
            [python, "-c", ARCHIVER, "../out/" + a.output_archive, *argv],
            [a.output_archive],
        )
    else:
        require(
            a.kind != "preprocess-to-ms" or a.prep_cmd,
            "--prep-cmd must produce ../work/payload",
            2,
        )
        require(
            a.kind != "drive-to-ms" or not a.prep_cmd,
            "Use preprocess-to-ms for preparation",
            2,
        )
        require(roots or a.prep_cmd, "Provide --input-root or preprocessing", 2)
        work = bool(a.prep_cmd or len(roots) > 1)
        require(not a.consume or work, "Cannot consume read-only inputs")
        src = "../work/payload" if work else "../inputs/" + roots[0]
        parse_size(a.part_size)
        argv = script + [
            "push",
            src,
            *common,
            "--receipt-out",
            "../out/" + RECEIPT,
            "--transfer-id",
            a.transfer_id or new_id(),
            "--mode",
            a.mode,
            "--compress",
            a.compress,
            "--part-size",
            a.part_size,
        ]
        if a.consume:
            argv.append("--consume")
        if a.repo:
            argv += ["--repo", a.repo]
        if a.namespace:
            argv += ["--namespace", a.namespace]
        if len(roots) > 1 and not a.prep_cmd:
            argv = [python, "-c", COLLECT, str(len(roots)), *roots, *argv]
        result = node(argv, [RECEIPT], True)
        if a.kind == "colab-to-remote":
            dest = a.pull_dest or ""
            path = (
                PureWindowsPath(dest)
                if PureWindowsPath(dest).drive
                else PurePosixPath(dest)
            )
            require(
                path.is_absolute()
                and len(path.parts) > 1
                and ".." not in path.parts
                and path.parts[1].lower() not in {"tmp", "temp"},
                "Explicit persistent --pull-dest required",
            )
            require(a.pull_needs, "Specify --pull-needs for the receiving host", 2)
            remote = node(
                script
                + [
                    "pull",
                    dest,
                    "--require-persistent-dest",
                    "--from-receipt",
                    "../inputs/" + RECEIPT,
                    *common,
                    *pull_options,
                ],
                [],
            )
            remote.update(
                deps=["push_colab"], inputs=["@push_colab/" + RECEIPT, token_uri]
            )
            result = {"push_colab": result, "pull_remote": remote}
    redactor.check(result)
    if a.out:
        dest = checked(a.out)
        require(
            dest not in {p.resolve() for p in c.credential_paths},
            "Recipe would overwrite a protected credential path",
        )
        write_json(dest, result)
    return result
