#!/usr/bin/env python3
"""VM-side step runner & manifest builder (stdlib-only, uploaded to /content/mlr/mlr_step.py).

Responsibilities:
- Enforces HF_HUB_OFFLINE=1, HF_DATASETS_OFFLINE=1, TRANSFORMERS_OFFLINE=1.
- Exposes MLR_RUN_ID, MLR_OUT, MLR_CKPT_DIR, MLR_STOP_FILE, MLR_INPUTS_JSON, MLR_INPUT_<alias>.
- Inherits step secrets from process env (uploaded via operator's chmod 600 env file, NEVER via cmdline, B7).
- Clears any stale STOP file before starting the step (B6).
- Captures step stdout/stderr into $MLR_OUT/logs/<step_id>.attempt<N>.log.
- Detects STOP file / exit 75 (stopped), computes SHA256 over outputs.
- Redacts secrets (TOKEN|SECRET|KEY|PASSWORD) before writing marker and log header.
- Atomically writes $MLR_OUT/steps/<step_id>.json via tmp + os.replace.
- Supports `--build-manifest` to hash all files under $MLR_OUT on local SSD.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SECRET_RE = re.compile(r"(TOKEN|SECRET|KEY|PASSWORD)", re.IGNORECASE)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def redact_env(env: dict[str, str]) -> dict[str, str]:
    return {k: ("***" if _SECRET_RE.search(k) else v) for k, v in env.items()}


def latest_ckpt_path(ckpt_dir: Path) -> str | None:
    if not ckpt_dir.is_dir():
        return None
    entries = [p for p in ckpt_dir.iterdir() if not p.name.endswith(".tmp")]
    if not entries:
        return None
    entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return f"ckpt/{entries[0].name}"


def run_step(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    ckpt_dir = Path(args.ckpt_dir)
    # B6: Prefer MLR_STOP_FILE from operator's job env (which matches `job kill`), fallback to --stop-file
    stop_file_str = os.environ.get("MLR_STOP_FILE") or args.stop_file
    stop_file = Path(stop_file_str)
    try:
        if stop_file.exists():
            stop_file.unlink()
    except OSError:
        pass

    logs_dir = out_dir / "logs"
    steps_dir = out_dir / "steps"
    results_dir = out_dir / "results"
    for d in (logs_dir, steps_dir, results_dir, ckpt_dir):
        d.mkdir(parents=True, exist_ok=True)

    log_rel = f"logs/{args.step_id}.attempt{args.attempt}.log"
    log_path = out_dir / log_rel

    env = dict(os.environ)
    env["HF_HUB_OFFLINE"] = "1"
    env["HF_DATASETS_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    env["MLR_RUN_ID"] = args.run_id
    env["MLR_OUT"] = str(out_dir)
    env["MLR_CKPT_DIR"] = str(ckpt_dir)
    env["MLR_STOP_FILE"] = str(stop_file)

    inputs_map: dict[str, str] = json.loads(args.inputs_json) if args.inputs_json else {}
    env["MLR_INPUTS_JSON"] = json.dumps(inputs_map, ensure_ascii=False)
    for alias, local_path in inputs_map.items():
        env[f"MLR_INPUT_{alias}"] = local_path

    resumed_from = latest_ckpt_path(ckpt_dir) if args.resumable else None
    started_at = utc_now_iso()
    t0 = time.monotonic()

    # B7: Record only non-secret runner vars + redacted keys from inherited env (never pass secrets on cmdline)
    record_keys: dict[str, str] = {
        "HF_HUB_OFFLINE": env["HF_HUB_OFFLINE"],
        "HF_DATASETS_OFFLINE": env["HF_DATASETS_OFFLINE"],
        "TRANSFORMERS_OFFLINE": env["TRANSFORMERS_OFFLINE"],
        "MLR_RUN_ID": env["MLR_RUN_ID"],
        "MLR_OUT": env["MLR_OUT"],
        "MLR_CKPT_DIR": env["MLR_CKPT_DIR"],
        "MLR_STOP_FILE": env["MLR_STOP_FILE"],
        **{f"MLR_INPUT_{k}": v for k, v in inputs_map.items()},
    }
    if "MLR_NUMERICS_LOCK" in env:
        record_keys["MLR_NUMERICS_LOCK"] = env["MLR_NUMERICS_LOCK"]
    recorded_env = redact_env(record_keys)
    # P1-4: Redact ALL step.env / env_from_local values unconditionally as "***" in marker and logs
    if args.env_keys:
        for k in args.env_keys.split(","):
            k = k.strip()
            if k and k in env:
                recorded_env[k] = "***"

    with log_path.open("w", encoding="utf-8") as log_fh:
        log_fh.write(f"# mlr_step: {args.step_id} attempt={args.attempt} started={started_at}\n")
        log_fh.write(f"# env={json.dumps(recorded_env, sort_keys=True)}\n")
        log_fh.flush()
        proc = subprocess.run(
            args.cmd,
            shell=True,
            cwd=args.cwd,
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            check=False,
        )

    duration_s = round(time.monotonic() - t0, 3)
    ended_at = utc_now_iso()
    exit_code = int(proc.returncode)

    if exit_code == 0:
        status = "done"
    elif exit_code == 75 or stop_file.exists():
        status = "stopped"
    else:
        status = "failed"

    outputs: list[dict[str, Any]] = []
    if results_dir.is_dir():
        for p in sorted(results_dir.rglob("*")):
            if p.is_file() and not p.name.endswith(".tmp"):
                outputs.append(
                    {
                        "path": p.relative_to(out_dir).as_posix(),
                        "bytes": p.stat().st_size,
                        "sha256": sha256_file(p),
                    }
                )

    marker: dict[str, Any] = {
        "schema_version": 1,
        "step_id": args.step_id,
        "status": status,
        "attempt": args.attempt,
        "gpu": args.gpu,
        "session": args.session,
        "started_at": started_at,
        "ended_at": ended_at,
        "exit_code": exit_code,
        "duration_s": duration_s,
        "io_policy": args.io_policy,
        "io_quiet_verified": bool(args.io_quiet_verified),
        "resumed_from_ckpt": resumed_from,
        "env": recorded_env,
        "outputs": outputs,
        "log": log_rel,
    }

    marker_path = steps_dir / f"{args.step_id}.json"
    tmp_path = steps_dir / f"{args.step_id}.json.tmp"
    tmp_path.write_text(json.dumps(marker, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_path, marker_path)
    return exit_code


def build_manifest_on_vm(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    meta = json.loads(Path(args.meta_json).read_text(encoding="utf-8"))
    files: list[dict[str, Any]] = []
    for p in sorted(out_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(out_dir).as_posix()
        if rel == "manifest.json" or rel.endswith(".tmp"):
            continue
        files.append({"path": rel, "bytes": p.stat().st_size, "sha256": sha256_file(p)})

    meta["files"] = files
    meta["finished_at"] = utc_now_iso()
    manifest_path = out_dir / "manifest.json"
    tmp_path = out_dir / "manifest.json.tmp"
    tmp_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_path, manifest_path)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="VM-side mlr_step runner")
    parser.add_argument("--build-manifest", action="store_true")
    parser.add_argument("--meta-json", default="")
    parser.add_argument("--step-id", default="")
    parser.add_argument("--cmd", default="")
    parser.add_argument("--cwd", default="/content/mlr/code")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--ckpt-dir", default="/content/mlr/ckpt")
    parser.add_argument("--stop-file", default="/content/mlr/STOP")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--attempt", type=int, default=1)
    parser.add_argument("--gpu", default="CPU")
    parser.add_argument("--session", default="")
    parser.add_argument("--io-policy", choices=["quiet", "overlap"], default="overlap")
    parser.add_argument("--io-quiet-verified", action="store_true")
    parser.add_argument("--resumable", action="store_true")
    parser.add_argument("--inputs-json", default="{}")
    parser.add_argument("--env-keys", default="")
    args = parser.parse_args()

    if args.build_manifest:
        return build_manifest_on_vm(args)
    return run_step(args)


if __name__ == "__main__":
    sys.exit(main())
