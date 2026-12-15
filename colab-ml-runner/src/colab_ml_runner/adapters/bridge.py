"""Subprocess JSON adapter for `colab-drive-bridge` (NO Python imports from colab_drive_bridge)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from colab_ml_runner.adapters.common import SKILLS_ROOT, run_json_skill_cmd
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import validate_drive_path, validate_vm_path

if TYPE_CHECKING:
    from colab_ml_runner.observability import RunObserver

VALID_BRIDGE_BACKENDS: tuple[str, ...] = ("drive-api", "rclone")


class BridgeAdapter:
    """Invokes `uv run --project <colab-drive-bridge> colab-drive-bridge --backend <backend> <cmd> --json`."""

    def __init__(
        self,
        *,
        project_dir: Path | str | None = None,
        hub_root: str | None = None,
        proxy: str | None = None,
        auth: str | None = None,
        colab_config: str | None = None,
        backend: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        observer: "RunObserver | None" = None,
    ) -> None:
        env_dir = os.environ.get("MLR_BRIDGE_PROJECT")
        self.project_dir = Path(project_dir or env_dir or (SKILLS_ROOT / "colab-drive-bridge"))
        self.hub_root = (hub_root or os.environ.get("COLAB_BRIDGE_ROOT") or "colab_hub").strip("/")
        self.proxy = proxy if proxy is not None else os.environ.get("COLAB_OP_PROXY")
        self.auth = auth if auth is not None else os.environ.get("COLAB_OP_AUTH")
        self.colab_config = colab_config if colab_config is not None else os.environ.get("COLAB_CLI_CONFIG")
        eff_backend = (backend or os.environ.get("COLAB_BRIDGE_BACKEND") or "drive-api").strip().lower()
        if eff_backend not in VALID_BRIDGE_BACKENDS:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Invalid bridge backend {eff_backend!r}; expected one of {', '.join(VALID_BRIDGE_BACKENDS)}.",
                exit_code=ExitCode.USAGE,
            )
        self.backend = eff_backend
        self._runner = runner
        self._observer = observer

    def _hub_abs(self, rel_path: str) -> str:
        """Convert a validated hub-relative path (e.g. `outputs/x`) to `/<hub_root>/outputs/x`."""
        validate_drive_path(rel_path)
        cleaned = rel_path.strip().lstrip("/")
        return f"/{self.hub_root}/{cleaned}"

    def _base_cmd(self, subcmd: Sequence[str]) -> list[str]:
        cmd = ["uv", "run", "--project", str(self.project_dir), "colab-drive-bridge"]
        if self.colab_config:
            cmd.extend(["--colab-config", self.colab_config])
        cmd.extend(["--backend", self.backend])
        cmd.extend(subcmd)
        cmd.append("--json")
        return cmd

    def _env_extra(self) -> dict[str, str]:
        extra: dict[str, str] = {"COLAB_BRIDGE_BACKEND": self.backend}
        if self.proxy:
            extra["COLAB_OP_PROXY"] = self.proxy
        if self.auth:
            extra["COLAB_OP_AUTH"] = self.auth
        if self.colab_config:
            extra["COLAB_CLI_CONFIG"] = self.colab_config
        return extra

    def _call(self, subcmd: Sequence[str], *, timeout_s: float = 1800.0) -> dict[str, Any]:
        return run_json_skill_cmd(
            self._base_cmd(subcmd),
            timeout_s=timeout_s,
            env_extra=self._env_extra(),
            runner=self._runner,
            observer=self._observer,
        )

    def bootstrap(self, session: str, *, conf_only: bool = False) -> dict[str, Any]:
        args = ["bootstrap", "-s", session]
        if conf_only:
            args.append("--conf-only")
        return self._call(args, timeout_s=600.0)

    def vm_info(self, session: str) -> dict[str, Any]:
        return self._call(["vm-info", "-s", session], timeout_s=120.0)

    def unpack(
        self,
        session: str,
        *,
        name: str,
        dest: str | None = None,
        verify: bool = True,
        force: bool = False,
    ) -> dict[str, Any]:
        args = ["unpack", "-s", session, "--name", name, "--verify" if verify else "--no-verify"]
        if dest is not None:
            validate_vm_path(dest, label="unpack dest")
            args.extend(["--dest", dest])
        if force:
            args.append("--force")
        return self._call(args, timeout_s=1800.0)

    def push(
        self,
        session: str,
        *,
        src_vm: str,
        dest_drive_rel: str,
        checksum: bool = False,
        exclude: Sequence[str] = (),
    ) -> dict[str, Any]:
        validate_vm_path(src_vm, label="push src_vm")
        dest_abs = self._hub_abs(dest_drive_rel)
        args = ["push", "-s", session, src_vm, dest_abs]
        if checksum:
            args.append("--checksum")
        for pat in exclude:
            args.extend(["--exclude", pat])
        return self._call(args, timeout_s=1800.0)

    def pull(
        self,
        session: str,
        *,
        src_drive_rel: str,
        dest_vm: str,
        background: bool = False,
        tag: str = "pull",
        checksum: bool = False,
        transfers: int | None = None,
    ) -> dict[str, Any]:
        validate_vm_path(dest_vm, label="pull dest_vm")
        src_abs = self._hub_abs(src_drive_rel)
        args = ["pull", "-s", session, src_abs, dest_vm]
        if background:
            args.extend(["--background", "--tag", tag])
        if checksum:
            args.append("--checksum")
        if transfers is not None:
            if isinstance(transfers, bool) or not isinstance(transfers, int) or transfers < 1:
                raise RunnerError(
                    ErrorClass.USAGE,
                    f"Invalid transfers {transfers!r}; must be a positive integer.",
                    exit_code=ExitCode.USAGE,
                )
            args.extend(["--transfers", str(transfers)])
        return self._call(args, timeout_s=1800.0)

    def watch_start(
        self,
        session: str,
        *,
        src_vm: str,
        dest_drive_rel: str,
        interval: int = 180,
        tag: str = "default",
        mode: str | None = None,
        bwlimit: str | None = None,
        max_delete: int | None = None,
        min_age: str | None = None,
    ) -> dict[str, Any]:
        validate_vm_path(src_vm, label="watch src_vm")
        dest_abs = self._hub_abs(dest_drive_rel)
        args = [
            "watch",
            "start",
            "-s",
            session,
            src_vm,
            dest_abs,
            "--interval",
            str(interval),
            "--tag",
            tag,
        ]
        if mode:
            args.extend(["--mode", mode])
        if bwlimit:
            args.extend(["--bwlimit", bwlimit])
        if max_delete is not None:
            args.extend(["--max-delete", str(max_delete)])
        if min_age:
            args.extend(["--min-age", min_age])
        return self._call(args, timeout_s=300.0)

    def watch_stop(self, session: str, *, tag: str = "default", grace: int = 30) -> dict[str, Any]:
        return self._call(
            ["watch", "stop", "-s", session, "--tag", tag, "--grace", str(grace)],
            timeout_s=max(300.0, grace + 120.0),
        )

    def watch_pause(self, session: str, *, tag: str = "default") -> dict[str, Any]:
        return self._call(["watch", "pause", "-s", session, "--tag", tag], timeout_s=300.0)

    def watch_resume(self, session: str, *, tag: str = "default") -> dict[str, Any]:
        return self._call(["watch", "resume", "-s", session, "--tag", tag], timeout_s=300.0)

    def watch_list(self, session: str) -> dict[str, Any]:
        return self._call(["watch", "list", "-s", session], timeout_s=300.0)

    def jobs_list(self, session: str) -> dict[str, Any]:
        return self._call(["jobs", "list", "-s", session], timeout_s=300.0)

    def jobs_status(self, session: str, *, tag: str) -> dict[str, Any]:
        return self._call(["jobs", "status", "-s", session, "--tag", tag], timeout_s=300.0)

    def jobs_wait(self, session: str, *, tag: str, poll: int = 30, timeout: int = 3600) -> dict[str, Any]:
        return self._call(
            ["jobs", "wait", "-s", session, "--tag", tag, "--poll", str(poll), "--timeout", str(timeout)],
            timeout_s=max(300.0, timeout + 120.0),
        )

    def jobs_stop(self, session: str, *, tag: str, grace: int = 30) -> dict[str, Any]:
        return self._call(
            ["jobs", "stop", "-s", session, "--tag", tag, "--grace", str(grace)],
            timeout_s=max(300.0, grace + 120.0),
        )

    def drive_upload(self, local_path: Path | str, remote_drive_rel: str) -> dict[str, Any]:
        validate_drive_path(remote_drive_rel)
        return self._call(["drive", "upload", str(local_path), remote_drive_rel.lstrip("/")], timeout_s=600.0)

    def drive_download(self, remote_drive_rel: str, local_path: Path | str) -> dict[str, Any]:
        validate_drive_path(remote_drive_rel)
        return self._call(["drive", "download", remote_drive_rel.lstrip("/"), str(local_path)], timeout_s=600.0)

    def drive_cat(self, remote_drive_rel: str) -> dict[str, Any]:
        validate_drive_path(remote_drive_rel)
        return self._call(["drive", "cat", remote_drive_rel.lstrip("/")], timeout_s=120.0)

    def drive_exists(self, remote_drive_rel: str) -> dict[str, Any]:
        validate_drive_path(remote_drive_rel)
        return self._call(["drive", "exists", remote_drive_rel.lstrip("/")], timeout_s=120.0)

    def drive_ls(self, remote_drive_rel: str, *, recursive: bool = True) -> dict[str, Any]:
        validate_drive_path(remote_drive_rel)
        args = ["drive", "ls", remote_drive_rel.lstrip("/")]
        if recursive:
            args.append("--recursive")
        return self._call(args, timeout_s=180.0)
