"""Subprocess JSON adapter for `colab-operator` (NO Python imports from colab_operator)."""

from __future__ import annotations

import base64
import os
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from colab_ml_runner.adapters.common import SKILLS_ROOT, run_json_skill_cmd

if TYPE_CHECKING:
    from colab_ml_runner.observability import RunObserver

# Cross-layer timeout alignment with `colab-operator`:
# `colab-operator acquire` uses inner `NEW_SESSION_TIMEOUT_S = 660.0s` (+ verification/cleanup overhead),
# so the outer subprocess overhead must strictly exceed 660s + cleanup margin.
OPERATOR_NEW_SESSION_TIMEOUT_S: float = 660.0
ACQUIRE_CLEANUP_MARGIN_S: float = 120.0
ACQUIRE_SUBPROCESS_OVERHEAD_S: float = OPERATOR_NEW_SESSION_TIMEOUT_S + ACQUIRE_CLEANUP_MARGIN_S  # 780.0s
STOP_SUBPROCESS_TIMEOUT_S: float = 240.0


def _parse_duration_s(val: str) -> float:
    s = val.strip().lower()
    if s.endswith("h"):
        return float(s[:-1]) * 3600.0
    if s.endswith("m"):
        return float(s[:-1]) * 60.0
    if s.endswith("s"):
        return float(s[:-1])
    return float(s)


def _resolve_stop_timeout_s(timeout_s: float | None = None, *, retries: int = 5) -> float:
    """Resolve outer subprocess timeout for `colab-operator stop`, clamped to >= 240s + retry budget floor."""
    extra_retries = max(0, int(retries) - 5)
    min_budget = STOP_SUBPROCESS_TIMEOUT_S + extra_retries * 30.0
    resolved = min_budget
    if timeout_s is not None:
        val = float(timeout_s)
        if val > 0:
            resolved = val
    else:
        env_raw = (os.environ.get("COLAB_MLR_STOP_TIMEOUT_S") or "").strip()
        if env_raw:
            try:
                parsed = _parse_duration_s(env_raw)
                if parsed > 0:
                    resolved = parsed
            except ValueError:
                pass
    return max(min_budget, resolved)


