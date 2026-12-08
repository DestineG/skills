"""Unified ExitCode (0-10), ErrorClass, RunnerError, and JSON output helpers."""

from __future__ import annotations

import json
import sys
from enum import Enum, IntEnum
from typing import Any


class ExitCode(IntEnum):
    OK = 0
    UNKNOWN = 1
    USAGE = 2
    AUTH = 3
    UNAVAILABLE = 4
    NOT_FOUND = 5
    TRANSIENT = 6
    INTEGRITY = 7
    GUARDRAIL = 8
    BUDGET = 9
    WAIT_TIMEOUT = 10


class ErrorClass(str, Enum):
    UNKNOWN = "UNKNOWN"
    USAGE = "USAGE"
    AUTH = "AUTH"
    UNAVAILABLE = "UNAVAILABLE"
    NOT_FOUND = "NOT_FOUND"
    TRANSIENT = "TRANSIENT"
    INTEGRITY = "INTEGRITY"
    GUARDRAIL = "GUARDRAIL"
    BUDGET = "BUDGET"
    WAIT_TIMEOUT = "WAIT_TIMEOUT"


ERROR_CLASS_TO_EXIT: dict[ErrorClass, ExitCode] = {
    ErrorClass.UNKNOWN: ExitCode.UNKNOWN,
    ErrorClass.USAGE: ExitCode.USAGE,
    ErrorClass.AUTH: ExitCode.AUTH,
    ErrorClass.UNAVAILABLE: ExitCode.UNAVAILABLE,
    ErrorClass.NOT_FOUND: ExitCode.NOT_FOUND,
    ErrorClass.TRANSIENT: ExitCode.TRANSIENT,
    ErrorClass.INTEGRITY: ExitCode.INTEGRITY,
    ErrorClass.GUARDRAIL: ExitCode.GUARDRAIL,
    ErrorClass.BUDGET: ExitCode.BUDGET,
    ErrorClass.WAIT_TIMEOUT: ExitCode.WAIT_TIMEOUT,
}


EXIT_TO_ERROR_CLASS: dict[int, ErrorClass] = {
    int(v): k for k, v in ERROR_CLASS_TO_EXIT.items()
}


class RunnerError(Exception):
    """Structured error carrying ErrorClass, ExitCode, retryable flag, and optional details."""

    def __init__(
        self,
        error_class: ErrorClass | str,
        message: str,
        *,
        exit_code: ExitCode | int | None = None,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if isinstance(error_class, str):
            try:
                error_class = ErrorClass(error_class)
            except ValueError:
                error_class = ErrorClass.UNKNOWN
        self.error_class: ErrorClass = error_class
        self.message: str = message
        self.exit_code: ExitCode = (
            ExitCode(exit_code)
            if exit_code is not None
            else ERROR_CLASS_TO_EXIT.get(error_class, ExitCode.UNKNOWN)
        )
        self.retryable: bool = retryable
        self.details: dict[str, Any] = details or {}


class InvalidTransitionError(RunnerError):
    """Raised when an illegal state machine transition is attempted."""

    def __init__(self, src: str, dst: str) -> None:
        super().__init__(
            ErrorClass.GUARDRAIL,
            f"Illegal state transition: {src} -> {dst}",
            exit_code=ExitCode.GUARDRAIL,
            retryable=False,
            details={"from": src, "to": dst},
        )


def make_success_payload(cmd: str, data: dict[str, Any], duration_s: float) -> dict[str, Any]:
    return {
        "ok": True,
        "cmd": cmd,
        "data": data,
        "duration_s": round(duration_s, 3),
    }


def make_error_payload(
    cmd: str,
    error_class: ErrorClass | str,
    message: str,
    retryable: bool = False,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cls_str = error_class.value if isinstance(error_class, ErrorClass) else str(error_class)
    payload: dict[str, Any] = {
        "ok": False,
        "cmd": cmd,
        "error": {
            "class": cls_str,
            "message": message,
            "retryable": retryable,
        },
    }
    if data:
        payload["data"] = data
    return payload


def emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
