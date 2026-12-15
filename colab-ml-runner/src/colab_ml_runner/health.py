"""Runtime step health monitoring: CPU stall, chatty GPU-idle, and host RAM pressure detection.

Designed to prevent silent single-core CPU hangs and OOM blowups on GPU VMs without false-killing
legitimate multi-core cache builds or brief CPU phases:

- ``cpu_stall``: GPU-bound step (excluding ``preprocess`` and startup ``stall_grace_min``) where
  ``gpu_util < 5%`` AND both ``log_bytes`` and optional ``$MLR_PROGRESS_FILE`` are silent AND
  instantaneous 30s-differential process-tree CPU <= 130% (<= 1.3 cores, covering both 0% deadlocks
  and 100% single-core Python loops while sparing multi-core ``ProcessPoolExecutor`` builds).
- ``gpu_idle_chatty``: GPU-bound step (after startup grace) where ``gpu_util < 5%`` continuously
  for ``gpu_idle_warn_min`` even when stdout/progress is moving or multi-core CPU/BLAS is busy
  (warn-only, never auto-kills).
- ``ram_high``: Any step where host RAM ``used_pct >= ram_warn_pct`` (or ``avail_mb < 4096``)
  for 2 consecutive polls, surfacing both ``pg_rss_mb`` and ``shm_used_mb`` before Linux OOM SIGKILL
  (warn-only, never auto-kills).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from colab_ml_runner.guards import redact_text_secrets
from colab_ml_runner.state import utc_now_iso

ALERT_CPU_STALL = "cpu_stall"
ALERT_GPU_IDLE_CHATTY = "gpu_idle_chatty"
ALERT_RAM_HIGH = "ram_high"
KNOWN_ALERT_CODES: frozenset[str] = frozenset({ALERT_CPU_STALL, ALERT_GPU_IDLE_CHATTY, ALERT_RAM_HIGH})

STALL_ACTIONS: tuple[str, ...] = ("warn", "hold", "kill")
DEFAULT_STALL_ACTION = "warn"
DEFAULT_STALL_TIMEOUT_MIN = 15.0
DEFAULT_STALL_WARN_MIN = 10.0
DEFAULT_GPU_IDLE_WARN_MIN = 20.0
DEFAULT_STALL_GRACE_MIN = 10.0
DEFAULT_RAM_WARN_PCT = 85.0
DEFAULT_RAM_AVAIL_WARN_MB = 4096.0
DEFAULT_CPU_STALL_MAX_PCT = 130.0
GPU_IDLE_UTIL_THRESHOLD = 5.0
MAX_STATE_ALERTS = 50


@dataclass
class HealthDecision:
    alerts: list[dict[str, Any]] = field(default_factory=list)
    trigger_action: str | None = None  # "hold" | "kill" | None
    trigger_reason: str | None = None
    pg_cpu_pct: float | None = None


def append_state_alert(
    state_data: dict[str, Any],
    alert: Mapping[str, Any],
    *,
    max_alerts: int = MAX_STATE_ALERTS,
) -> dict[str, Any]:
    """Persist *alert* into ``run_state['current']['alerts']`` with monotonic ``seq`` and bounded length."""
    cur = state_data.get("current")
    if not isinstance(cur, dict):
        cur = {}
        state_data["current"] = cur
    seq = int(cur.get("alert_seq") or 0) + 1
    cur["alert_seq"] = seq
    entry = dict(alert)
    entry["seq"] = seq
    entry.setdefault("ts", utc_now_iso())
    alerts_list = cur.get("alerts")
    if not isinstance(alerts_list, list):
        alerts_list = []
    alerts_list.append(entry)
    cap = max(1, int(max_alerts))
    if len(alerts_list) > cap:
        alerts_list = alerts_list[-cap:]
    cur["alerts"] = alerts_list
    return entry


class StepHealthMonitor:
    """Stateful per-step-attempt monitor evaluating zero-RPC ``job_progress`` telemetry."""

    def __init__(
        self,
        *,
        step_id: str,
        step_kind: str,
        gpu: str,
        start_mono: float,
        attempt: int = 1,
        stall_action: str = DEFAULT_STALL_ACTION,
        stall_timeout_min: float = DEFAULT_STALL_TIMEOUT_MIN,
        stall_warn_min: float = DEFAULT_STALL_WARN_MIN,
        gpu_idle_warn_min: float = DEFAULT_GPU_IDLE_WARN_MIN,
        stall_grace_min: float = DEFAULT_STALL_GRACE_MIN,
        ram_warn_pct: float = DEFAULT_RAM_WARN_PCT,
        ram_avail_warn_mb: float = DEFAULT_RAM_AVAIL_WARN_MB,
        cpu_stall_max_pct: float = DEFAULT_CPU_STALL_MAX_PCT,
    ) -> None:
        self.step_id = str(step_id)
        self.step_kind = str(step_kind)
        self.gpu = str(gpu or "CPU").strip()
        self.start_mono = float(start_mono)
        self.attempt = int(attempt)
        self.stall_action = str(stall_action or DEFAULT_STALL_ACTION)
        self.stall_timeout_s = max(0.0, float(stall_timeout_min) * 60.0)
        self.stall_warn_s = max(0.0, float(stall_warn_min) * 60.0)
        self.gpu_idle_warn_s = max(0.0, float(gpu_idle_warn_min) * 60.0)
        self.stall_grace_s = max(0.0, float(stall_grace_min) * 60.0)
        self.ram_warn_pct = float(ram_warn_pct)
        self.ram_avail_warn_mb = float(ram_avail_warn_mb)
        self.cpu_stall_max_pct = float(cpu_stall_max_pct)

        # Activity trackers
        self._prev_log_bytes: int | None = None
        self._prev_log_tail: str | None = None
        self._last_log_change_mono: float = self.start_mono
        self._seen_progress: bool = False
        self._prev_prog_sig: str | None = None
        self._prev_prog_mtime_age: float | None = None
        self._last_prog_change_mono: float = self.start_mono

        # Instantaneous 30s differential CPU% tracker
        self._prev_pg_cpu_s: float | None = None
        self._prev_sample_t: float | None = None
        self._last_pg_cpu_pct: float | None = None

        # Streak & rate-limit state
        self._gpu_idle_since_mono: float | None = None
        self._cpu_stall_since_mono: float | None = None
        self._ram_high_streak: int = 0
        self._last_alert_mono: dict[str, float] = {}
        self._stall_critical_emitted: bool = False

    @property
    def is_gpu_monitored(self) -> bool:
        return self.step_kind != "preprocess" and self.gpu.upper() != "CPU"

    def _update_activity(self, prog: Mapping[str, Any], now_mono: float, log_tail: str) -> tuple[float, bool]:
        """Update stdout and optional progress.json silence trackers; return ``(silent_s, had_activity)``."""
        had_activity = False

        raw_lb = prog.get("log_bytes")
        raw_lage = prog.get("log_mtime_age_s")
        if isinstance(raw_lb, (int, float)) and not isinstance(raw_lb, bool):
            lb = int(raw_lb)
            if self._prev_log_bytes is None:
                self._prev_log_bytes = lb
                if isinstance(raw_lage, (int, float)) and not isinstance(raw_lage, bool) and raw_lage >= 0:
                    self._last_log_change_mono = now_mono - float(raw_lage)
                else:
                    self._last_log_change_mono = now_mono
            elif lb != self._prev_log_bytes:
                self._prev_log_bytes = lb
                self._last_log_change_mono = now_mono
                had_activity = True
        else:
            # Backward-compat fallback for mocks omitting log_bytes
            if self._prev_log_tail is None:
                self._prev_log_tail = log_tail
                self._last_log_change_mono = now_mono
            elif log_tail and log_tail != self._prev_log_tail:
                self._prev_log_tail = log_tail
                self._last_log_change_mono = now_mono
                had_activity = True

        raw_prog = prog.get("progress")
        raw_page = prog.get("progress_mtime_age_s")
        prog_sig: str | None = None
        if isinstance(raw_prog, Mapping):
            try:
                prog_sig = json.dumps(raw_prog, sort_keys=True, ensure_ascii=False)
            except Exception:
                prog_sig = str(raw_prog)
        has_page = isinstance(raw_page, (int, float)) and not isinstance(raw_page, bool) and raw_page >= 0

        if prog_sig is not None or has_page:
            if not self._seen_progress:
                self._seen_progress = True
                self._prev_prog_sig = prog_sig
                self._prev_prog_mtime_age = float(raw_page) if has_page else None
                if has_page:
                    self._last_prog_change_mono = now_mono - float(raw_page)
                else:
                    self._last_prog_change_mono = now_mono
            else:
                prog_changed = False
                if prog_sig is not None and prog_sig != self._prev_prog_sig:
                    prog_changed = True
                elif (
                    has_page
                    and self._prev_prog_mtime_age is not None
                    and float(raw_page) < self._prev_prog_mtime_age - 1.0
                ):
                    prog_changed = True
                if prog_changed:
                    self._prev_prog_sig = prog_sig
                    self._last_prog_change_mono = (now_mono - float(raw_page)) if has_page else now_mono
                    had_activity = True
                if has_page:
                    self._prev_prog_mtime_age = float(raw_page)

        log_silent_s = max(0.0, now_mono - self._last_log_change_mono)
        if self._seen_progress:
            prog_silent_s = max(0.0, now_mono - self._last_prog_change_mono)
            silent_s = min(log_silent_s, prog_silent_s)
        else:
            silent_s = log_silent_s
        return silent_s, had_activity

    def _update_cpu_pct(self, prog: Mapping[str, Any], now_mono: float) -> tuple[float | None, bool]:
        """Compute instantaneous differential CPU% from adjacent ``pg_cpu_s`` samples.

        Returns ``(inst_cpu_pct, skip_cpu_judgment)`` where ``skip_cpu_judgment`` is True when
        ``pg_cpu_s`` is reported by the VM but this sample cannot yield a valid non-negative delta
        (first sample or child process exit causing ``delta < 0``).
        """
        raw_cpu = prog.get("pg_cpu_s")
        if not isinstance(raw_cpu, (int, float)) or isinstance(raw_cpu, bool):
            return None, False

        cpu_s = float(raw_cpu)
        raw_mono = prog.get("sample_mono_s")
        sample_t = (
            float(raw_mono)
            if isinstance(raw_mono, (int, float)) and not isinstance(raw_mono, bool)
            else now_mono
        )

        if self._prev_pg_cpu_s is None or self._prev_sample_t is None:
            self._prev_pg_cpu_s = cpu_s
            self._prev_sample_t = sample_t
            return None, True

        dt = sample_t - self._prev_sample_t
        dcpu = cpu_s - self._prev_pg_cpu_s
        self._prev_pg_cpu_s = cpu_s
        self._prev_sample_t = sample_t

        if dt <= 0.5 or dcpu < 0.0:
            # Child exit or zero/negative clock delta -> skip CPU% judgment on this tick
            return None, True

        inst = round(100.0 * dcpu / dt, 1)
        self._last_pg_cpu_pct = inst
        return inst, False

    def _can_emit(self, key: str, now_mono: float, cooldown_s: float) -> bool:
        prev = self._last_alert_mono.get(key)
        if prev is None or (now_mono - prev) >= cooldown_s:
            self._last_alert_mono[key] = now_mono
            return True
        return False

    def observe(
        self,
        prog: Mapping[str, Any],
        *,
        now_mono: float,
        log_tail: str = "",
    ) -> HealthDecision:
        """Process one ``job_progress`` sample and return emitted alerts and optional stall action."""
        decision = HealthDecision()
        silent_s, had_activity = self._update_activity(prog, now_mono, log_tail)
        inst_cpu_pct, skip_cpu = self._update_cpu_pct(prog, now_mono)
        decision.pg_cpu_pct = inst_cpu_pct if inst_cpu_pct is not None else self._last_pg_cpu_pct

        gpu_d = prog.get("gpu")
        gpu_util: float | None = None
        vram_used_mb: float | None = None
        if isinstance(gpu_d, Mapping):
            raw_u = gpu_d.get("util")
            if isinstance(raw_u, (int, float)) and not isinstance(raw_u, bool):
                gpu_util = float(raw_u)
            raw_m = gpu_d.get("mem_used")
            if isinstance(raw_m, (int, float)) and not isinstance(raw_m, bool):
                vram_used_mb = float(raw_m)

        host_ram = prog.get("host_ram") if isinstance(prog.get("host_ram"), Mapping) else None
        pg_rss_mb = (
            float(prog["pg_rss_mb"])
            if isinstance(prog.get("pg_rss_mb"), (int, float)) and not isinstance(prog.get("pg_rss_mb"), bool)
            else None
        )
        redacted_tail = redact_text_secrets(log_tail or "")[-400:].strip()

        def _base_telemetry() -> dict[str, Any]:
            t: dict[str, Any] = {
                "gpu": self.gpu,
                "gpu_util": gpu_util,
                "vram_used_mb": vram_used_mb,
                "silent_s": round(silent_s, 1),
                "pg_cpu_pct": decision.pg_cpu_pct,
                "pg_rss_mb": pg_rss_mb,
                "step_elapsed_s": round(max(0.0, now_mono - self.start_mono), 1),
            }
            if host_ram is not None:
                t["ram_used_pct"] = host_ram.get("used_pct")
                t["ram_avail_mb"] = host_ram.get("avail_mb")
                t["ram_total_mb"] = host_ram.get("total_mb")
                t["shm_used_mb"] = host_ram.get("shm_used_mb")
            if isinstance(prog.get("progress"), Mapping):
                t["progress"] = dict(prog["progress"])
            return t

        # 1. Host RAM high pressure (ALL steps, no startup grace — warn before Linux OOM SIGKILL)
        if host_ram is not None:
            raw_pct = host_ram.get("used_pct")
            raw_avail = host_ram.get("avail_mb")
            pct_val = float(raw_pct) if isinstance(raw_pct, (int, float)) and not isinstance(raw_pct, bool) else None
            avail_val = (
                float(raw_avail) if isinstance(raw_avail, (int, float)) and not isinstance(raw_avail, bool) else None
            )
            is_high = (pct_val is not None and pct_val >= self.ram_warn_pct) or (
                avail_val is not None and avail_val < self.ram_avail_warn_mb
            )
            if is_high:
                self._ram_high_streak += 1
                if self._ram_high_streak >= 2 and self._can_emit(ALERT_RAM_HIGH, now_mono, 300.0):
                    shm_str = (
                        f", shm={host_ram.get('shm_used_mb')}MB"
                        if host_ram.get("shm_used_mb") is not None
                        else ""
                    )
                    rss_str = f", pg_rss={pg_rss_mb}MB" if pg_rss_mb is not None else ""
                    decision.alerts.append(
                        {
                            "code": ALERT_RAM_HIGH,
                            "severity": "warning",
                            "step_id": self.step_id,
                            "attempt": self.attempt,
                            "action": "warn",
                            "message": (
                                f"High host RAM pressure on step '{self.step_id}': "
                                f"used={pct_val}% (avail={avail_val}MB{rss_str}{shm_str})"
                            ),
                            "telemetry": {**_base_telemetry(), "ram_high_streak": self._ram_high_streak},
                            "log_tail": redacted_tail,
                        }
                    )
            else:
                self._ram_high_streak = 0

        # 2. GPU-bound stall & chatty-idle checks (skip preprocess / CPU VMs and startup grace window)
        if not self.is_gpu_monitored:
            return decision

        step_elapsed_s = max(0.0, now_mono - self.start_mono)
        if gpu_util is None or gpu_util >= GPU_IDLE_UTIL_THRESHOLD or step_elapsed_s < self.stall_grace_s:
            self._gpu_idle_since_mono = None
            self._cpu_stall_since_mono = None
            return decision

        if self._gpu_idle_since_mono is None:
            self._gpu_idle_since_mono = now_mono

        # Update cpu_stall streak (requires silence + low instantaneous CPU%)
        if had_activity or silent_s <= 0.0:
            self._cpu_stall_since_mono = None
        elif not skip_cpu:
            if inst_cpu_pct is not None and inst_cpu_pct > self.cpu_stall_max_pct:
                # Multi-core CPU work (e.g. ProcessPool cache build) -> not a single-core stall
                self._cpu_stall_since_mono = None
            else:
                if self._cpu_stall_since_mono is None:
                    self._cpu_stall_since_mono = now_mono

        stall_dur_s = (
            min(max(0.0, now_mono - self._cpu_stall_since_mono), silent_s)
            if self._cpu_stall_since_mono is not None
            else 0.0
        )
        gpu_idle_s = max(0.0, now_mono - self._gpu_idle_since_mono)

        emitted_cpu_stall = False
        if not skip_cpu and self._cpu_stall_since_mono is not None:
            if self.stall_timeout_s > 0 and stall_dur_s >= self.stall_timeout_s:
                cooldown = max(300.0, self.stall_warn_s)
                if self.stall_action in ("hold", "kill") or self._can_emit("cpu_stall_crit", now_mono, cooldown):
                    self._stall_critical_emitted = True
                    emitted_cpu_stall = True
                    msg = (
                        f"CPU stall on GPU step '{self.step_id}' ({self.gpu}): "
                        f"gpu_util={gpu_util:.1f}% (<5%), silent={silent_s:.0f}s, "
                        f"pg_cpu={decision.pg_cpu_pct}% (<={self.cpu_stall_max_pct:.0f}%) "
                        f"for {stall_dur_s / 60.0:.1f}m (action={self.stall_action})"
                    )
                    decision.alerts.append(
                        {
                            "code": ALERT_CPU_STALL,
                            "severity": "critical",
                            "step_id": self.step_id,
                            "attempt": self.attempt,
                            "action": self.stall_action,
                            "message": msg,
                            "telemetry": {**_base_telemetry(), "stall_s": round(stall_dur_s, 1)},
                            "log_tail": redacted_tail,
                        }
                    )
                    if self.stall_action in ("hold", "kill"):
                        decision.trigger_action = self.stall_action
                        decision.trigger_reason = msg
            elif self.stall_warn_s > 0 and stall_dur_s >= self.stall_warn_s:
                if self._can_emit("cpu_stall_warn", now_mono, max(300.0, self.stall_warn_s)):
                    emitted_cpu_stall = True
                    decision.alerts.append(
                        {
                            "code": ALERT_CPU_STALL,
                            "severity": "warning",
                            "step_id": self.step_id,
                            "attempt": self.attempt,
                            "action": "warn",
                            "message": (
                                f"Possible CPU stall on GPU step '{self.step_id}' ({self.gpu}): "
                                f"gpu_util={gpu_util:.1f}% (<5%), silent={silent_s:.0f}s, "
                                f"pg_cpu={decision.pg_cpu_pct}% for {stall_dur_s / 60.0:.1f}m"
                            ),
                            "telemetry": {**_base_telemetry(), "stall_s": round(stall_dur_s, 1)},
                            "log_tail": redacted_tail,
                        }
                    )

        # 3. Chatty / multi-core GPU-idle waste (warn-only; never fires if cpu_stall already active)
        if (
            not emitted_cpu_stall
            and self.gpu_idle_warn_s > 0
            and gpu_idle_s >= self.gpu_idle_warn_s
            and (self.stall_warn_s <= 0 or stall_dur_s < self.stall_warn_s)
            and (self.stall_timeout_s <= 0 or stall_dur_s < self.stall_timeout_s)
        ):
            if self._can_emit(ALERT_GPU_IDLE_CHATTY, now_mono, 900.0):
                decision.alerts.append(
                    {
                        "code": ALERT_GPU_IDLE_CHATTY,
                        "severity": "warning",
                        "step_id": self.step_id,
                        "attempt": self.attempt,
                        "action": "warn",
                        "message": (
                            f"GPU idle ({gpu_util:.1f}% < 5%) for {gpu_idle_s / 60.0:.1f}m on step '{self.step_id}' "
                            f"({self.gpu}) while stdout/CPU remains active (pg_cpu={decision.pg_cpu_pct}%); "
                            "inspect for CPU/BLAS bottleneck"
                        ),
                        "telemetry": {**_base_telemetry(), "gpu_idle_s": round(gpu_idle_s, 1)},
                        "log_tail": redacted_tail,
                    }
                )

        return decision
