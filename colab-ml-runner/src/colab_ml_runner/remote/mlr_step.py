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
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SECRET_RE = re.compile(r"(TOKEN|SECRET|KEY|PASSWORD)", re.IGNORECASE)
_GPU_SAMPLE_MAX = 5000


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


def probe_shm_free_mb() -> int:
    """Return free space in `/dev/shm` in MiB (0 on non-Linux hosts without `/dev/shm`)."""
    try:
        shm = Path("/dev/shm")
        if shm.is_dir():
            return max(0, int(shutil.disk_usage(shm).free // (1024 * 1024)))
    except OSError:
        pass
    return 0


def _parse_smi_float(raw: str) -> float | None:
    s = raw.strip()
    if not s:
        return None
    low = s.lower()
    if "n/a" in low or "not supported" in low or "err" in low:
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return round(float(s[0]), 2)
    k = (len(s) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(len(s) - 1, lo + 1)
    frac = k - lo
    return round(float(s[lo]) + frac * (float(s[hi]) - float(s[lo])), 2)


class _GpuSampler:
    """Best-effort, zero-CUDA-context background `nvidia-smi` sampler (default 30s interval)."""

    def __init__(self, *, gpu: str, interval_s: float = 30.0, max_samples: int = _GPU_SAMPLE_MAX) -> None:
        self.gpu = str(gpu or "CPU").strip()
        self.interval_s = float(interval_s)
        self.max_samples = max(1, int(max_samples))
        self._smi_bin: str | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._samples = 0
        self._gpu_utils: list[float] = []
        self._mem_utils: list[float] = []
        self._vram_used: list[float] = []
        self._vram_total: list[float] = []
        self._power_w: list[float] = []

    def start(self) -> None:
        try:
            if self.gpu.upper() == "CPU" or self.interval_s <= 0:
                return
            smi = shutil.which("nvidia-smi")
            if not smi:
                return
            self._smi_bin = smi
            self._thread = threading.Thread(target=self._loop, name="mlr-gpu-sampler", daemon=True)
            self._thread.start()
        except Exception:
            pass

    def _loop(self) -> None:
        try:
            warmup_s = min(5.0, self.interval_s)
            if self._stop.wait(warmup_s):
                return
            while not self._stop.is_set():
                try:
                    self._sample_once()
                except Exception:
                    pass
                if self._stop.wait(self.interval_s):
                    break
        except Exception:
            pass

    def _sample_once(self) -> None:
        if not self._smi_bin:
            return
        with self._lock:
            if self._samples >= self.max_samples:
                return
        proc = subprocess.run(
            [
                self._smi_bin,
                "--query-gpu=utilization.gpu,utilization.memory,memory.used,memory.total,power.draw",
                "--format=csv,noheader,nounits",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return

        row_gpu: list[float] = []
        row_mem: list[float] = []
        row_used: list[float] = []
        row_total: list[float] = []
        row_pwr: list[float] = []

        for line in proc.stdout.splitlines():
            s = line.strip()
            if not s:
                continue
            parts = [p.strip() for p in s.split(",")]
            if len(parts) < 4:
                continue
            g = _parse_smi_float(parts[0])
            m = _parse_smi_float(parts[1])
            u = _parse_smi_float(parts[2])
            t = _parse_smi_float(parts[3])
            pw = _parse_smi_float(parts[4]) if len(parts) >= 5 else None
            if g is not None:
                row_gpu.append(g)
            if m is not None:
                row_mem.append(m)
            if u is not None:
                row_used.append(u)
            if t is not None and t > 0:
                row_total.append(t)
            if pw is not None:
                row_pwr.append(pw)

        if not row_gpu and not row_used:
            return

        with self._lock:
            if self._samples >= self.max_samples:
                return
            self._samples += 1
            if row_gpu:
                self._gpu_utils.append(max(row_gpu))
            if row_mem:
                self._mem_utils.append(max(row_mem))
            if row_used:
                self._vram_used.append(max(row_used))
            if row_total:
                self._vram_total.append(max(row_total))
            if row_pwr:
                self._power_w.append(max(row_pwr))

    def stop_and_summarize(self) -> dict[str, Any] | None:
        try:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout=2.0)
        except Exception:
            pass
        with self._lock:
            if self._samples <= 0:
                return None
            vram_peak = round(max(self._vram_used), 2) if self._vram_used else None
            vram_total = round(max(self._vram_total), 2) if self._vram_total else None
            vram_peak_pct = (
                round((vram_peak / vram_total) * 100.0, 2)
                if (vram_peak is not None and vram_total is not None and vram_total > 0)
                else None
            )
            return {
                "sample_interval_s": round(self.interval_s, 2),
                "samples": self._samples,
                "gpu_util_mean": round(sum(self._gpu_utils) / len(self._gpu_utils), 2) if self._gpu_utils else None,
                "gpu_util_p50": _percentile(self._gpu_utils, 50.0),
                "gpu_util_p90": _percentile(self._gpu_utils, 90.0),
                "gpu_util_max": round(max(self._gpu_utils), 2) if self._gpu_utils else None,
                "mem_util_p50": _percentile(self._mem_utils, 50.0),
                "vram_used_p50_mb": _percentile(self._vram_used, 50.0),
                "vram_peak_mb": vram_peak,
                "vram_total_mb": vram_total,
                "vram_peak_pct": vram_peak_pct,
                "power_mean_w": round(sum(self._power_w) / len(self._power_w), 2) if self._power_w else None,
            }


def _cleanup_process_group(proc: subprocess.Popen[Any], *, used_new_session: bool) -> None:
    """Terminate any lingering child/DataLoader worker processes in the step's process group."""
    if used_new_session and os.name != "nt" and hasattr(os, "killpg"):
        pgid = proc.pid
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            return
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            except (PermissionError, OSError):
                break
            time.sleep(0.05)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    else:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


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
    if args.scratch_dir:
        scratch_dir = Path(args.scratch_dir)
    elif str(out_dir).replace("\\", "/").startswith("/content/mlr/"):
        scratch_dir = Path("/content/mlr/scratch")
    else:
        scratch_dir = out_dir.parent / "scratch"
    # B6: Prefer MLR_STOP_FILE from operator's job env (which matches `job kill`), fallback to --stop-file
    stop_file_str = os.environ.get("MLR_STOP_FILE") or args.stop_file
    stop_file = Path(stop_file_str)
    try:
        if stop_file.exists():
            stop_file.unlink()
    except OSError:
        pass

    progress_file_str = (os.environ.get("MLR_PROGRESS_FILE") or args.progress_file or "").strip()
    if progress_file_str:
        progress_file = Path(progress_file_str)
        try:
            if progress_file.exists():
                progress_file.unlink()
        except OSError:
            pass

    logs_dir = out_dir / "logs"
    steps_dir = out_dir / "steps"
    results_dir = out_dir / "results"
    for d in (logs_dir, steps_dir, results_dir, ckpt_dir, scratch_dir):
        d.mkdir(parents=True, exist_ok=True)

    log_rel = f"logs/{args.step_id}.attempt{args.attempt}.log"
    log_path = out_dir / log_rel

    cpu_count = str(os.cpu_count() or 1)
    shm_free_mb = str(probe_shm_free_mb())

    env = dict(os.environ)
    env["HF_HUB_OFFLINE"] = "1"
    env["HF_DATASETS_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    env["MLR_RUN_ID"] = args.run_id
    env["MLR_OUT"] = str(out_dir)
    env["MLR_CKPT_DIR"] = str(ckpt_dir)
    env["MLR_SCRATCH_DIR"] = str(scratch_dir)
    env["MLR_CPU_COUNT"] = cpu_count
    env["MLR_SHM_FREE_MB"] = shm_free_mb
    env["MLR_STOP_FILE"] = str(stop_file)
    if progress_file_str:
        env["MLR_PROGRESS_FILE"] = progress_file_str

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
        "MLR_SCRATCH_DIR": env["MLR_SCRATCH_DIR"],
        "MLR_CPU_COUNT": env["MLR_CPU_COUNT"],
        "MLR_SHM_FREE_MB": env["MLR_SHM_FREE_MB"],
        "MLR_STOP_FILE": env["MLR_STOP_FILE"],
        **({"MLR_PROGRESS_FILE": env["MLR_PROGRESS_FILE"]} if env.get("MLR_PROGRESS_FILE") else {}),
        **{f"MLR_INPUT_{k}": v for k, v in inputs_map.items()},
    }
    if "MLR_NUMERICS_LOCK" in env:
        record_keys["MLR_NUMERICS_LOCK"] = env["MLR_NUMERICS_LOCK"]
    if "MLR_CODE_SHA" in env:
        record_keys["MLR_CODE_SHA"] = env["MLR_CODE_SHA"]
    if "MLR_CODE_REV" in env:
        record_keys["MLR_CODE_REV"] = env["MLR_CODE_REV"]
    recorded_env = redact_env(record_keys)
    # P1-4: Redact ALL step.env / env_from_local values unconditionally as "***" in marker and logs
    if args.env_keys:
        for k in args.env_keys.split(","):
            k = k.strip()
            if k and k in env:
                recorded_env[k] = "***"

    header_line = f"# mlr_step: {args.step_id} attempt={args.attempt} started={started_at}\n"
    env_line = f"# env={json.dumps(recorded_env, sort_keys=True)}\n"
    stdout_buf = getattr(sys.stdout, "buffer", None)

    def _emit_stdout(chunk: bytes) -> None:
        try:
            if stdout_buf is not None:
                stdout_buf.write(chunk)
                stdout_buf.flush()
            else:
                sys.stdout.write(chunk.decode("utf-8", errors="replace"))
                sys.stdout.flush()
        except OSError:
            pass

    sampler = _GpuSampler(gpu=args.gpu, interval_s=args.gpu_sample_interval)
    gpu_metrics: dict[str, Any] | None = None
    use_new_session = os.name != "nt"

    with log_path.open("wb") as log_fh:
        log_fh.write(header_line.encode("utf-8"))
        log_fh.write(env_line.encode("utf-8"))
        log_fh.flush()
        _emit_stdout(header_line.encode("utf-8"))
        popen_kwargs: dict[str, Any] = {
            "shell": True,
            "cwd": args.cwd,
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
        }
        if use_new_session:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(args.cmd, **popen_kwargs)
        sampler.start()
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read1(8192) if hasattr(proc.stdout, "read1") else proc.stdout.read(8192)
                if not chunk:
                    break
                log_fh.write(chunk)
                log_fh.flush()
                _emit_stdout(chunk)
            proc.stdout.close()
            exit_code = int(proc.wait())
        finally:
            _cleanup_process_group(proc, used_new_session=use_new_session)
            gpu_metrics = sampler.stop_and_summarize()

    duration_s = round(time.monotonic() - t0, 3)
    ended_at = utc_now_iso()

    if exit_code == 0:
        status = "done"
    elif exit_code == 75 or stop_file.exists():
        status = "stopped"
    else:
        status = "failed"

    gpu_footer = ""
    if gpu_metrics is not None:
        gpu_footer = (
            f" gpu_util_p50={gpu_metrics.get('gpu_util_p50')}%"
            f" gpu_util_p90={gpu_metrics.get('gpu_util_p90')}%"
            f" vram_peak={gpu_metrics.get('vram_peak_mb')}/{gpu_metrics.get('vram_total_mb')}MB"
            f" ({gpu_metrics.get('vram_peak_pct')}%)"
        )
    footer_line = (
        f"# mlr_step: {args.step_id} attempt={args.attempt} exited rc={exit_code} "
        f"status={status} duration_s={duration_s}{gpu_footer}\n"
    )
    _emit_stdout(footer_line.encode("utf-8"))
    try:
        with log_path.open("ab") as log_fh:
            log_fh.write(footer_line.encode("utf-8"))
    except OSError:
        pass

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
        "gpu_metrics": gpu_metrics,
        **({"code_sha": env["MLR_CODE_SHA"]} if env.get("MLR_CODE_SHA") else {}),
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
    parser.add_argument("--scratch-dir", default="")
    parser.add_argument("--gpu-sample-interval", type=float, default=30.0)
    parser.add_argument("--stop-file", default="/content/mlr/STOP")
    parser.add_argument("--progress-file", default="")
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