class OperatorAdapter:
    """Invokes `uv run --project <colab-operator> colab-operator <cmd> --json`."""

    def __init__(
        self,
        *,
        project_dir: Path | str | None = None,
        proxy: str | None = None,
        auth: str | None = None,
        colab_config: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        observer: "RunObserver | None" = None,
    ) -> None:
        env_dir = os.environ.get("MLR_OPERATOR_PROJECT")
        self.project_dir = Path(project_dir or env_dir or (SKILLS_ROOT / "colab-operator"))
        self.proxy = proxy if proxy is not None else os.environ.get("COLAB_OP_PROXY")
        self.auth = auth if auth is not None else os.environ.get("COLAB_OP_AUTH")
        self.colab_config = colab_config if colab_config is not None else os.environ.get("COLAB_CLI_CONFIG")
        self._runner = runner
        self._observer = observer

    def _base_cmd(self, subcmd: Sequence[str]) -> list[str]:
        cmd = ["uv", "run", "--project", str(self.project_dir), "colab-operator", *subcmd, "--json"]
        if self.proxy:
            cmd.extend(["--proxy", self.proxy])
        if self.auth:
            cmd.extend(["--auth", self.auth])
        if self.colab_config:
            cmd.extend(["--colab-config", self.colab_config])
        return cmd

    def _env_extra(self) -> dict[str, str]:
        extra: dict[str, str] = {}
        if self.proxy:
            extra["COLAB_OP_PROXY"] = self.proxy
        if self.auth:
            extra["COLAB_OP_AUTH"] = self.auth
        if self.colab_config:
            extra["COLAB_CLI_CONFIG"] = self.colab_config
        return extra

    def _call(self, subcmd: Sequence[str], *, timeout_s: float = 600.0) -> dict[str, Any]:
        return run_json_skill_cmd(
            self._base_cmd(subcmd),
            timeout_s=timeout_s,
            env_extra=self._env_extra(),
            runner=self._runner,
            observer=self._observer,
        )

    def doctor(self) -> dict[str, Any]:
        return self._call(["doctor"], timeout_s=120.0)

    def usage(self) -> dict[str, Any]:
        return self._call(["usage"], timeout_s=90.0)

    def sessions(self) -> dict[str, Any]:
        return self._call(["sessions"], timeout_s=90.0)

    def acquire(
        self,
        *,
        session: str,
        priority: Sequence[str],
        high_mem: bool = False,
        max_wait: str = "4h",
        poll: str = "120s",
        report_every: str = "10m",
        max_rate: float | None = None,
        status_file: Path | str | None = None,
        reuse: bool = False,
        unlock: dict[str, float | int] | str | None = None,
        sibling_configs: Sequence[str | Path] | None = None,
        sibling_config_dir: Path | str | None = None,
        sibling_recheck: str | None = None,
        account_lock: Path | str | None = None,
        account_lock_timeout: str | float | int | None = None,
    ) -> dict[str, Any]:
        args = [
            "acquire",
            "-s",
            session,
            "--priority",
            ",".join(priority),
            "--max-wait",
            max_wait,
            "--poll",
            poll,
            "--report-every",
            report_every,
        ]
        if high_mem:
            args.append("--high-mem")
        if max_rate is not None:
            args.extend(["--max-rate", str(max_rate)])
        if status_file is not None:
            args.extend(["--status-file", str(status_file)])
        if reuse:
            args.append("--reuse")
        if unlock:
            if isinstance(unlock, str):
                unlock_str = unlock
            else:
                parts: list[str] = []
                for gpu_name, mins in unlock.items():
                    m_val = float(mins)
                    if m_val <= 0:
                        continue
                    if abs(m_val - round(m_val)) < 1e-6:
                        parts.append(f"{gpu_name.strip().upper()}={int(round(m_val))}m")
                    else:
                        parts.append(f"{gpu_name.strip().upper()}={int(round(m_val * 60))}s")
                unlock_str = ",".join(parts)
            if unlock_str:
                args.extend(["--unlock", unlock_str])
        if sibling_configs:
            for sc in sibling_configs:
                s_str = str(sc).strip()
                if s_str:
                    args.extend(["--sibling-config", s_str])
        if sibling_config_dir is not None and str(sibling_config_dir).strip():
            args.extend(["--sibling-config-dir", str(sibling_config_dir).strip()])
        if sibling_recheck is not None and str(sibling_recheck).strip():
            args.extend(["--sibling-recheck", str(sibling_recheck).strip()])
        if account_lock is not None and str(account_lock).strip():
            args.extend(["--account-lock", str(account_lock).strip()])
        if account_lock_timeout is not None and not isinstance(account_lock_timeout, bool):
            lock_timeout_str = str(account_lock_timeout).strip()
            if lock_timeout_str:
                args.extend(["--account-lock-timeout", lock_timeout_str])
        try:
            wait_s = max(0.0, _parse_duration_s(max_wait))
        except ValueError:
            wait_s = 14400.0
        return self._call(
            args,
            timeout_s=max(ACQUIRE_SUBPROCESS_OVERHEAD_S, wait_s + ACQUIRE_SUBPROCESS_OVERHEAD_S),
        )

    def stop(
        self,
        session: str,
        *,
        verify: bool = True,
        retries: int = 5,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        args = ["stop", "-s", session, "--verify" if verify else "--no-verify", "--retries", str(retries)]
        return self._call(args, timeout_s=_resolve_stop_timeout_s(timeout_s, retries=retries))

    def stop_orphans(
        self,
        *,
        prefix: str,
        exclude: Sequence[str] = (),
        verify: bool = True,
        retries: int = 5,
    ) -> dict[str, Any]:
        args = [
            "stop",
            "--orphans",
            "--prefix",
            prefix,
            "--verify" if verify else "--no-verify",
            "--retries",
            str(retries),
        ]
        for ex in exclude:
            args.extend(["--exclude", ex])
        return self._call(args, timeout_s=300.0)

    def exec_code(self, session: str, code: str, *, timeout: float = 60.0) -> dict[str, Any]:
        args = ["exec", "-s", session, "-c", code, "--timeout", str(timeout)]
        return self._call(args, timeout_s=max(timeout + 60.0, 120.0))

    def exec_file(self, session: str, file_path: Path | str, *, timeout: float = 60.0) -> dict[str, Any]:
        args = ["exec", "-s", session, "-f", str(file_path), "--timeout", str(timeout)]
        return self._call(args, timeout_s=max(timeout + 60.0, 120.0))

    def upload_text_file(self, session: str, remote_path: str, content: str, *, mode: int = 0o755) -> dict[str, Any]:
        """Atomically write a non-secret script/file onto the VM via temp file + `exec -f` (avoids 32K Windows cmdline limit, S9)."""
        b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
        code = (
            "import base64, os\n"
            f"p = {remote_path!r}\n"
            "os.makedirs(os.path.dirname(p), exist_ok=True)\n"
            "tmp = p + '.tmp'\n"
            f"with open(tmp, 'wb') as f: f.write(base64.b64decode({b64!r}))\n"
            f"os.chmod(tmp, {mode!r})\n"
            "os.replace(tmp, p)\n"
            "print('UPLOAD_OK')\n"
        )
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", encoding="utf-8", delete=False) as tf:
            tf.write(code)
            tmp_local = Path(tf.name)
        try:
            return self.exec_file(session, tmp_local, timeout=60.0)
        finally:
            try:
                tmp_local.unlink(missing_ok=True)
            except OSError:
                pass

    def upload_text_files(
        self,
        session: str,
        files: Sequence[tuple[str, str, int]],
    ) -> dict[str, Any]:
        """Atomically write multiple non-secret text files in ONE `exec -f` round-trip (reduces WebSocket churn)."""
        entries = [
            (remote_path, base64.b64encode(content.encode("utf-8")).decode("ascii"), int(mode))
            for remote_path, content, mode in files
        ]
        code = (
            "import base64, os\n"
            f"_FILES = {entries!r}\n"
            "for p, b64, mode in _FILES:\n"
            "    os.makedirs(os.path.dirname(p), exist_ok=True)\n"
            "    tmp = p + '.tmp'\n"
            "    with open(tmp, 'wb') as f:\n"
            "        f.write(base64.b64decode(b64))\n"
            "    os.chmod(tmp, mode)\n"
            "    os.replace(tmp, p)\n"
            "print(f'UPLOAD_BATCH_OK count={len(_FILES)}')\n"
        )
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", encoding="utf-8", delete=False) as tf:
            tf.write(code)
            tmp_local = Path(tf.name)
        try:
            return self.exec_file(session, tmp_local, timeout=60.0)
        finally:
            try:
                tmp_local.unlink(missing_ok=True)
            except OSError:
                pass

    def job_launch(
        self,
        *,
        session: str,
        job: str,
        cmd: str,
        cwd: str = "/content/mlr/code",
        env: dict[str, str] | None = None,
        venv: str | None = None,
        base_dir: str = "/content/mlr/jobs",
    ) -> dict[str, Any]:
        args = [
            "job",
            "launch",
            "-s",
            session,
            "--job",
            job,
            "--cmd",
            cmd,
            "--cwd",
            cwd,
            "--base-dir",
            base_dir,
        ]
        if venv:
            args.extend(["--venv", venv])
        tmp_env_file: Path | None = None
        if env:
            # P1-4: Pass env vars ONLY via a temporary local --env-file (never --env K=V on CLI)
            with tempfile.NamedTemporaryFile(mode="w", suffix=".env", encoding="utf-8", delete=False) as tf:
                for k, v in env.items():
                    tf.write(f"{k}={v}\n")
                tmp_env_file = Path(tf.name)
            try:
                os.chmod(tmp_env_file, 0o600)
            except OSError:
                pass
            args.extend(["--env-file", str(tmp_env_file)])
        try:
            return self._call(args, timeout_s=180.0)
        finally:
            if tmp_env_file is not None:
                try:
                    tmp_env_file.unlink(missing_ok=True)
                except OSError:
                    pass

    def job_progress(
        self,
        *,
        session: str,
        job: str,
        lines: int = 40,
        timeout: float = 60.0,
        base_dir: str = "/content/mlr/jobs",
    ) -> dict[str, Any]:
        args = [
            "job",
            "progress",
            "-s",
            session,
            "--job",
            job,
            "--lines",
            str(lines),
            "--timeout",
            str(timeout),
            "--base-dir",
            base_dir,
        ]
        return self._call(args, timeout_s=120.0)

    def job_wait(
        self,
        *,
        session: str,
        job: str,
        poll: str = "60s",
        report_every: str = "15m",
        max_wait: str | None = None,
        base_dir: str = "/content/mlr/jobs",
    ) -> dict[str, Any]:
        args = [
            "job",
            "wait",
            "-s",
            session,
            "--job",
            job,
            "--poll",
            poll,
            "--report-every",
            report_every,
            "--base-dir",
            base_dir,
        ]
        if max_wait:
            args.extend(["--max-wait", max_wait])
        return self._call(args, timeout_s=86400.0)

    def job_kill(
        self,
        *,
        session: str,
        job: str,
        grace: str = "120s",
        base_dir: str = "/content/mlr/jobs",
    ) -> dict[str, Any]:
        args = [
            "job",
            "kill",
            "-s",
            session,
            "--job",
            job,
            "--grace",
            grace,
            "--base-dir",
            base_dir,
        ]
        try:
            grace_s = _parse_duration_s(grace)
        except ValueError:
            grace_s = 120.0
        # P1-3: Subprocess timeout must exceed grace period (grace + 180s)
        return self._call(args, timeout_s=max(180.0, grace_s + 180.0))
