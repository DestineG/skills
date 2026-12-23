"""Generate ml-orch-v2 argv templates without materializing any credential."""

import re
import shlex
from pathlib import PurePosixPath, PureWindowsPath

from .config import new_id, parse_size
from .errors import require
from .guardrails import safe_name
from .manifest import repo_name
from .transfer import write_json

RECEIPT = "relay_receipt.json"
ARCHIVER = """import sys,subprocess,tarfile
subprocess.run(sys.argv[2:],check=True)
with tarfile.open(sys.argv[1],'w') as archive:
    archive.add('../work/payload',arcname='.')
"""
COLLECT = """import sys,subprocess,shutil
for name in sys.argv[2:2+int(sys.argv[1])]:
    shutil.copytree('../inputs/'+name,'../work/payload/'+name,symlinks=True)
subprocess.run(sys.argv[2+int(sys.argv[1]):],check=True)
"""


def basename(uri):
    require(
        uri.startswith("store://") and "/" in uri[8:] and not re.search(r"[@%#?]", uri),
        "Expected store:// URI",
    )
    return safe_name(uri[8:]).split("/")[-1]


def recipe(a, c, redactor):
    token = basename(a.token_uri)
    code = basename(a.code_uri)
    roots = [basename(uri) for uri in a.input_root]
    names = [token, RECEIPT, *roots]
    require(
        len(set(n.casefold() for n in names)) == len(names),
        "Ambiguous sandbox basenames",
    )
    for uri in a.input_root:
        require(
            not a.token_uri.casefold().startswith(uri.casefold() + "/"),
            "Token inside data tree",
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
        require(
            token.casefold() not in a.prep_cmd.casefold()
            and not re.search(
                r"(?i)token|secret|password|authorization|(?:^|\s)\.\./inputs(?:/)?(?:\s|$)",
                a.prep_cmd,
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
    script = ["python", "../code/" + code]

    def node(argv, outputs, push=False):
        steps = []
        if a.ensure_modelscope:
            steps.append(
                "python -m pip install 'modelscope>=1.40.3' 'modelscope-hub>=0.7.3'"
            )
        if push and a.prep_cmd:
            steps.append("(" + a.prep_cmd + ")")
        if steps:
            argv = ["sh", "-c", " && ".join(steps + ["exec " + shlex.join(argv)])]
        prefs = (a.push_needs if push else a.pull_needs).split(",")
        require(all(v.strip() for v in prefs), "Empty preferences", 2)
        return dict(
            command=argv,
            code=a.code_uri,
            inputs=[a.token_uri],
            input_roots=a.input_root if push else [],
            required_outputs=outputs,
            env={},
            input_cache="off",
            duration_s=a.duration_s,
            needs=dict(
                preferences=[v.strip() for v in prefs],
                disk_gb=a.disk_gb,
                ram_gb=a.ram_gb,
            ),
        )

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
        argv = script + ["pull", target, "../work/payload", *common]
        result = node(
            ["python", "-c", ARCHIVER, "../out/" + a.output_archive, *argv],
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
            argv = ["python", "-c", COLLECT, str(len(roots)), *roots, *argv]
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
                and not set(x.lower() for x in path.parts)
                & {"work", "inputs", "code", "out", "resume", "tmp", "temp"},
                "Explicit persistent --pull-dest required",
            )
            remote = node(
                script
                + ["pull", dest, "--from-receipt", "../inputs/" + RECEIPT, *common],
                [],
            )
            remote.update(
                deps=["push_colab"], inputs=["@push_colab/" + RECEIPT, a.token_uri]
            )
            result = dict(push_colab=result, pull_remote=remote)
    redactor.check(result)
    if a.out:
        write_json(a.out, result)
    return result
