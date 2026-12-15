"""Persistent sliding-window billing & queue telemetry (`<state_root>/telemetry.jsonl`).

Decoupled from `runs/` so archiving or pruning run directories never loses GPU rate or queue memory.
All write hooks are designed to be best-effort (`safe_upsert_telemetry`) and never break the orchestrator.
"""

from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from colab_ml_runner.hardware import GPU_CATALOG, resolve_gpu_spec
from colab_ml_runner.ledger import CULedger
from colab_ml_runner.state import parse_iso_utc, utc_now_iso

WINDOW_DAYS = 30
MAX_NON_CENSORED_PER_GPU = 50
MAX_CENSORED_PER_GPU = 25
MIN_KEEP_NON_CENSORED = 3
MIN_KEEP_CLEAN_BILLING = 5
RATE_SAMPLE_LIMIT = 10
BUCKET_MIN_SAMPLES = 8
QUEUE_MIN_SAMPLES = 3
TIMEOUT_P90_RATE_THRESHOLD = 0.20
LOCK_STALE_S = 30.0

VALID_OUTCOMES = frozenset(
    {
        "acquired",
        "done",
        "failed",
        "aborted",
        "preempted",
        "session_rotate",
        "planned_handover",
        "handed_off",
        "incompatible_gpu",
        "timeout",
    }
)

DEFAULT_QUEUE_MIN: dict[str, tuple[float, float]] = {
    "T4": (1.0, 5.0),
    "L4": (2.0, 10.0),
    "A100": (15.0, 90.0),
    "G4": (30.0, 145.0),
    "H100": (45.0, 180.0),
}


def telemetry_path(state_root: Path) -> Path:
    return state_root / "telemetry.jsonl"


def _lock_path(state_root: Path) -> Path:
    return state_root / "telemetry.lock"


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = (len(s) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(s[lo], 1)
    frac = idx - lo
    return round(s[lo] + (s[hi] - s[lo]) * frac, 1)


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return float(s[mid])
    return (float(s[mid - 1]) + float(s[mid])) / 2.0


def _local_hour(ts: str) -> int:
    try:
        return parse_iso_utc(ts).astimezone().hour
    except Exception:
        return datetime.now().hour


def _bucket_for_hour(hour: int) -> str:
    return "day" if 8 <= int(hour) < 20 else "night"


def _bucket_for_ts(ts: str) -> str:
    return _bucket_for_hour(_local_hour(ts))


def _acquire_lock(lock_file: Path, *, timeout_s: float = 5.0) -> int | None:
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()} {utc_now_iso()}\n".encode("utf-8"))
            except OSError:
                pass
            return fd
        except FileExistsError:
            try:
                age_s = time.time() - lock_file.stat().st_mtime
                if age_s > LOCK_STALE_S:
                    lock_file.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)


def _release_lock(lock_file: Path, fd: int | None) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        lock_file.unlink(missing_ok=True)
    except OSError:
        pass


def _normalize_record(raw: dict[str, Any]) -> dict[str, Any] | None:
    gpu_raw = str(raw.get("gpu") or "").strip().upper()
    if not gpu_raw or gpu_raw == "CPU" or gpu_raw not in GPU_CATALOG:
        return None
    ts = str(raw.get("ts") or utc_now_iso())
    nvidia_smi = raw.get("nvidia_smi")
    try:
        variant = str(raw.get("gpu_variant") or resolve_gpu_spec(gpu_raw, nvidia_smi).variant)
    except ValueError:
        variant = gpu_raw
    outcome = str(raw.get("outcome") or "acquired").strip().lower()
    if outcome not in VALID_OUTCOMES:
        outcome = "failed"
    hour_local = raw.get("hour_local")
    if hour_local is None:
        hour_local = _local_hour(ts)
    else:
        hour_local = int(hour_local) % 24

    def _opt_float(val: Any) -> float | None:
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    return {
        "schema_version": 1,
        "ts": ts,
        "hour_local": hour_local,
        "run_key": str(raw.get("run_key") or ""),
        "attempt": int(raw.get("attempt") or 0),
        "gpu": gpu_raw,
        "gpu_variant": variant,
        "nvidia_smi": str(nvidia_smi) if nvidia_smi else None,
        "requested_gpus": [str(g).strip().upper() for g in (raw.get("requested_gpus") or []) if g],
        "unlock_s": float(raw.get("unlock_s") or 0.0),
        "queue_wait_s": _opt_float(raw.get("queue_wait_s")),
        "censored": bool(raw.get("censored", False)),
        "gpu_hours": _opt_float(raw.get("gpu_hours")),
        "cu_burned": _opt_float(raw.get("cu_burned")),
        "cu_per_hr": _opt_float(raw.get("cu_per_hr")),
        "official_rate_per_hr": _opt_float(raw.get("official_rate_per_hr")),
        "settled": bool(raw.get("settled", False)),
        "contaminated": bool(raw.get("contaminated", False)),
        "outcome": outcome,
    }


