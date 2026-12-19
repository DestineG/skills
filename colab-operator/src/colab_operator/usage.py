"""Parse `colab usage` output into structured compute-unit metrics."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from colab_operator.colab import ColabResult, run_colab
from colab_operator.config import OperatorConfig
from colab_operator.errors import ErrorClass, ExitCode, OperatorError, classify_error

_BALANCE_RE = re.compile(
    r"^\s*Current\s+balance\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*(?:compute\s+units?)?\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_RATE_RE = re.compile(
    r"^\s*Usage\s+rate\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*(?:compute\s+units?)?\s*/\s*hr\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_ACTIVE_RE = re.compile(
    r"^\s*Active\s+assignments\s*:\s*([0-9]+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_USAGE_WARNING_RE = re.compile(r"failed\s+to\s+fetch\s+compute-unit\s+info", re.IGNORECASE)


@dataclass(frozen=True)
class UsageInfo:
    """Parsed account-wide Colab compute unit usage."""

    balance: float
    rate_per_hr: float
    active_assignments: int
    ts: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "balance": self.balance,
            "rate_per_hr": self.rate_per_hr,
            "active_assignments": self.active_assignments,
            "ts": self.ts,
        }


def parse_usage(text: str, *, ts: str | None = None) -> UsageInfo:
    """Strictly parse `colab usage` output.

    - Recognizes `[colab] Warning: failed to fetch compute-unit info: ...` and classifies it
      as AUTH (if underlying auth error) or TRANSIENT.
    - Raises OperatorError(UNKNOWN) on missing or malformed fields without guessing.
    """
    raw = text or ""

    if _USAGE_WARNING_RE.search(raw):
        classified = classify_error(raw)
        if classified.error_class == ErrorClass.AUTH:
            raise OperatorError(
                ErrorClass.AUTH,
                classified.message,
                retryable=False,
                exit_code=ExitCode.AUTH,
                raw_output=raw,
            )
        raise OperatorError(
            ErrorClass.TRANSIENT,
            classified.message,
            retryable=True,
            exit_code=ExitCode.TRANSIENT,
            raw_output=raw,
        )

    balance_match = _BALANCE_RE.search(raw)
    rate_match = _RATE_RE.search(raw)
    active_match = _ACTIVE_RE.search(raw)

    missing: list[str] = []
    if not balance_match:
        missing.append("Current balance")
    if not rate_match:
        missing.append("Usage rate")
    if not active_match:
        missing.append("Active assignments")

    if missing:
        raise OperatorError(
            ErrorClass.UNKNOWN,
            f"Failed to parse `colab usage` output (missing/malformed: {', '.join(missing)}). Raw output: {raw.strip()!r}",
            retryable=False,
            raw_output=raw,
        )

    assert balance_match is not None and rate_match is not None and active_match is not None
    try:
        balance = float(balance_match.group(1))
        rate_per_hr = float(rate_match.group(1))
        active_assignments = int(active_match.group(1))
    except ValueError as exc:
        raise OperatorError(
            ErrorClass.UNKNOWN,
            f"Malformed numeric value in `colab usage` output. Raw output: {raw.strip()!r}",
            retryable=False,
            raw_output=raw,
        ) from exc

    timestamp = ts if ts is not None else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return UsageInfo(
        balance=balance,
        rate_per_hr=rate_per_hr,
        active_assignments=active_assignments,
        ts=timestamp,
    )


def get_usage(
    config: OperatorConfig | None = None,
    *,
    timeout_s: float = 60.0,
    retries: int = 2,
    run_fn: Callable[..., ColabResult] = run_colab,
) -> UsageInfo:
    """Execute `colab usage` and return parsed UsageInfo."""
    res = run_fn(["usage"], config=config, timeout_s=timeout_s, retries=retries)
    combined = "\n".join(part for part in (res.stdout, res.stderr) if part)
    return parse_usage(combined)
