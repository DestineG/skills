"""Manifest builder and SHA256 integrity verifier (R6)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import redact_env
from colab_ml_runner.plan import validate_against_schema
from colab_ml_runner.state import utc_now_iso


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_output_files(output_dir: Path) -> list[dict[str, Any]]:
    """Hash all files under output_dir except manifest.json itself."""
    entries: list[dict[str, Any]] = []
    for p in sorted(output_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(output_dir).as_posix()
        if rel == "manifest.json" or rel.endswith(".tmp"):
            continue
        entries.append(
            {
                "path": rel,
                "bytes": p.stat().st_size,
                "sha256": sha256_file(p),
            }
        )
    return entries


def build_manifest(
    *,
    output_dir: Path,
    run_id: str,
    run_key: str,
    task: str,
    status: str,
    created_at: str,
    finished_at: str | None,
    commit: dict[str, Any],
    gpu: dict[str, Any],
    env: dict[str, Any],
    inputs: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    cu: dict[str, Any],
    reproduce: dict[str, str] | None = None,
    numerics_lock: dict[str, Any] | None = None,
    gpu_decision: dict[str, Any] | None = None,
    attempts: list[dict[str, Any]] | None = None,
    reused_vm_from: str | None = None,
    validate: bool = True,
) -> dict[str, Any]:
    """Build and atomically write `manifest.json` inside `output_dir`."""
    safe_env = dict(env)
    if isinstance(safe_env.get("offline"), dict):
        safe_env["offline"] = redact_env(safe_env["offline"])

    commit_block: dict[str, Any] = {
        "sha": commit["sha"],
        "branch": commit["branch"],
        "dirty": bool(commit.get("dirty", False)),
        "patch_sha256": commit.get("patch_sha256"),
        "code_snapshot_sha256": commit.get("code_snapshot_sha256"),
    }
    if commit.get("initial_sha") is not None:
        commit_block["initial_sha"] = commit["initial_sha"]
    if commit.get("code_revisions") is not None:
        commit_block["code_revisions"] = list(commit["code_revisions"])
    if commit.get("mixed_code_revisions") is not None:
        commit_block["mixed_code_revisions"] = bool(commit["mixed_code_revisions"])

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "run_key": run_key,
        "task": task,
        "status": status,
        "created_at": created_at,
        "finished_at": finished_at or utc_now_iso(),
        "commit": commit_block,
        "gpu": {
            "requested_priority": list(gpu.get("requested_priority", [])),
            "acquired": gpu["acquired"],
            "nvidia_smi_name": gpu.get("nvidia_smi_name"),
            "driver": gpu.get("driver"),
            "cuda": gpu.get("cuda"),
            "gpu_history": list(gpu.get("gpu_history", [gpu["acquired"]])),
        },
        "env": {
            "python": safe_env.get("python"),
            "torch": safe_env.get("torch"),
            "transformers": safe_env.get("transformers"),
            "pip_freeze_sha256": safe_env.get("pip_freeze_sha256"),
            "snapshot": safe_env.get("snapshot"),
            "offline": safe_env.get(
                "offline",
                {
                    "HF_HUB_OFFLINE": "1",
                    "HF_DATASETS_OFFLINE": "1",
                    "TRANSFORMERS_OFFLINE": "1",
                },
            ),
        },
        "inputs": inputs,
        "steps": steps,
        "cu": {
            "before": cu.get("before"),
            "after": cu.get("after"),
            "consumed": cu.get("consumed"),
            "wall_hours": cu.get("wall_hours"),
            "official_rate_per_hr": cu.get("official_rate_per_hr"),
            "actual_cu_per_hr": cu.get("actual_cu_per_hr"),
            "delta_pct": cu.get("delta_pct"),
            "contaminated": bool(cu.get("contaminated", False)),
        },
        "files": collect_output_files(output_dir),
        "reproduce": reproduce
        or {
            "plan": "scripts/plan.toml",
            "commands": "scripts/commands.sh",
        },
    }
    if numerics_lock is not None:
        manifest["numerics_lock"] = numerics_lock
    if gpu_decision is not None:
        manifest["gpu_decision"] = gpu_decision
    if attempts is not None:
        manifest["attempts"] = attempts
    if reused_vm_from is not None:
        manifest["reused_vm_from"] = reused_vm_from

    if validate:
        validate_against_schema(manifest, "manifest.schema.json")

    manifest_path = output_dir / "manifest.json"
    tmp_path = output_dir / "manifest.json.tmp"
    tmp_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_path, manifest_path)
    return manifest


def verify_output_dir(output_dir: Path | str) -> dict[str, Any]:
    """Verify every file listed in manifest.json by recomputing SHA256.

    Exits with INTEGRITY (7) on any missing file, size mismatch, or 1-byte tamper.
    """
    out = Path(output_dir)
    manifest_path = out / "manifest.json"
    if not manifest_path.is_file():
        raise RunnerError(
            ErrorClass.INTEGRITY,
            f"manifest.json not found in {out}",
            exit_code=ExitCode.INTEGRITY,
        )

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RunnerError(
            ErrorClass.INTEGRITY,
            f"Corrupt manifest.json in {out}: {exc}",
            exit_code=ExitCode.INTEGRITY,
        ) from exc

    validate_against_schema(manifest, "manifest.schema.json")

    mismatches: list[dict[str, Any]] = []
    missing: list[str] = []
    listed_paths: set[str] = set()

    for entry in manifest["files"]:
        rel = entry["path"]
        listed_paths.add(rel)
        target = out / rel
        if not target.is_file():
            missing.append(rel)
            continue
        actual_bytes = target.stat().st_size
        actual_sha = sha256_file(target)
        if actual_bytes != entry["bytes"] or actual_sha != entry["sha256"]:
            mismatches.append(
                {
                    "path": rel,
                    "expected_sha256": entry["sha256"],
                    "actual_sha256": actual_sha,
                    "expected_bytes": entry["bytes"],
                    "actual_bytes": actual_bytes,
                }
            )

    if missing or mismatches:
        raise RunnerError(
            ErrorClass.INTEGRITY,
            f"Manifest verification failed: {len(missing)} missing, {len(mismatches)} tampered.",
            exit_code=ExitCode.INTEGRITY,
            details={"missing": missing, "mismatches": mismatches},
        )

    return {
        "output_dir": str(out),
        "run_id": manifest["run_id"],
        "verified_files": len(listed_paths),
        "ok": True,
    }
