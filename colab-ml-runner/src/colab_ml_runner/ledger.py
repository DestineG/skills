"""Append-only CU ledger, settle polling, contamination tracking, and budget circuit-breaker."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from colab_ml_runner.state import parse_iso_utc, utc_now_iso


@dataclass(frozen=True)
class BudgetDecision:
    consumed: float
    budget: float
    ratio: float
    action: str  # "ok" | "soft_stop" | "hard_abort"


class CULedger:
    """Manages `runs/<run_key>/cu_ledger.jsonl` (append-only) and CU accounting."""

    def __init__(self, ledger_path: Path, run_key: str) -> None:
        self.ledger_path = ledger_path
        self.run_key = run_key
        self.contaminated: bool = False
        self._load_existing_flags()

    def _load_existing_flags(self) -> None:
        if not self.ledger_path.is_file():
            return
        for ev in self.read_events():
            if ev.get("contaminated"):
                self.contaminated = True

    def append(
        self,
        event: str,
        *,
        attempt: int = 0,
        session: str | None = None,
        gpu: str | None = None,
        balance: float | None = None,
        rate_per_hr: float | None = None,
        active_assignments: int | None = None,
        own_sessions: int = 1,
        unstoppable_orphans: list[Any] | None = None,
        note: str = "",
        ts: str | None = None,
    ) -> dict[str, Any]:
        """Append one ledger event and update contamination status."""
        if active_assignments is not None and active_assignments > own_sessions:
            self.contaminated = True
        if unstoppable_orphans:
            self.contaminated = True

        record: dict[str, Any] = {
            "ts": ts or utc_now_iso(),
            "run_key": self.run_key,
            "attempt": int(attempt),
            "event": event,
            "session": session,
            "gpu": gpu,
            "balance": float(balance) if balance is not None else None,
            "rate_per_hr": float(rate_per_hr) if rate_per_hr is not None else None,
            "active_assignments": int(active_assignments) if active_assignments is not None else None,
            "contaminated": self.contaminated,
            "note": note,
        }
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def read_events(self) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        events: list[dict[str, Any]] = []
        for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                events.append(json.loads(line))
        return events

    def mark_contaminated(self, *, attempt: int = 0, note: str = "external session detected") -> None:
        self.contaminated = True
        self.append("budget_check", attempt=attempt, own_sessions=0, active_assignments=1, note=note)

    def summarize_attempts(self) -> list[dict[str, Any]]:
        """Compute per-attempt before/official/after/actual CU metrics."""
        events = self.read_events()
        by_attempt: dict[int, list[dict[str, Any]]] = {}
        for ev in events:
            att = int(ev.get("attempt", 0))
            if att <= 0:
                continue
            by_attempt.setdefault(att, []).append(ev)

        summaries: list[dict[str, Any]] = []
        for att in sorted(by_attempt):
            evs = by_attempt[att]
            cu_before: float | None = None
            cu_after: float | None = None
            official_rate: float | None = None
            acquired_ts: str | None = None
            stopped_ts: str | None = None
            gpu: str | None = None
            session: str | None = None
            contaminated = self.contaminated

            for ev in evs:
                if ev.get("contaminated"):
                    contaminated = True
                if ev.get("gpu") and not gpu:
                    gpu = ev["gpu"]
                if ev.get("session") and not session:
                    session = ev["session"]
                etype = ev.get("event")
                bal = ev.get("balance")
                rate = ev.get("rate_per_hr")

                if etype == "acquire_start" and cu_before is None and bal is not None:
                    cu_before = float(bal)
                elif etype == "acquired":
                    if acquired_ts is None:
                        acquired_ts = ev["ts"]
                    if cu_before is None and bal is not None:
                        cu_before = float(bal)
                if acquired_ts is not None and official_rate is None and rate is not None and float(rate) > 0:
                    official_rate = float(rate)
                if etype == "stopped":
                    stopped_ts = ev["ts"]
                if etype == "settled" and bal is not None:
                    cu_after = float(bal)
                    if stopped_ts is None:
                        stopped_ts = ev["ts"]

            consumed: float | None = None
            if cu_before is not None and cu_after is not None:
                consumed = round(max(0.0, cu_before - cu_after), 4)

            wall_hours: float | None = None
            if acquired_ts and stopped_ts:
                dt_s = max(0.0, (parse_iso_utc(stopped_ts) - parse_iso_utc(acquired_ts)).total_seconds())
                wall_hours = round(dt_s / 3600.0, 6)

            actual_rate: float | None = None
            if consumed is not None and wall_hours and wall_hours > 0:
                actual_rate = round(consumed / wall_hours, 4)

            delta_pct: float | None = None
            if actual_rate is not None and official_rate and official_rate > 0:
                delta_pct = round(((actual_rate - official_rate) / official_rate) * 100.0, 2)

            summaries.append(
                {
                    "attempt": att,
                    "session": session,
                    "gpu": gpu,
                    "before": cu_before,
                    "after": cu_after,
                    "consumed": consumed,
                    "wall_hours": wall_hours,
                    "official_rate_per_hr": official_rate,
                    "actual_cu_per_hr": actual_rate,
                    "delta_pct": delta_pct,
                    "contaminated": contaminated,
                }
            )
        return summaries

    def summarize_total(self) -> dict[str, Any]:
        """Aggregate CU summary across all attempts for manifest.json."""
        attempts = self.summarize_attempts()
        if not attempts:
            return {
                "before": None,
                "after": None,
                "consumed": 0.0,
                "wall_hours": 0.0,
                "official_rate_per_hr": None,
                "actual_cu_per_hr": None,
                "delta_pct": None,
                "contaminated": self.contaminated,
            }
        before = attempts[0]["before"]
        after = attempts[-1]["after"]
        consumed = round(sum(a["consumed"] or 0.0 for a in attempts), 4)
        wall_hours = round(sum(a["wall_hours"] or 0.0 for a in attempts), 6)
        official_rates = [a["official_rate_per_hr"] for a in attempts if a["official_rate_per_hr"]]
        official_rate = round(sum(official_rates) / len(official_rates), 4) if official_rates else None
        actual_rate = round(consumed / wall_hours, 4) if wall_hours > 0 else None
        delta_pct = (
            round(((actual_rate - official_rate) / official_rate) * 100.0, 2)
            if (actual_rate is not None and official_rate and official_rate > 0)
            else None
        )
        contaminated = self.contaminated or any(a["contaminated"] for a in attempts)
        return {
            "before": before,
            "after": after,
            "consumed": consumed,
            "wall_hours": wall_hours,
            "official_rate_per_hr": official_rate,
            "actual_cu_per_hr": actual_rate,
            "delta_pct": delta_pct,
            "contaminated": contaminated,
        }


def evaluate_budget(
    *,
    cu_budget: float,
    balance_start: float | None,
    balance_now: float | None,
    rate_per_hr: float | None,
    elapsed_hours: float,
    prior_consumed: float = 0.0,
) -> BudgetDecision:
    """Evaluate CU budget circuit breaker (§6.8).

    consumed = prior_consumed + max(balance_delta, rate * elapsed_hours)
    - >= 100% -> hard_abort
    - >= 95%  -> soft_stop (touch STOP + grace wait)
    - < 95%   -> ok
    """
    bal_delta = 0.0
    if balance_start is not None and balance_now is not None:
        bal_delta = max(0.0, balance_start - balance_now)
    rate_est = max(0.0, (rate_per_hr or 0.0) * max(0.0, elapsed_hours))
    consumed = round(prior_consumed + max(bal_delta, rate_est), 4)
    ratio = consumed / cu_budget if cu_budget > 0 else 1.0
    if ratio >= 1.0:
        action = "hard_abort"
    elif ratio >= 0.95:
        action = "soft_stop"
    else:
        action = "ok"
    return BudgetDecision(consumed=consumed, budget=cu_budget, ratio=round(ratio, 4), action=action)


def settle_usage(
    get_usage_fn: Callable[[], dict[str, Any]],
    *,
    poll_interval_s: float = 60.0,
    min_stable_s: float = 60.0,
    max_wait_s: float = 600.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Wait until rate_per_hr == 0.0 and two readings >= min_stable_s apart have equal balance."""
    start = clock_fn()
    last_zero_balance: float | None = None
    last_zero_t: float | None = None
    last_usage: dict[str, Any] = {}

    while True:
        usage = get_usage_fn()
        last_usage = usage
        rate = float(usage.get("rate_per_hr") or 0.0)
        balance = float(usage.get("balance") or 0.0)
        now = clock_fn()

        if rate == 0.0:
            if last_zero_balance is not None and last_zero_t is not None:
                if abs(balance - last_zero_balance) < 1e-6 and (now - last_zero_t) >= min_stable_s:
                    return {**usage, "settled": True, "waited_s": round(now - start, 2)}
                if abs(balance - last_zero_balance) >= 1e-6:
                    last_zero_balance = balance
                    last_zero_t = now
            else:
                last_zero_balance = balance
                last_zero_t = now
        else:
            last_zero_balance = None
            last_zero_t = None

        if (now - start) >= max_wait_s:
            return {**last_usage, "settled": False, "waited_s": round(now - start, 2)}

        remaining = max_wait_s - (now - start)
        sleep_fn(min(poll_interval_s, max(0.0, remaining)))