def _dedup_key(rec: dict[str, Any]) -> tuple[str, int, str]:
    return (str(rec.get("run_key") or ""), int(rec.get("attempt") or 0), str(rec.get("gpu") or "").upper())


def _merge_records(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    for k, v in incoming.items():
        if k == "settled":
            merged["settled"] = bool(existing.get("settled", False)) or bool(v)
        elif k == "contaminated":
            merged["contaminated"] = bool(existing.get("contaminated", False)) or bool(v)
        elif k == "censored":
            # Never turn an acquired (non-censored) record back into censored
            merged["censored"] = bool(existing.get("censored", False)) and bool(v)
        elif k == "unlock_s":
            # Never overwrite a positive unlock_s from acquire with a default 0.0 from teardown/abort
            if float(v or 0.0) > 0.0 or existing.get("unlock_s") is None:
                merged[k] = float(v or 0.0)
        elif k == "requested_gpus":
            if v:
                merged[k] = list(v)
        elif k == "outcome":
            # Prefer terminal/lifecycle outcomes over initial "acquired"
            if v and (v != "acquired" or not existing.get("outcome")):
                merged["outcome"] = v
        elif k == "ts":
            # Keep earliest ts for queue timestamp stability unless existing is missing
            if not existing.get("ts") and v:
                merged["ts"] = v
        elif k == "hour_local":
            if existing.get("hour_local") is None and v is not None:
                merged["hour_local"] = v
        elif v is not None:
            merged[k] = v

    # Recompute variant if nvidia_smi became available
    if merged.get("nvidia_smi") and merged.get("gpu"):
        try:
            merged["gpu_variant"] = resolve_gpu_spec(merged["gpu"], merged["nvidia_smi"]).variant
        except ValueError:
            pass
    return merged


def _is_clean_billing(rec: dict[str, Any]) -> bool:
    if rec.get("contaminated") or rec.get("censored"):
        return False
    cu_rate = rec.get("cu_per_hr")
    off_rate = rec.get("official_rate_per_hr")
    return (cu_rate is not None and float(cu_rate) > 0) or (off_rate is not None and float(off_rate) > 0)


def _ts_epoch(rec: dict[str, Any]) -> float:
    try:
        return parse_iso_utc(str(rec.get("ts") or "")).timestamp()
    except Exception:
        return 0.0


def read_telemetry_records(path: Path) -> list[dict[str, Any]]:
    """Read valid records from `telemetry.jsonl`, gracefully skipping corrupt lines and CPU records."""
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
            if not isinstance(raw, dict):
                continue
        except json.JSONDecodeError:
            continue
        norm = _normalize_record(raw)
        if norm is not None:
            records.append(norm)
    return records


def prune_records(records: list[dict[str, Any]], *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Apply per-GPU dual-quota sliding window pruning (30d, <=50 non-censored, <=25 censored, floors protected)."""
    ref = now or datetime.now(timezone.utc)
    cutoff_epoch = (ref - timedelta(days=WINDOW_DAYS)).timestamp()

    by_gpu: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        gpu = str(rec.get("gpu") or "").upper()
        if gpu and gpu != "CPU":
            by_gpu.setdefault(gpu, []).append(rec)

    kept: list[dict[str, Any]] = []
    for _gpu, items in by_gpu.items():
        non_censored = sorted([r for r in items if not r.get("censored")], key=_ts_epoch, reverse=True)
        censored = sorted([r for r in items if r.get("censored")], key=_ts_epoch, reverse=True)

        # 1. Non-censored: <=50 within 30d; if <3 within 30d, pad up to 3 from older; + protect <=5 clean billing
        recent_nc = [r for r in non_censored if _ts_epoch(r) >= cutoff_epoch][:MAX_NON_CENSORED_PER_GPU]
        selected_nc: list[dict[str, Any]] = list(recent_nc)
        selected_keys = {_dedup_key(r) for r in selected_nc}

        if len(selected_nc) < MIN_KEEP_NON_CENSORED:
            for r in non_censored:
                k = _dedup_key(r)
                if k not in selected_keys:
                    selected_nc.append(r)
                    selected_keys.add(k)
                    if len(selected_nc) >= MIN_KEEP_NON_CENSORED:
                        break

        clean_billing = [r for r in non_censored if _is_clean_billing(r)][:MIN_KEEP_CLEAN_BILLING]
        for r in clean_billing:
            k = _dedup_key(r)
            if k not in selected_keys:
                selected_nc.append(r)
                selected_keys.add(k)

        # 2. Censored (timeout): <=25 within 30d only (separate quota)
        selected_c = [r for r in censored if _ts_epoch(r) >= cutoff_epoch][:MAX_CENSORED_PER_GPU]

        kept.extend(selected_nc)
        kept.extend(selected_c)

    kept.sort(key=_ts_epoch)
    return kept


def _atomic_write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".jsonl.tmp")
    content = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    tmp_path.write_text(content, encoding="utf-8")
    last_err: OSError | None = None
    for attempt in range(3):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(0.1)
    if last_err is not None:
        raise last_err


def upsert_telemetry_batch(
    state_root: Path,
    incoming_records: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Atomically upsert a batch of records by `(run_key, attempt, gpu)` and prune.

    Returns `(imported_count, total_after_prune)`.
    """
    normalized = [n for r in incoming_records if (n := _normalize_record(r)) is not None]
    if not normalized:
        existing = read_telemetry_records(telemetry_path(state_root))
        return 0, len(existing)

    tpath = telemetry_path(state_root)
    lpath = _lock_path(state_root)
    fd = _acquire_lock(lpath)
    try:
        existing = read_telemetry_records(tpath)
        by_key: dict[tuple[str, int, str], dict[str, Any]] = {}
        for rec in existing:
            k = _dedup_key(rec)
            by_key[k] = _merge_records(by_key[k], rec) if k in by_key else rec

        for rec in normalized:
            k = _dedup_key(rec)
            by_key[k] = _merge_records(by_key[k], rec) if k in by_key else rec

        pruned = prune_records(list(by_key.values()), now=now)
        _atomic_write_jsonl(tpath, pruned)
        return len(normalized), len(pruned)
    finally:
        _release_lock(lpath, fd)


def upsert_telemetry(state_root: Path, record: dict[str, Any], *, now: datetime | None = None) -> bool:
    imported, _ = upsert_telemetry_batch(state_root, [record], now=now)
    return imported > 0


def safe_upsert_telemetry(state_root: Path, record: dict[str, Any], *, now: datetime | None = None) -> bool:
    """Best-effort telemetry write; swallows all exceptions so main execution is never interrupted."""
    try:
        return upsert_telemetry(state_root, record, now=now)
    except Exception:
        return False


def summarize_telemetry(
    state_root: Path,
    *,
    now: datetime | None = None,
    bucket: str | None = None,
) -> dict[str, Any]:
    """Compute sliding-window per-GPU rate (median) and queue P50/P90 (with bucket + survivor-bias guard)."""
    ref = now or datetime.now(timezone.utc)
    cutoff_epoch = (ref - timedelta(days=WINDOW_DAYS)).timestamp()
    active_bucket = bucket or _bucket_for_hour(ref.astimezone().hour)

    tpath = telemetry_path(state_root)
    records = read_telemetry_records(tpath)

    by_gpu: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_gpu.setdefault(rec["gpu"], []).append(rec)

    per_gpu: dict[str, dict[str, Any]] = {}
    queue_wait_min: dict[str, dict[str, Any]] = {}
    rates_cu_per_hr: dict[str, float] = {}

    for gpu_name, spec in GPU_CATALOG.items():
        items = sorted(by_gpu.get(gpu_name, []), key=_ts_epoch, reverse=True)
        items_30d = [r for r in items if _ts_epoch(r) >= cutoff_epoch]

        # Variant distribution
        variants: dict[str, int] = {}
        for r in items:
            v = str(r.get("gpu_variant") or spec.variant)
            variants[v] = variants.get(v, 0) + 1

        # --- 1. Rate (CU/hr) ---
        def _is_settled_rate(r: dict[str, Any]) -> bool:
            return (
                not r.get("contaminated")
                and not r.get("censored")
                and bool(r.get("settled"))
                and (r.get("gpu_hours") is not None and float(r["gpu_hours"]) >= 0.1)
                and (r.get("cu_burned") is not None and float(r["cu_burned"]) > 0.0)
                and (r.get("cu_per_hr") is not None and float(r["cu_per_hr"]) > 0.0)
            )

        def _is_official_rate(r: dict[str, Any]) -> bool:
            return (
                not r.get("contaminated")
                and not r.get("censored")
                and (r.get("official_rate_per_hr") is not None and float(r["official_rate_per_hr"]) > 0.0)
            )

        settled_30d = [float(r["cu_per_hr"]) for r in items_30d if _is_settled_rate(r)][:RATE_SAMPLE_LIMIT]
        settled_all = [float(r["cu_per_hr"]) for r in items if _is_settled_rate(r)][:RATE_SAMPLE_LIMIT]
        official_30d = [float(r["official_rate_per_hr"]) for r in items_30d if _is_official_rate(r)][:RATE_SAMPLE_LIMIT]
        official_all = [float(r["official_rate_per_hr"]) for r in items if _is_official_rate(r)][:RATE_SAMPLE_LIMIT]

        if settled_30d:
            rate_val = round(_median(settled_30d), 2)
            rate_source = f"window(n={len(settled_30d)})"
        elif settled_all:
            rate_val = round(_median(settled_all), 2)
            rate_source = f"window_stale(n={len(settled_all)})"
        elif official_30d:
            rate_val = round(_median(official_30d), 2)
            rate_source = f"window_official(n={len(official_30d)})"
        elif official_all:
            rate_val = round(_median(official_all), 2)
            rate_source = f"window_official_stale(n={len(official_all)})"
        else:
            rate_val = spec.rate_cu_per_hr
            rate_source = "static_prior"

        # --- 2. Queue Wait P50 / P90 (minutes) ---
        acq_30d_recs = [r for r in items_30d if not r.get("censored") and r.get("queue_wait_s") is not None]
        acq_all_recs = [r for r in items if not r.get("censored") and r.get("queue_wait_s") is not None]
        acq_bucket_30d = [
            float(r["queue_wait_s"]) / 60.0
            for r in acq_30d_recs
            if _bucket_for_ts(str(r["ts"])) == active_bucket
        ]
        acq_30d_min = [float(r["queue_wait_s"]) / 60.0 for r in acq_30d_recs]
        acq_all_min = [float(r["queue_wait_s"]) / 60.0 for r in acq_all_recs]

        if len(acq_bucket_30d) >= BUCKET_MIN_SAMPLES:
            p50 = _percentile(acq_bucket_30d, 50.0)
            p90 = _percentile(acq_bucket_30d, 90.0)
            queue_source = f"window_{active_bucket}(n={len(acq_bucket_30d)})"
            q_samples = len(acq_bucket_30d)
        elif len(acq_30d_min) >= QUEUE_MIN_SAMPLES:
            p50 = _percentile(acq_30d_min, 50.0)
            p90 = _percentile(acq_30d_min, 90.0)
            queue_source = f"window(n={len(acq_30d_min)})"
            q_samples = len(acq_30d_min)
        elif len(acq_all_min) >= QUEUE_MIN_SAMPLES:
            p50 = _percentile(acq_all_min, 50.0)
            p90 = _percentile(acq_all_min, 90.0)
            queue_source = f"window_stale(n={len(acq_all_min)})"
            q_samples = len(acq_all_min)
        else:
            p50, p90 = DEFAULT_QUEUE_MIN.get(gpu_name, (15.0, 90.0))
            queue_source = "static_prior"
            q_samples = len(acq_all_min)

        # Survivor-bias protection using 30d censored timeout records
        timeout_30d_min = [
            float(r["queue_wait_s"]) / 60.0
            for r in items_30d
            if r.get("censored") and r.get("queue_wait_s") is not None
        ]
        n_acq = len(acq_30d_min)
        n_to = len(timeout_30d_min)
        timeout_rate = round(n_to / (n_acq + n_to), 4) if (n_acq + n_to) > 0 else 0.0
        if n_to > 0 and timeout_rate >= TIMEOUT_P90_RATE_THRESHOLD:
            p90 = round(max(p90, _median(timeout_30d_min)), 1)

        rates_cu_per_hr[gpu_name] = rate_val
        queue_wait_min[gpu_name] = {
            "p50_min": p50,
            "p90_min": p90,
            "samples": q_samples,
            "source": queue_source,
            "queue_source": queue_source,
            "timeout_rate": timeout_rate,
        }
        per_gpu[gpu_name] = {
            "rate_cu_per_hr": rate_val,
            "rate_source": rate_source,
            "queue_p50_min": p50,
            "queue_p90_min": p90,
            "queue_source": queue_source,
            "timeout_rate": timeout_rate,
            "samples_30d": len(items_30d),
            "samples_total": len(items),
            "variants": variants,
        }

    return {
        "source": "telemetry_jsonl",
        "path": str(tpath),
        "window_days": WINDOW_DAYS,
        "bucket": active_bucket,
        "records_total": len(records),
        "per_gpu": per_gpu,
        "queue_wait_min": queue_wait_min,
        "rates_cu_per_hr": rates_cu_per_hr,
    }


def backfill_telemetry(state_root: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Scan `<state_root>/runs/*` (including `*.archived-*`) and idempotently import into `telemetry.jsonl`."""
    runs_dir = state_root / "runs"
    runs_scanned = 0
    to_import: list[dict[str, Any]] = []

    if runs_dir.is_dir():
        for run_dir in sorted(runs_dir.iterdir()):
            if not run_dir.is_dir():
                continue
            ledger_path = run_dir / "cu_ledger.jsonl"
            state_path = run_dir / "run_state.json"
            if not ledger_path.is_file() and not state_path.is_file():
                continue
            runs_scanned += 1

            state_data: dict[str, Any] = {}
            if state_path.is_file():
                try:
                    state_data = json.loads(state_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    state_data = {}

            run_key = str(state_data.get("run_key") or run_dir.name)
            requested_gpus = [str(g).strip().upper() for g in ((state_data.get("config") or {}).get("gpu_priority") or [])]
            state_attempts: dict[int, dict[str, Any]] = {
                int(a["attempt"]): a for a in (state_data.get("attempts") or []) if isinstance(a, dict) and a.get("attempt")
            }

            ledger_summaries: dict[int, dict[str, Any]] = {}
            acquire_starts: dict[int, str] = {}
            acquired_ts_map: dict[int, str] = {}
            settled_attempts: set[int] = set()
            if ledger_path.is_file():
                try:
                    ledger = CULedger(ledger_path, run_key)
                    for ev in ledger.read_events():
                        att = int(ev.get("attempt") or 0)
                        if att <= 0:
                            continue
                        etype = ev.get("event")
                        ts = ev.get("ts")
                        if etype == "acquire_start" and ts:
                            acquire_starts.setdefault(att, str(ts))
                        elif etype == "acquired" and ts:
                            acquired_ts_map.setdefault(att, str(ts))
                        elif etype == "settled":
                            settled_attempts.add(att)
                    for s in ledger.summarize_attempts():
                        ledger_summaries[int(s["attempt"])] = s
                except Exception:
                    pass

            all_attempt_nums = sorted(set(state_attempts.keys()) | set(ledger_summaries.keys()))
            for att_num in all_attempt_nums:
                st_att = state_attempts.get(att_num) or {}
                lg_att = ledger_summaries.get(att_num) or {}
                gpu = str(lg_att.get("gpu") or st_att.get("gpu") or "").strip().upper()
                if not gpu or gpu == "CPU" or gpu not in GPU_CATALOG:
                    continue

                ts = str(acquired_ts_map.get(att_num) or st_att.get("acquired_at") or acquire_starts.get(att_num) or utc_now_iso())
                queue_wait_s: float | None = None
                if att_num in acquire_starts and att_num in acquired_ts_map:
                    try:
                        queue_wait_s = max(
                            0.0,
                            (parse_iso_utc(acquired_ts_map[att_num]) - parse_iso_utc(acquire_starts[att_num])).total_seconds(),
                        )
                    except ValueError:
                        queue_wait_s = None

                is_handoff_out = (
                    str(st_att.get("settlement_mode") or "") == "handoff_estimated"
                    or str(st_att.get("end_reason") or "").strip().lower() == "handed_off"
                    or str(lg_att.get("settlement_mode") or "") == "handoff_estimated"
                )
                is_handoff_in = bool(st_att.get("reused_vm_from"))
                if is_handoff_in:
                    # Warm-VM reuse has 0 queue wait and un-settled start balance -> never distort queue or billing stats
                    queue_wait_s = None

                nvidia_smi = st_att.get("nvidia_smi_name")
                gpu_hours = lg_att.get("wall_hours")
                if gpu_hours is None and st_att.get("acquired_at") and st_att.get("released_at"):
                    try:
                        gpu_hours = round(
                            max(0.0, (parse_iso_utc(st_att["released_at"]) - parse_iso_utc(st_att["acquired_at"])).total_seconds())
                            / 3600.0,
                            6,
                        )
                    except ValueError:
                        gpu_hours = None

                if is_handoff_out or is_handoff_in:
                    cu_burned = None
                    cu_per_hr = None
                    settled_flag = False
                else:
                    cu_burned = lg_att.get("consumed")
                    if cu_burned is None and st_att.get("cu_before") is not None and st_att.get("cu_after") is not None:
                        cu_burned = round(max(0.0, float(st_att["cu_before"]) - float(st_att["cu_after"])), 4)

                    cu_per_hr = lg_att.get("actual_cu_per_hr")
                    if cu_per_hr is None and cu_burned is not None and gpu_hours and float(gpu_hours) > 0:
                        cu_per_hr = round(float(cu_burned) / float(gpu_hours), 4)

                    settled_flag = (att_num in settled_attempts) or (st_att.get("cu_after") is not None)

                official_rate = None if is_handoff_in else (lg_att.get("official_rate_per_hr") or st_att.get("official_rate_per_hr"))
                contaminated_flag = bool(lg_att.get("contaminated") or (state_data.get("cu") or {}).get("contaminated"))

                raw_outcome = str(st_att.get("end_reason") or "").strip().lower()
                if raw_outcome not in VALID_OUTCOMES:
                    st_final = str(state_data.get("state") or "").strip().lower()
                    raw_outcome = st_final if st_final in VALID_OUTCOMES else "acquired"

                to_import.append(
                    {
                        "ts": ts,
                        "run_key": run_key,
                        "attempt": att_num,
                        "gpu": gpu,
                        "nvidia_smi": nvidia_smi,
                        "requested_gpus": requested_gpus,
                        "unlock_s": 0.0,
                        "queue_wait_s": queue_wait_s,
                        "censored": False,
                        "gpu_hours": gpu_hours,
                        "cu_burned": cu_burned,
                        "cu_per_hr": cu_per_hr,
                        "official_rate_per_hr": official_rate,
                        "settled": settled_flag,
                        "contaminated": contaminated_flag,
                        "outcome": raw_outcome,
                    }
                )

    imported, total_after = upsert_telemetry_batch(state_root, to_import, now=now)
    final_records = read_telemetry_records(telemetry_path(state_root))
    per_gpu_counts: dict[str, int] = {}
    for rec in final_records:
        per_gpu_counts[rec["gpu"]] = per_gpu_counts.get(rec["gpu"], 0) + 1

    return {
        "runs_scanned": runs_scanned,
        "records_imported": imported,
        "records_total": total_after,
        "per_gpu_counts": per_gpu_counts,
        "path": str(telemetry_path(state_root)),
    }
