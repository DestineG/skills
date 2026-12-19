"""CLI entry point for colab-drive-bridge: universal Colab <-> Google Drive bridge."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Callable, Optional

import typer
from rich.console import Console
from rich.table import Table

from colab_drive_bridge import __version__
from colab_drive_bridge.config import (
    BridgeConfig,
    extract_drive_oauth_from_rclone_conf,
    rclone_conf_has_custom_client_id,
)
from colab_drive_bridge.guards import (
    require_sync_confirmation,
    validate_drive_rm_target,
    validate_remote_path_no_traversal,
    validate_snapshot_name,
    validate_tag,
    validate_vm_path,
)
from colab_drive_bridge.remote import (
    STAGED_DRIVE_API_SCRIPT,
    STAGED_DRIVE_OAUTH_JSON,
    render_background_job_script,
    render_bootstrap_script,
    render_cleanup_oauth_script,
    render_job_inspect_python,
    render_job_signal_script,
    render_job_stop_script,
    render_pack_script,
    render_transfer_script,
    render_unpack_script,
    render_watch_start_script,
)
from colab_drive_bridge.results import (
    BridgeError,
    ExitCode,
    classify_error,
    emit_error,
    emit_ok,
)
from colab_drive_bridge.runners import (
    CommandError,
    colab_exec_bash,
    colab_exec_json,
    colab_stop,
    colab_upload,
    run_rclone,
)

app = typer.Typer(
    name="colab-drive-bridge",
    help="Universal automated bridge between Google Colab VMs and Google Drive.",
    no_args_is_help=True,
)
drive_app = typer.Typer(help="Inspect and manage Google Drive storage and files (local, no VM).", no_args_is_help=True)
watch_app = typer.Typer(help="Manage background auto-sync daemons on a Colab VM.", no_args_is_help=True)
jobs_app = typer.Typer(help="Manage background IO jobs on a Colab VM.", no_args_is_help=True)
app.add_typer(drive_app, name="drive")
app.add_typer(watch_app, name="watch")
app.add_typer(jobs_app, name="jobs")

console = Console()
err_console = Console(stderr=True)

_GLOBAL_STATE: dict[str, Any] = {
    "exec_timeout": None,
    "colab_config": None,
    "backend": None,
    "verbose": False,
}


@app.callback()
def _main_callback(
    exec_timeout: Annotated[
        Optional[int],
        typer.Option("--exec-timeout", help="Inactivity timeout in seconds for colab exec (default 1800)"),
    ] = None,
    colab_config: Annotated[
        Optional[str],
        typer.Option("--colab-config", envvar="COLAB_CLI_CONFIG", help="Path to colab CLI session state file"),
    ] = None,
    backend: Annotated[
        Optional[str],
        typer.Option(
            "--backend",
            envvar="COLAB_BRIDGE_BACKEND",
            help="VM transfer backend: 'rclone' or 'drive-api' (pure Python Drive v3 REST API)",
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Show full tracebacks on error"),
    ] = False,
) -> None:
    _GLOBAL_STATE["exec_timeout"] = exec_timeout
    _GLOBAL_STATE["colab_config"] = colab_config
    _GLOBAL_STATE["backend"] = backend
    _GLOBAL_STATE["verbose"] = verbose


def _fmt_bytes(num: int | float | None) -> str:
    if num is None or num < 0:
        return "-"
    val = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(val) < 1024.0 or unit == "TiB":
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TiB"


def _get_config(
    remote: str | None = None,
    root: str | None = None,
    exec_timeout: int | None = None,
    backend: str | None = None,
) -> BridgeConfig:
    effective_timeout = exec_timeout if exec_timeout is not None else _GLOBAL_STATE.get("exec_timeout")
    effective_backend = backend if backend is not None else _GLOBAL_STATE.get("backend")
    return BridgeConfig.from_env(
        remote_name=remote,
        hub_root=root,
        colab_config=_GLOBAL_STATE.get("colab_config"),
        exec_timeout=effective_timeout,
        backend=effective_backend,
    )


def _require_rclone_conf(cfg: BridgeConfig) -> Path:
    if not cfg.rclone_conf or not cfg.rclone_conf.is_file():
        raise BridgeError(
            f"Local rclone.conf not found. Run: rclone config create {cfg.remote_name} drive",
            error_class="AUTH",
            exit_code=ExitCode.AUTH,
            retryable=False,
        )
    return cfg.rclone_conf


def _extract_sentinel_json(stdout: str, marker: str) -> dict[str, Any] | None:
    for line in reversed(stdout.splitlines()):
        if marker in line:
            raw = line.split(marker, 1)[1].strip()
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                return None
    return None


def _parse_kv_line(stdout: str, prefix: str) -> dict[str, str]:
    for line in reversed(stdout.splitlines()):
        if prefix in line:
            part = line.split(prefix, 1)[1].strip()
            return dict(re.findall(r"(\w+)=([^\s]+)", part))
    return {}


def _execute(cmd_name: str, as_json: bool, fn: Callable[[], dict[str, Any]]) -> None:
    """Run a command with unified error handling, exit codes, and `--json` output."""
    t0 = time.monotonic()
    try:
        data = fn()
    except typer.Exit:
        raise
    except BridgeError as exc:
        if as_json:
            emit_error(cmd_name, exc.error_class, exc.message, exc.retryable, data=exc.data)
        else:
            err_console.print(f"[red][{exc.error_class}][/red] {exc.message}")
        raise typer.Exit(int(exc.exit_code))
    except CommandError as exc:
        err_class, exit_code, retryable = classify_error(exc.stderr, exc.stdout, exc.returncode)
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        if as_json:
            emit_error(cmd_name, err_class, detail, retryable)
        else:
            err_console.print(f"[red][{err_class}][/red] {detail}")
            if _GLOBAL_STATE.get("verbose"):
                err_console.print(traceback.format_exc())
        raise typer.Exit(int(exit_code))
    except FileNotFoundError as exc:
        if as_json:
            emit_error(cmd_name, "UNKNOWN", str(exc), False)
        else:
            err_console.print(f"[red][UNKNOWN][/red] {exc}")
        raise typer.Exit(int(ExitCode.UNKNOWN))
    except Exception as exc:
        if _GLOBAL_STATE.get("verbose") and not as_json:
            raise
        if as_json:
            emit_error(cmd_name, "UNKNOWN", str(exc), False)
        else:
            err_console.print(f"[red][UNKNOWN][/red] {exc}")
        raise typer.Exit(int(ExitCode.UNKNOWN))

    if as_json:
        emit_ok(cmd_name, data, time.monotonic() - t0)


# ---------------------------------------------------------------------------
# Drive commands (local -> Google Drive, no VM needed)
# ---------------------------------------------------------------------------


@drive_app.command("about")
def drive_about(
    remote: Annotated[Optional[str], typer.Option("--remote", "-r", help="rclone remote name")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Show Google Drive storage quota (total, used, free, trash)."""

    def _run() -> dict[str, Any]:
        cfg = _get_config(remote=remote)
        conf = _require_rclone_conf(cfg)
        proc = run_rclone(["about", f"{cfg.remote_name}:", "--json"], rclone_conf=conf)
        data = json.loads(proc.stdout)
        if not as_json:
            total = data.get("total")
            used = data.get("used")
            free = data.get("free")
            trashed = data.get("trashed")
            pct = f" ({used / total * 100:.1f}%)" if total and used is not None else ""
            table = Table(title=f"Google Drive Storage ({cfg.remote_name}:)")
            table.add_column("Metric", style="cyan")
            table.add_column("Value", style="bold")
            table.add_row("Total", _fmt_bytes(total))
            table.add_row("Used", f"{_fmt_bytes(used)}{pct}")
            table.add_row("Free", _fmt_bytes(free))
            table.add_row("Trashed", _fmt_bytes(trashed))
            console.print(table)
        return data

    _execute("drive.about", as_json, _run)


@drive_app.command("ls")
def drive_ls(
    path: Annotated[str, typer.Argument(help="Path under colab_hub/ (or /... for Drive root)")] = "",
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    recursive: Annotated[bool, typer.Option("--recursive", "-R")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """List files and folders on Google Drive."""

    def _run() -> dict[str, Any]:
        validate_remote_path_no_traversal(path, label="drive path")
        cfg = _get_config(remote=remote, root=root)
        conf = _require_rclone_conf(cfg)
        target = cfg.resolve_remote(path)
        args = ["lsjson", target]
        if recursive:
            args.append("-R")
        try:
            proc = run_rclone(args, rclone_conf=conf)
            items = json.loads(proc.stdout)
            exists = True
        except CommandError as exc:
            if "directory not found" in exc.stderr.lower():
                items = []
                exists = False
                if not as_json:
                    console.print(f"[yellow]Remote path does not exist yet:[/yellow] {target}")
            else:
                raise
        if not as_json and exists:
            table = Table(title=f"Drive Listing: {target}")
            table.add_column("Type", style="dim")
            table.add_column("Name", style="cyan")
            table.add_column("Size", justify="right")
            table.add_column("Modified")
            for item in items:
                kind = "DIR" if item.get("IsDir") else "FILE"
                size = "-" if item.get("IsDir") else _fmt_bytes(item.get("Size"))
                mod = (item.get("ModTime") or "")[:19].replace("T", " ")
                table.add_row(kind, item.get("Path", item.get("Name", "")), size, mod)
            console.print(table)
        return {"target": target, "exists": exists, "items": items}

    _execute("drive.ls", as_json, _run)


@drive_app.command("size")
def drive_size(
    path: Annotated[str, typer.Argument(help="Path under colab_hub/ (or /... for Drive root)")] = "",
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Show total object count and size for a Google Drive folder."""

    def _run() -> dict[str, Any]:
        validate_remote_path_no_traversal(path, label="drive path")
        cfg = _get_config(remote=remote, root=root)
        conf = _require_rclone_conf(cfg)
        target = cfg.resolve_remote(path)
        proc = run_rclone(["size", target, "--json"], rclone_conf=conf)
        data = json.loads(proc.stdout)
        if not as_json:
            console.print(f"[bold]{target}[/bold]: {data.get('count', 0)} files, {_fmt_bytes(data.get('bytes', 0))}")
        return {"target": target, "count": data.get("count", 0), "bytes": data.get("bytes", 0)}

    _execute("drive.size", as_json, _run)


@drive_app.command("snapshots")
def drive_snapshots(
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """List all packed .tar.zst snapshots stored under colab_hub/snapshots/."""

    def _run() -> dict[str, Any]:
        cfg = _get_config(remote=remote, root=root)
        conf = _require_rclone_conf(cfg)
        base = cfg.resolve_remote("", default_subdir="snapshots")
        try:
            proc = run_rclone(["lsjson", "-R", base], rclone_conf=conf)
        except CommandError as exc:
            if "directory not found" in exc.stderr.lower():
                if not as_json:
                    console.print(f"[yellow]No snapshots directory yet:[/yellow] {base}")
                return {"base": base, "snapshots": []}
            raise

        entries = json.loads(proc.stdout)
        snap_names: set[str] = set()
        sizes_by_snap: dict[str, int] = {}
        has_meta: set[str] = set()
        for entry in entries:
            rel = (entry.get("Path") or entry.get("Name") or "").strip("/")
            if not rel:
                continue
            top = rel.split("/", 1)[0]
            if entry.get("IsDir") and "/" not in rel:
                snap_names.add(top)
            elif not entry.get("IsDir"):
                snap_names.add(top)
                sizes_by_snap[top] = sizes_by_snap.get(top, 0) + max(0, int(entry.get("Size") or 0))
                if rel == f"{top}/meta.json":
                    has_meta.add(top)

        snapshots: list[dict[str, Any]] = []
        for name in sorted(snap_names):
            snap_dir = f"{base}/{name}"
            meta: dict[str, Any] = {}
            if name in has_meta:
                try:
                    meta_proc = run_rclone(["cat", f"{snap_dir}/meta.json"], rclone_conf=conf)
                    meta = json.loads(meta_proc.stdout)
                except Exception:
                    meta = {}
            snapshots.append(
                {
                    "name": name,
                    "source_path": meta.get("source_path", "-"),
                    "bytes": sizes_by_snap.get(name, 0),
                    "sha256": meta.get("sha256"),
                    "python_version": meta.get("python_version"),
                    "created_at": meta.get("created_at", "-"),
                    "note": meta.get("note", ""),
                }
            )

        if not as_json:
            table = Table(title=f"Saved Snapshots ({base})")
            table.add_column("Name", style="cyan")
            table.add_column("Source Path")
            table.add_column("Archive Size", justify="right")
            table.add_column("Created (UTC)")
            table.add_column("Note")
            for snap in snapshots:
                table.add_row(
                    snap["name"],
                    snap["source_path"],
                    _fmt_bytes(snap["bytes"]),
                    snap["created_at"],
                    snap["note"],
                )
            console.print(table)
        return {"base": base, "snapshots": snapshots}

    _execute("drive.snapshots", as_json, _run)


@drive_app.command("rm")
def drive_rm(
    path: Annotated[str, typer.Argument(help="Path under colab_hub/ (or /... for Drive root) to purge")],
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Confirm deletion")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Delete a file or directory on Google Drive (guarded against root/hub deletion)."""

    def _run() -> dict[str, Any]:
        cfg = _get_config(remote=remote, root=root)
        target = cfg.resolve_remote(path)
        validate_drive_rm_target(path, target, remote_name=cfg.remote_name, hub_root=cfg.hub_root)
        conf = _require_rclone_conf(cfg)
        if not yes:
            if as_json:
                raise BridgeError(
                    "Non-interactive --json deletion requires --yes.",
                    error_class="GUARDRAIL",
                    exit_code=ExitCode.GUARDRAIL,
                )
            typer.confirm(f"Permanently delete {target} on Google Drive?", abort=True)
        try:
            run_rclone(["purge", target], rclone_conf=conf)
            method = "purge"
        except CommandError:
            run_rclone(["deletefile", target], rclone_conf=conf)
            method = "deletefile"
        if not as_json:
            console.print(f"[green]Deleted:[/green] {target}")
        return {"target": target, "deleted": True, "method": method}

    _execute("drive.rm", as_json, _run)


@drive_app.command("dedupe")
def drive_dedupe(
    path: Annotated[str, typer.Argument(help="Path under colab_hub/ (or /... for Drive root)")] = "",
    mode: Annotated[
        str,
        typer.Option("--mode", help="Dedupe mode: newest, oldest, largest, smallest, rename, first"),
    ] = "newest",
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Deduplicate Google Drive files/folders locally (no VM needed)."""

    def _run() -> dict[str, Any]:
        valid_modes = {"newest", "oldest", "largest", "smallest", "rename", "first"}
        if mode not in valid_modes:
            raise BridgeError(
                f"Invalid dedupe mode {mode!r}; expected one of {sorted(valid_modes)}.",
                error_class="USAGE",
                exit_code=ExitCode.USAGE,
            )
        validate_remote_path_no_traversal(path, label="drive path")
        cfg = _get_config(remote=remote, root=root)
        conf = _require_rclone_conf(cfg)
        target = cfg.resolve_remote(path)
        run_rclone(["dedupe", "--dedupe-mode", mode, target], rclone_conf=conf)
        if not as_json:
            console.print(f"[green]Deduplicated:[/green] {target} (mode={mode})")
        return {"target": target, "mode": mode}

    _execute("drive.dedupe", as_json, _run)


@drive_app.command("upload")
def drive_upload(
    local_path: Annotated[str, typer.Argument(help="Local file or directory to upload")],
    remote_path: Annotated[str, typer.Argument(help="Drive path under colab_hub/ (or /... for root)")],
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    transfers: Annotated[int, typer.Option("--transfers")] = 8,
    checkers: Annotated[int, typer.Option("--checkers")] = 16,
    drive_chunk_size: Annotated[str, typer.Option("--drive-chunk-size")] = "128M",
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Upload a local file or directory to Google Drive without a Colab VM."""

    def _run() -> dict[str, Any]:
        validate_remote_path_no_traversal(remote_path, label="remote path")
        src = Path(local_path).expanduser()
        if not src.exists():
            raise BridgeError(
                f"Local path does not exist: {local_path}",
                error_class="UNKNOWN",
                exit_code=ExitCode.UNKNOWN,
                data={"state": "missing", "local_path": local_path},
            )
        cfg = _get_config(remote=remote, root=root)
        conf = _require_rclone_conf(cfg)
        target = cfg.resolve_remote(remote_path)
        op = "copy" if src.is_dir() else "copyto"
        args = [
            op,
            str(src),
            target,
            f"--transfers={transfers}",
            f"--checkers={checkers}",
            f"--drive-chunk-size={drive_chunk_size}",
            "--retries=5",
            "--low-level-retries=20",
        ]
        run_rclone(args, rclone_conf=conf, capture=True)
        if not as_json:
            console.print(f"[green]Uploaded:[/green] {src} -> {target}")
        return {"local_path": str(src), "target": target, "op": op}

    _execute("drive.upload", as_json, _run)


def _do_drive_download(
    remote_path: str,
    local_path: str,
    *,
    remote: str | None,
    root: str | None,
    transfers: int,
    checkers: int,
    as_json: bool,
    cmd_name: str,
) -> None:
    def _run() -> dict[str, Any]:
        validate_remote_path_no_traversal(remote_path, label="remote path")
        cfg = _get_config(remote=remote, root=root)
        conf = _require_rclone_conf(cfg)
        source = cfg.resolve_remote(remote_path)
        dest = Path(local_path).expanduser()

        # Detect whether remote target is a single file or directory.
        is_dir = False
        try:
            probe = run_rclone(["lsjson", "--stat", source], rclone_conf=conf)
            info = json.loads(probe.stdout)
            is_dir = bool(info.get("IsDir"))
        except Exception:
            is_dir = dest.is_dir()

        if is_dir:
            dest.mkdir(parents=True, exist_ok=True)
            op = "copy"
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            op = "copyto"

        args = [
            op,
            source,
            str(dest),
            f"--transfers={transfers}",
            f"--checkers={checkers}",
            "--retries=5",
            "--low-level-retries=20",
        ]
        run_rclone(args, rclone_conf=conf, capture=True)
        if not as_json:
            console.print(f"[green]Downloaded:[/green] {source} -> {dest}")
        return {"source": source, "local_path": str(dest), "op": op}

    _execute(cmd_name, as_json, _run)


@drive_app.command("download")
def drive_download(
    remote_path: Annotated[str, typer.Argument(help="Drive path under colab_hub/ (or /... for root)")],
    local_path: Annotated[str, typer.Argument(help="Local destination file or directory")],
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    transfers: Annotated[int, typer.Option("--transfers")] = 8,
    checkers: Annotated[int, typer.Option("--checkers")] = 16,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Download a file or directory from Google Drive locally without a Colab VM."""
    _do_drive_download(
        remote_path,
        local_path,
        remote=remote,
        root=root,
        transfers=transfers,
        checkers=checkers,
        as_json=as_json,
        cmd_name="drive.download",
    )


@drive_app.command("get")
def drive_get(
    remote_path: Annotated[str, typer.Argument(help="Drive path under colab_hub/ (or /... for root)")],
    local_path: Annotated[str, typer.Argument(help="Local destination file or directory")],
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    transfers: Annotated[int, typer.Option("--transfers")] = 8,
    checkers: Annotated[int, typer.Option("--checkers")] = 16,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Alias for `drive download`."""
    _do_drive_download(
        remote_path,
        local_path,
        remote=remote,
        root=root,
        transfers=transfers,
        checkers=checkers,
        as_json=as_json,
        cmd_name="drive.get",
    )


@drive_app.command("cat")
def drive_cat(
    remote_path: Annotated[str, typer.Argument(help="Drive file path under colab_hub/ (or /... for root)")],
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Print the contents of a file on Google Drive locally (no VM needed)."""

    def _run() -> dict[str, Any]:
        validate_remote_path_no_traversal(remote_path, label="remote path")
        cfg = _get_config(remote=remote, root=root)
        conf = _require_rclone_conf(cfg)
        source = cfg.resolve_remote(remote_path)
        proc = run_rclone(["cat", source], rclone_conf=conf, capture=True)
        if not as_json:
            typer.echo(proc.stdout, nl=False)
        return {"source": source, "content": proc.stdout}

    _execute("drive.cat", as_json, _run)


@drive_app.command("exists")
def drive_exists(
    remote_path: Annotated[str, typer.Argument(help="Drive path under colab_hub/ (or /... for root)")],
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Check whether a file or directory exists on Google Drive (local, no VM needed)."""

    def _run() -> dict[str, Any]:
        validate_remote_path_no_traversal(remote_path, label="remote path")
        cfg = _get_config(remote=remote, root=root)
        conf = _require_rclone_conf(cfg)
        target = cfg.resolve_remote(remote_path)
        exists = False
        is_dir: bool | None = None
        size: int | None = None
        try:
            proc = run_rclone(["lsjson", "--stat", target], rclone_conf=conf, capture=True)
            info = json.loads(proc.stdout)
            if info:
                exists = True
                is_dir = bool(info.get("IsDir"))
                size = info.get("Size")
        except CommandError as exc:
            low = exc.stderr.lower()
            if "not found" in low or "doesn't exist" in low or exc.returncode in (3, 4):
                exists = False
            else:
                raise
        if not as_json:
            status = "[green]EXISTS[/green]" if exists else "[yellow]MISSING[/yellow]"
            console.print(f"{status}: {target}")
        return {"target": target, "exists": exists, "is_dir": is_dir, "size": size}

    _execute("drive.exists", as_json, _run)


# ---------------------------------------------------------------------------
# Colab VM bootstrap
# ---------------------------------------------------------------------------


@app.command("bootstrap")
def bootstrap(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    backend: Annotated[
        Optional[str],
        typer.Option("--backend", help="VM transfer backend: 'rclone' or 'drive-api'"),
    ] = None,
    conf_only: Annotated[bool, typer.Option("--conf-only", help="Hot-reload credentials only (skip installs)")] = False,
    exec_timeout: Annotated[Optional[int], typer.Option("--exec-timeout", help="Inactivity timeout (s)")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Bootstrap a Colab VM for Drive transfers (`rclone` or pure-Python `drive-api`)."""

    def _run() -> dict[str, Any]:
        cfg = _get_config(remote=remote, root=root, exec_timeout=exec_timeout, backend=backend)
        conf = _require_rclone_conf(cfg)
        has_custom_cid = rclone_conf_has_custom_client_id(conf, cfg.remote_name)
        warning: str | None = None

        hub_dirs = [
            cfg.resolve_remote("", default_subdir="snapshots"),
            cfg.resolve_remote("", default_subdir="files"),
            cfg.resolve_remote("", default_subdir="outputs"),
        ]

        if cfg.backend == "drive-api":
            oauth_payload = extract_drive_oauth_from_rclone_conf(conf, cfg.remote_name)
            tmp_oauth: Path | None = None
            try:
                # Write and explicitly CLOSE handle before colab_upload (Windows WinError 32 safety)
                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".json", prefix="cdb_oauth_", encoding="utf-8", delete=False
                ) as tf:
                    json.dump(oauth_payload, tf)
                    tf.flush()
                    tmp_oauth = Path(tf.name)
                try:
                    os.chmod(tmp_oauth, 0o600)
                except OSError:
                    pass
                colab_upload(
                    session,
                    tmp_oauth,
                    STAGED_DRIVE_OAUTH_JSON,
                    colab_config=cfg.colab_config,
                    capture=True,
                )
            finally:
                if tmp_oauth is not None:
                    try:
                        tmp_oauth.unlink(missing_ok=True)
                    except OSError:
                        pass

            vm_script = Path(__file__).resolve().with_name("vm_drive_api.py")
            if not vm_script.is_file():
                raise BridgeError(
                    f"Bundled VM Drive API script not found at {vm_script}",
                    error_class="UNKNOWN",
                    exit_code=ExitCode.UNKNOWN,
                    retryable=False,
                )
            vm_script_sha = hashlib.sha256(vm_script.read_bytes()).hexdigest()
            colab_upload(
                session,
                vm_script,
                STAGED_DRIVE_API_SCRIPT,
                colab_config=cfg.colab_config,
                capture=True,
            )
            script = render_bootstrap_script(
                remote_name=cfg.remote_name,
                hub_dirs=hub_dirs,
                staged_conf_path=STAGED_DRIVE_OAUTH_JSON,
                conf_only=conf_only,
                backend="drive-api",
                staged_script_path=STAGED_DRIVE_API_SCRIPT,
                expected_script_sha256=vm_script_sha,
            )
        else:
            if not has_custom_cid:
                warning = (
                    f"Remote '{cfg.remote_name}' in {conf} has no custom client_id; "
                    "using rclone's shared client_id may be throttled. See SKILL.md to configure your own."
                )
                err_console.print(f"[yellow]WARNING:[/yellow] {warning}")

            staged_conf = "/tmp/cdb_rclone.conf"
            colab_upload(
                session,
                conf,
                staged_conf,
                colab_config=cfg.colab_config,
                capture=True,
            )
            script = render_bootstrap_script(
                remote_name=cfg.remote_name,
                hub_dirs=hub_dirs,
                staged_conf_path=staged_conf,
                conf_only=conf_only,
                backend="rclone",
            )

        colab_exec_bash(
            session,
            script,
            capture=as_json,
            timeout=cfg.exec_timeout,
            colab_config=cfg.colab_config,
            stream_to_stderr=as_json,
        )
        if not as_json:
            console.print(
                f"[green]Colab session '{session}' is bridged to {cfg.remote_name}:{cfg.hub_root}/ "
                f"(backend={cfg.backend})[/green]"
            )
        return {
            "session": session,
            "remote": f"{cfg.remote_name}:{cfg.hub_root}/",
            "backend": cfg.backend,
            "conf_only": conf_only,
            "custom_client_id": has_custom_cid,
            "warning": warning,
        }

    _execute("bootstrap", as_json, _run)


# ---------------------------------------------------------------------------
# Direct file/folder transfer: push (Colab -> Drive) & pull (Drive -> Colab)
# ---------------------------------------------------------------------------


@app.command("push")
def push(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    src: Annotated[str, typer.Argument(help="Source file or directory on Colab VM (e.g. /content/output)")],
    dest: Annotated[str, typer.Argument(help="Destination path on Drive (under colab_hub/files/ or /... for root)")],
    sync: Annotated[bool, typer.Option("--sync", help="Use rclone sync (mirror) instead of rclone copy; requires --yes")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Confirm destructive --sync")] = False,
    exclude: Annotated[list[str], typer.Option("--exclude", help="Glob patterns to exclude")] = [],
    transfers: Annotated[int, typer.Option("--transfers", help="Parallel transfer count")] = 8,
    checkers: Annotated[int, typer.Option("--checkers", help="Parallel checker count")] = 16,
    drive_chunk_size: Annotated[str, typer.Option("--drive-chunk-size", help="Google Drive upload chunk size")] = "128M",
    checksum: Annotated[bool, typer.Option("--checksum", help="Verify transfers by checksum")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview changes without transferring")] = False,
    hub_rel: Annotated[
        bool,
        typer.Option("--hub-rel", help="Resolve dest directly under colab_hub/<dest> instead of colab_hub/files/<dest>"),
    ] = False,
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    backend: Annotated[Optional[str], typer.Option("--backend", help="VM transfer backend: 'rclone' or 'drive-api'")] = None,
    exec_timeout: Annotated[Optional[int], typer.Option("--exec-timeout", help="Inactivity timeout (s)")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Copy or sync ANY file/directory directly from Colab VM to Google Drive."""

    def _run() -> dict[str, Any]:
        validate_vm_path(src, label="source VM path")
        validate_remote_path_no_traversal(dest, label="destination Drive path")
        require_sync_confirmation(sync, yes)

        cfg = _get_config(remote=remote, root=root, exec_timeout=exec_timeout, backend=backend)
        target = cfg.hub_path(dest) if hub_rel else cfg.resolve_remote(dest, default_subdir="files")
        op = "sync" if sync else "copy"
        script = render_transfer_script(
            op=op,
            src=src,
            dest=target,
            mkdir_dest=False,
            transfers=transfers,
            checkers=checkers,
            drive_chunk_size=drive_chunk_size,
            checksum=checksum,
            dry_run=dry_run,
            exclude=exclude,
            backend=cfg.backend,
        )
        colab_exec_bash(
            session,
            script,
            capture=False,
            timeout=cfg.exec_timeout,
            colab_config=cfg.colab_config,
            stream_to_stderr=as_json,
        )
        if not as_json:
            console.print(f"[green]Pushed[/green] {src} -> {target}")
        return {"session": session, "src": src, "target": target, "op": op, "backend": cfg.backend, "dry_run": dry_run}

    _execute("push", as_json, _run)


@app.command("pull")
def pull(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    src: Annotated[str, typer.Argument(help="Source path on Drive (under colab_hub/files/ or /... for root)")],
    dest: Annotated[str, typer.Argument(help="Destination path on Colab VM (e.g. /content/models)")],
    sync: Annotated[bool, typer.Option("--sync", help="Use rclone sync (mirror) instead of rclone copy; requires --yes")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Confirm destructive --sync")] = False,
    exclude: Annotated[list[str], typer.Option("--exclude", help="Glob patterns to exclude")] = [],
    transfers: Annotated[int, typer.Option("--transfers", help="Parallel transfer count")] = 8,
    checkers: Annotated[int, typer.Option("--checkers", help="Parallel checker count")] = 16,
    drive_chunk_size: Annotated[str, typer.Option("--drive-chunk-size", help="Google Drive chunk size")] = "128M",
    checksum: Annotated[bool, typer.Option("--checksum", help="Verify transfers by checksum")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview changes without transferring")] = False,
    background: Annotated[bool, typer.Option("--background", help="Run pull as a background VM job")] = False,
    tag: Annotated[str, typer.Option("--tag", help="Job tag when --background is set")] = "pull",
    hub_rel: Annotated[
        bool,
        typer.Option("--hub-rel", help="Resolve src directly under colab_hub/<src> instead of colab_hub/files/<src>"),
    ] = False,
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    backend: Annotated[Optional[str], typer.Option("--backend", help="VM transfer backend: 'rclone' or 'drive-api'")] = None,
    exec_timeout: Annotated[Optional[int], typer.Option("--exec-timeout", help="Inactivity timeout (s)")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Copy or sync ANY file/directory directly from Google Drive to Colab VM."""

    def _run() -> dict[str, Any]:
        validate_remote_path_no_traversal(src, label="source Drive path")
        validate_vm_path(dest, label="destination VM path")
        require_sync_confirmation(sync, yes)

        cfg = _get_config(remote=remote, root=root, exec_timeout=exec_timeout, backend=backend)
        source = cfg.hub_path(src) if hub_rel else cfg.resolve_remote(src, default_subdir="files")
        op = "sync" if sync else "copy"
        transfer_script = render_transfer_script(
            op=op,
            src=source,
            dest=dest,
            mkdir_dest=True,
            transfers=transfers,
            checkers=checkers,
            drive_chunk_size=drive_chunk_size,
            checksum=checksum,
            dry_run=dry_run,
            exclude=exclude,
            backend=cfg.backend,
        )

        if background:
            safe_tag = validate_tag(tag)
            bg_script = render_background_job_script(
                tag=safe_tag,
                inner_script=transfer_script,
                kind="pull",
                meta={"source": source, "dest": dest, "op": op},
            )
            bg_to = min(cfg.exec_timeout, 45)
            proc = colab_exec_bash(
                session,
                bg_script,
                capture=True,
                timeout=bg_to,
                local_timeout=bg_to,
                colab_config=cfg.colab_config,
            )
            kv = _parse_kv_line(proc.stdout, "JOB_STARTED") or _parse_kv_line(proc.stdout, "JOB_ALREADY_RUNNING")
            pgid = int(kv["pgid"]) if kv.get("pgid", "").isdigit() else None
            log_path = kv.get("log", f"/tmp/cdb/jobs/{safe_tag}/log")
            if not as_json:
                console.print(f"[green]Background pull '{safe_tag}' started[/green]: {source} -> {dest} (pgid={pgid})")
            return {
                "session": session,
                "source": source,
                "dest": dest,
                "op": op,
                "background": True,
                "tag": safe_tag,
                "pgid": pgid,
                "log": log_path,
            }

        colab_exec_bash(
            session,
            transfer_script,
            capture=False,
            timeout=cfg.exec_timeout,
            colab_config=cfg.colab_config,
            stream_to_stderr=as_json,
        )
        if not as_json:
            console.print(f"[green]Pulled[/green] {source} -> {dest}")
        return {"session": session, "source": source, "dest": dest, "op": op, "background": False, "dry_run": dry_run}

    _execute("pull", as_json, _run)


# ---------------------------------------------------------------------------
# Archive snapshots: pack (Colab -> Drive .tar.zst) & unpack (Drive -> Colab)
# ---------------------------------------------------------------------------


@app.command("pack")
def pack(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    src: Annotated[str, typer.Argument(help="Any VM directory to snapshot (e.g. /content/.venv or /content/workspace)")],
    name: Annotated[str, typer.Option("--name", "-n", help="Snapshot name on Drive")],
    note: Annotated[str, typer.Option("--note", help="Optional description saved in meta.json")] = "",
    exclude: Annotated[list[str], typer.Option("--exclude", help="Tar exclude patterns")] = [],
    zstd_level: Annotated[int, typer.Option("--level", help="zstd compression level (1-19, default 3)")] = 3,
    stream: Annotated[bool, typer.Option("--stream", help="Stream directly via rclone rcat (less disk, skips sha256)")] = False,
    drive_chunk_size: Annotated[str, typer.Option("--drive-chunk-size", help="Google Drive upload chunk size")] = "128M",
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    backend: Annotated[Optional[str], typer.Option("--backend", help="VM transfer backend: 'rclone' or 'drive-api'")] = None,
    exec_timeout: Annotated[Optional[int], typer.Option("--exec-timeout", help="Inactivity timeout (s)")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Compress ANY Colab directory into an atomic, checksummed .tar.zst snapshot on Drive."""

    def _run() -> dict[str, Any]:
        validate_vm_path(src, label="source VM path")
        safe_name = validate_snapshot_name(name)
        if not (1 <= zstd_level <= 19):
            raise BridgeError(
                f"zstd --level must be between 1 and 19, got {zstd_level}.",
                error_class="USAGE",
                exit_code=ExitCode.USAGE,
            )

        cfg = _get_config(remote=remote, root=root, exec_timeout=exec_timeout, backend=backend)
        snap_dir = cfg.snapshot_dir(safe_name)
        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        script = render_pack_script(
            src=src,
            name=safe_name,
            snap_dir=snap_dir,
            created_at=created_at,
            note=note,
            exclude=exclude,
            zstd_level=zstd_level,
            stream=stream,
            drive_chunk_size=drive_chunk_size,
            tool_version=__version__,
            backend=cfg.backend,
        )
        proc = colab_exec_bash(
            session,
            script,
            capture=True,
            timeout=cfg.exec_timeout,
            colab_config=cfg.colab_config,
        )
        meta = _extract_sentinel_json(proc.stdout, "__CDB_PACK_META__") or {
            "name": safe_name,
            "source_path": src.rstrip("/"),
            "created_at": created_at,
        }
        if not as_json:
            sha_short = (meta.get("sha256") or "-")[:12]
            console.print(
                f"[green]Snapshot saved:[/green] {src.rstrip('/')} -> {snap_dir}/archive.tar.zst "
                f"({_fmt_bytes(meta.get('bytes'))}, sha256={sha_short})"
            )
        return {"session": session, "snap_dir": snap_dir, "stream": stream, "meta": meta}

    _execute("pack", as_json, _run)


@app.command("unpack")
def unpack(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    name: Annotated[str, typer.Option("--name", "-n", help="Snapshot name on Drive")],
    dest: Annotated[Optional[str], typer.Option("--dest", "-d", help="Override target parent dir")] = None,
    verify: Annotated[bool, typer.Option("--verify/--no-verify", help="Download to staging & verify sha256 (default on)")] = True,
    stream: Annotated[bool, typer.Option("--stream", help="Stream-extract directly into staging (skips sha256)")] = False,
    force: Annotated[bool, typer.Option("--force", help="Overwrite existing destination directory")] = False,
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    backend: Annotated[Optional[str], typer.Option("--backend", help="VM transfer backend: 'rclone' or 'drive-api'")] = None,
    exec_timeout: Annotated[Optional[int], typer.Option("--exec-timeout", help="Inactivity timeout (s)")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Download, verify sha256, and atomically extract a .tar.zst snapshot onto Colab local SSD."""

    def _run() -> dict[str, Any]:
        safe_name = validate_snapshot_name(name)
        if dest is not None:
            validate_vm_path(dest, label="destination VM path")

        cfg = _get_config(remote=remote, root=root, exec_timeout=exec_timeout, backend=backend)
        snap_dir = cfg.snapshot_dir(safe_name)
        script = render_unpack_script(
            snap_dir=snap_dir,
            dest=dest,
            verify=verify,
            stream=stream,
            force=force,
            backend=cfg.backend,
        )
        proc = colab_exec_bash(
            session,
            script,
            capture=True,
            timeout=cfg.exec_timeout,
            colab_config=cfg.colab_config,
        )
        res = _extract_sentinel_json(proc.stdout, "__CDB_UNPACK_RESULT__") or {
            "target_parent": dest or "/content",
            "target_path": dest or "/content",
            "sha256_verified": False,
            "python_mismatch": False,
        }
        if res.get("python_mismatch"):
            err_console.print(
                f"[yellow]WARNING:[/yellow] Snapshot python_version ({res.get('meta_python')}) "
                f"differs from VM python ({res.get('vm_python')})."
            )
        if not as_json:
            console.print(f"[green]Snapshot restored:[/green] {snap_dir}/archive.tar.zst -> {res.get('target_path')}")
        return {"session": session, "snap_dir": snap_dir, **res}

    _execute("unpack", as_json, _run)


# ---------------------------------------------------------------------------
# Background periodic auto-sync daemon (process-group managed)
# ---------------------------------------------------------------------------


@watch_app.command("start")
def watch_start(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    src: Annotated[str, typer.Argument(help="Colab VM directory to watch (e.g. /content/output)")],
    dest: Annotated[str, typer.Argument(help="Drive destination under colab_hub/outputs/ (or /... for root)")],
    interval: Annotated[int, typer.Option("--interval", "-i", help="Sync interval in seconds")] = 180,
    tag: Annotated[str, typer.Option("--tag", help="Watcher identifier")] = "default",
    mode: Annotated[
        str,
        typer.Option(
            "--mode",
            help="Watcher sync mode: 'copy' (default, append-only) or 'mirror' (rclone sync with --max-delete and --min-age)",
        ),
    ] = "copy",
    max_delete: Annotated[
        int,
        typer.Option("--max-delete", help="Safety cap on deleted files per cycle in mirror mode (default 20)"),
    ] = 20,
    min_age: Annotated[
        Optional[str],
        typer.Option("--min-age", help="Minimum file age for rclone (defaults to '30s' in mirror mode)"),
    ] = None,
    bwlimit: Annotated[
        Optional[str],
        typer.Option("--bwlimit", help="Optional rclone bandwidth limit (e.g. 25M) to protect Jupyter control channel"),
    ] = None,
    hub_rel: Annotated[
        bool,
        typer.Option("--hub-rel", help="Resolve dest directly under colab_hub/<dest> instead of colab_hub/outputs/<dest>"),
    ] = False,
    exclude: Annotated[list[str], typer.Option("--exclude", help="Additional glob patterns to exclude")] = [],
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    backend: Annotated[Optional[str], typer.Option("--backend", help="VM transfer backend: 'rclone' or 'drive-api'")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Start a process-group-managed background periodic sync daemon on the Colab VM."""

    def _run() -> dict[str, Any]:
        validate_vm_path(src, label="watch source VM path")
        validate_remote_path_no_traversal(dest, label="watch destination Drive path")
        safe_tag = validate_tag(tag)
        if mode not in ("copy", "mirror"):
            raise BridgeError(
                f"Invalid watch mode {mode!r}; expected 'copy' or 'mirror'.",
                error_class="USAGE",
                exit_code=ExitCode.USAGE,
            )
        if max_delete < 0:
            raise BridgeError(
                f"--max-delete must be non-negative, got {max_delete}.",
                error_class="USAGE",
                exit_code=ExitCode.USAGE,
            )

        cfg = _get_config(remote=remote, root=root, backend=backend)
        target = cfg.hub_path(dest) if hub_rel else cfg.resolve_remote(dest, default_subdir="outputs")
        script = render_watch_start_script(
            tag=safe_tag,
            src=src,
            target=target,
            interval=interval,
            exclude=exclude,
            mode=mode,
            max_delete=max_delete,
            min_age=min_age,
            bwlimit=bwlimit,
            backend=cfg.backend,
        )
        watch_to = min(cfg.exec_timeout, 45)
        proc = colab_exec_bash(
            session,
            script,
            capture=True,
            timeout=watch_to,
            local_timeout=watch_to,
            colab_config=cfg.colab_config,
        )
        kv = _parse_kv_line(proc.stdout, "JOB_STARTED") or _parse_kv_line(proc.stdout, "JOB_ALREADY_RUNNING")
        already_running = "JOB_ALREADY_RUNNING" in proc.stdout
        pgid = int(kv["pgid"]) if kv.get("pgid", "").isdigit() else None
        log_path = kv.get("log", f"/tmp/cdb/jobs/{safe_tag}/log")
        if not as_json:
            msg = "already running" if already_running else "started"
            console.print(f"[green]Watcher '{safe_tag}' {msg}[/green]: {src} -> {target} every {interval}s (pgid={pgid})")
        return {
            "session": session,
            "tag": safe_tag,
            "src": src,
            "target": target,
            "interval": interval,
            "mode": mode,
            "bwlimit": bwlimit,
            "pgid": pgid,
            "log": log_path,
            "already_running": already_running,
        }

    _execute("watch.start", as_json, _run)


@watch_app.command("stop")
def watch_stop(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    tag: Annotated[str, typer.Option("--tag", help="Watcher identifier")] = "default",
    grace: Annotated[int, typer.Option("--grace", help="Seconds to wait after SIGTERM before SIGKILL")] = 30,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Stop a running watcher by killing its entire process group."""

    def _run() -> dict[str, Any]:
        safe_tag = validate_tag(tag)
        cfg = _get_config()
        script = render_job_stop_script(tag=safe_tag, grace_s=grace)
        stop_to = min(cfg.exec_timeout, max(45, grace + 15))
        proc = colab_exec_bash(
            session,
            script,
            capture=True,
            timeout=stop_to,
            local_timeout=stop_to,
            colab_config=cfg.colab_config,
        )
        stopped = "JOB_STOPPED" in proc.stdout
        if not as_json:
            console.print(f"[green]Watcher '{safe_tag}' stopped.[/green]" if stopped else f"No watcher '{safe_tag}' found.")
        return {"session": session, "tag": safe_tag, "stopped": stopped}

    _execute("watch.stop", as_json, _run)


@watch_app.command("pause")
def watch_pause(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    tag: Annotated[str, typer.Option("--tag", help="Watcher identifier")] = "default",
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Pause a running watcher (SIGSTOP to its process group)."""

    def _run() -> dict[str, Any]:
        safe_tag = validate_tag(tag)
        cfg = _get_config()
        script = render_job_signal_script(tag=safe_tag, sig="STOP")
        colab_exec_bash(
            session,
            script,
            capture=True,
            timeout=45,
            local_timeout=45,
            colab_config=cfg.colab_config,
        )
        if not as_json:
            console.print(f"[yellow]Watcher '{safe_tag}' paused.[/yellow]")
        return {"session": session, "tag": safe_tag, "state": "paused"}

    _execute("watch.pause", as_json, _run)


@watch_app.command("resume")
def watch_resume(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    tag: Annotated[str, typer.Option("--tag", help="Watcher identifier")] = "default",
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Resume a paused watcher (SIGCONT to its process group)."""

    def _run() -> dict[str, Any]:
        safe_tag = validate_tag(tag)
        cfg = _get_config()
        script = render_job_signal_script(tag=safe_tag, sig="CONT")
        colab_exec_bash(
            session,
            script,
            capture=True,
            timeout=45,
            local_timeout=45,
            colab_config=cfg.colab_config,
        )
        if not as_json:
            console.print(f"[green]Watcher '{safe_tag}' resumed.[/green]")
        return {"session": session, "tag": safe_tag, "state": "running"}

    _execute("watch.resume", as_json, _run)


@watch_app.command("status")
def watch_status(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    tag: Annotated[str, typer.Option("--tag", help="Watcher identifier")] = "default",
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Inspect the status of a watcher on the Colab VM."""

    def _run() -> dict[str, Any]:
        safe_tag = validate_tag(tag)
        cfg = _get_config()
        info = colab_exec_json(
            session,
            render_job_inspect_python(tag=safe_tag, only_kind="watch"),
            timeout=60,
            colab_config=cfg.colab_config,
        )
        if not as_json:
            extra_hb = ""
            if info.get("last_ok_age_s") is not None:
                extra_hb += f" last_ok_age={info['last_ok_age_s']}s"
            if info.get("consecutive_failures"):
                extra_hb += f" consecutive_failures={info['consecutive_failures']}"
            console.print(f"Watcher [bold]{safe_tag}[/bold]: state={info.get('state')} pgid={info.get('pgid')}{extra_hb}")
        return info

    _execute("watch.status", as_json, _run)


@watch_app.command("list")
def watch_list(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """List all watchers on the Colab VM."""

    def _run() -> dict[str, Any]:
        cfg = _get_config()
        info = colab_exec_json(
            session,
            render_job_inspect_python(tag=None, only_kind="watch"),
            timeout=60,
            colab_config=cfg.colab_config,
        )
        jobs = info.get("jobs", [])
        if not as_json:
            table = Table(title=f"Watchers on {session}")
            table.add_column("Tag", style="cyan")
            table.add_column("State")
            table.add_column("PGID")
            table.add_column("Log")
            for j in jobs:
                table.add_row(j["tag"], j["state"], str(j.get("pgid") or "-"), j.get("log", "-"))
            console.print(table)
        return {"session": session, "watchers": jobs}

    _execute("watch.list", as_json, _run)


# ---------------------------------------------------------------------------
# Background IO jobs (`jobs list|status|wait|stop|pause|resume`)
# ---------------------------------------------------------------------------


@jobs_app.command("list")
def jobs_list(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """List all background jobs (watchers and background pulls) on the Colab VM."""

    def _run() -> dict[str, Any]:
        cfg = _get_config()
        info = colab_exec_json(
            session,
            render_job_inspect_python(tag=None, only_kind=None),
            timeout=60,
            colab_config=cfg.colab_config,
        )
        jobs = info.get("jobs", [])
        if not as_json:
            table = Table(title=f"Background Jobs on {session}")
            table.add_column("Tag", style="cyan")
            table.add_column("Kind")
            table.add_column("State")
            table.add_column("PGID")
            table.add_column("Exit")
            for j in jobs:
                table.add_row(
                    j["tag"],
                    j.get("kind", "job"),
                    j["state"],
                    str(j.get("pgid") or "-"),
                    str(j["exit_code"]) if j.get("exit_code") is not None else "-",
                )
            console.print(table)
        return {"session": session, "jobs": jobs}

    _execute("jobs.list", as_json, _run)


@jobs_app.command("status")
def jobs_status(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    tag: Annotated[str, typer.Option("--tag", help="Job tag")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Inspect a background job's state and exit code."""

    def _run() -> dict[str, Any]:
        safe_tag = validate_tag(tag)
        cfg = _get_config()
        info = colab_exec_json(
            session,
            render_job_inspect_python(tag=safe_tag),
            timeout=60,
            colab_config=cfg.colab_config,
        )
        if not as_json:
            console.print(
                f"Job [bold]{safe_tag}[/bold]: state={info.get('state')} "
                f"pgid={info.get('pgid')} exit_code={info.get('exit_code')}"
            )
        return info

    _execute("jobs.status", as_json, _run)


@jobs_app.command("wait")
def jobs_wait(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    tag: Annotated[str, typer.Option("--tag", help="Job tag")],
    poll: Annotated[int, typer.Option("--poll", help="Poll interval in seconds")] = 30,
    timeout: Annotated[int, typer.Option("--timeout", help="Maximum wait time in seconds")] = 3600,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Wait until a background job finishes (or fails/stops/times out)."""

    def _run() -> dict[str, Any]:
        safe_tag = validate_tag(tag)
        cfg = _get_config()
        deadline = time.monotonic() + timeout
        while True:
            info = colab_exec_json(
                session,
                render_job_inspect_python(tag=safe_tag),
                timeout=60,
                colab_config=cfg.colab_config,
            )
            state = info.get("state")
            if state == "done":
                if not as_json:
                    console.print(f"[green]Job '{safe_tag}' completed (exit_code=0).[/green]")
                return info
            if state == "failed":
                raise BridgeError(
                    f"Background job '{safe_tag}' failed with exit_code={info.get('exit_code')}.",
                    error_class="UNKNOWN",
                    exit_code=ExitCode.UNKNOWN,
                    data={"state": "failed", "tag": safe_tag, "exit_code": info.get("exit_code")},
                )
            if state == "stopped":
                raise BridgeError(
                    f"Background job '{safe_tag}' was stopped.",
                    error_class="UNKNOWN",
                    exit_code=ExitCode.UNKNOWN,
                    data={"state": "stopped", "tag": safe_tag},
                )
            if state == "missing":
                raise BridgeError(
                    f"Background job '{safe_tag}' not found.",
                    error_class="UNKNOWN",
                    exit_code=ExitCode.UNKNOWN,
                    data={"state": "missing", "tag": safe_tag},
                )
            if time.monotonic() >= deadline:
                raise BridgeError(
                    f"Timed out waiting for job '{safe_tag}' after {timeout}s (state={state}).",
                    error_class="WAIT_TIMEOUT",
                    exit_code=ExitCode.WAIT_TIMEOUT,
                    retryable=True,
                )
            time.sleep(poll)

    _execute("jobs.wait", as_json, _run)


@jobs_app.command("stop")
def jobs_stop(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    tag: Annotated[str, typer.Option("--tag", help="Job tag")],
    grace: Annotated[int, typer.Option("--grace", help="Seconds to wait after SIGTERM before SIGKILL")] = 30,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Stop a background job by killing its process group."""

    def _run() -> dict[str, Any]:
        safe_tag = validate_tag(tag)
        cfg = _get_config()
        script = render_job_stop_script(tag=safe_tag, grace_s=grace)
        stop_to = min(cfg.exec_timeout, max(45, grace + 15))
        proc = colab_exec_bash(
            session,
            script,
            capture=True,
            timeout=stop_to,
            local_timeout=stop_to,
            colab_config=cfg.colab_config,
        )
        stopped = "JOB_STOPPED" in proc.stdout
        if not as_json:
            console.print(f"[green]Job '{safe_tag}' stopped.[/green]" if stopped else f"No job '{safe_tag}' found.")
        return {"session": session, "tag": safe_tag, "stopped": stopped}

    _execute("jobs.stop", as_json, _run)


@jobs_app.command("pause")
def jobs_pause(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    tag: Annotated[str, typer.Option("--tag", help="Job tag")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Pause a background job (SIGSTOP)."""

    def _run() -> dict[str, Any]:
        safe_tag = validate_tag(tag)
        cfg = _get_config()
        colab_exec_bash(
            session,
            render_job_signal_script(tag=safe_tag, sig="STOP"),
            capture=True,
            timeout=60,
            colab_config=cfg.colab_config,
        )
        if not as_json:
            console.print(f"[yellow]Job '{safe_tag}' paused.[/yellow]")
        return {"session": session, "tag": safe_tag, "state": "paused"}

    _execute("jobs.pause", as_json, _run)


@jobs_app.command("resume")
def jobs_resume(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    tag: Annotated[str, typer.Option("--tag", help="Job tag")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Resume a background job (SIGCONT)."""

    def _run() -> dict[str, Any]:
        safe_tag = validate_tag(tag)
        cfg = _get_config()
        colab_exec_bash(
            session,
            render_job_signal_script(tag=safe_tag, sig="CONT"),
            capture=True,
            timeout=60,
            colab_config=cfg.colab_config,
        )
        if not as_json:
            console.print(f"[green]Job '{safe_tag}' resumed.[/green]")
        return {"session": session, "tag": safe_tag, "state": "running"}

    _execute("jobs.resume", as_json, _run)


# ---------------------------------------------------------------------------
# Safe finish: validate backups before stopping watchers or the VM
# ---------------------------------------------------------------------------


def _validate_finish_plan(
    *, src: str | None, dest: str | None, pack_src: str | None, pack_name: str | None
) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
    """Return the requested push and pack pairs. Only omitted pairs skip a backup."""

    def pair(source: str | None, target: str | None, flags: str) -> tuple[str, str] | None:
        if source is None and target is None:
            return None
        if source is None or target is None or not source.strip() or not target.strip():
            raise BridgeError(
                f"finish requires {flags} together, both non-empty.",
                error_class="USAGE",
                exit_code=ExitCode.USAGE,
            )
        return source, target

    push_plan = pair(src, dest, "--src and --dest")
    pack_plan = pair(pack_src, pack_name, "--pack-src and --pack-name")
    if push_plan is not None:
        validate_vm_path(push_plan[0], label="finish --src")
        validate_remote_path_no_traversal(push_plan[1], label="finish --dest")
    if pack_plan is not None:
        validate_vm_path(pack_plan[0], label="finish --pack-src")
        validate_snapshot_name(pack_plan[1])
    return push_plan, pack_plan


def _should_stop_after_finish(*, no_stop: bool, keep_on_fail: bool, backup_failed: bool) -> bool:
    return not no_stop and not (keep_on_fail and backup_failed)


@app.command("finish")
def finish(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    src: Annotated[Optional[str], typer.Option("--src", help="Optional VM directory to push before stopping")] = None,
    dest: Annotated[Optional[str], typer.Option("--dest", help="Drive destination under colab_hub/outputs/")] = None,
    pack_src: Annotated[Optional[str], typer.Option("--pack-src", help="Optional VM directory to pack before stopping")] = None,
    pack_name: Annotated[Optional[str], typer.Option("--pack-name", help="Snapshot name if --pack-src is used")] = None,
    keep_on_fail: Annotated[bool, typer.Option("--keep-on-fail", help="Keep Colab VM running if final push/pack fails")] = False,
    no_stop: Annotated[bool, typer.Option("--no-stop", help="Skip `colab stop` (for orchestrators that stop separately)")] = False,
    retries: Annotated[int, typer.Option("--retries", help="Retry count for final push")] = 3,
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    backend: Annotated[Optional[str], typer.Option("--backend", help="VM transfer backend: 'rclone' or 'drive-api'")] = None,
    exec_timeout: Annotated[Optional[int], typer.Option("--exec-timeout", help="Inactivity timeout (s)")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Stop watchers and the VM. Optionally back up with --src/--dest and/or --pack-src/--pack-name."""
    t0 = time.monotonic()
    try:
        push_plan, pack_plan = _validate_finish_plan(src=src, dest=dest, pack_src=pack_src, pack_name=pack_name)
        cfg = _get_config(remote=remote, root=root, exec_timeout=exec_timeout, backend=backend)
    except BridgeError as exc:
        if as_json:
            emit_error("finish", exc.error_class, exc.message, exc.retryable)
        else:
            err_console.print(f"[red][{exc.error_class}][/red] {exc.message}")
        raise typer.Exit(int(exc.exit_code))

    pushed = False
    packed = False
    stopped = False
    errors: list[str] = []
    last_exc: Exception | None = None

    try:
        # 1. Stop all background watchers (process-group kill).
        try:
            colab_exec_bash(
                session,
                render_job_stop_script(tag=None, only_kind="watch", grace_s=30),
                capture=True,
                timeout=45,
                local_timeout=45,
                colab_config=cfg.colab_config,
            )
        except Exception as exc:
            errors.append(f"watch_stop: {exc}")

        # 2. Final push with retries and exponential backoff.
        if push_plan is not None:
            src, dest = push_plan
            target = cfg.resolve_remote(dest, default_subdir="outputs")
            push_script = render_transfer_script(
                op="copy",
                src=src,
                dest=target,
                mkdir_dest=False,
                transfers=8,
                checkers=16,
                drive_chunk_size="128M",
                backend=cfg.backend,
            )
            max_attempts = max(1, retries)
            for attempt in range(1, max_attempts + 1):
                try:
                    colab_exec_bash(
                        session,
                        push_script,
                        capture=False,
                        timeout=cfg.exec_timeout,
                        colab_config=cfg.colab_config,
                        stream_to_stderr=as_json,
                    )
                    pushed = True
                    if not as_json:
                        console.print(f"[green]Final push complete:[/green] {src} -> {target}")
                    break
                except Exception as exc:
                    last_exc = exc
                    errors.append(f"push attempt {attempt}/{max_attempts}: {exc}")
                    if attempt < max_attempts:
                        time.sleep(min(30, 2 ** (attempt - 1)))

        # 3. Optional final pack.
        if pack_plan is not None:
            pack_src, pack_name = pack_plan
            try:
                snap_dir = cfg.snapshot_dir(pack_name)
                created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                pack_script = render_pack_script(
                    src=pack_src,
                    name=pack_name,
                    snap_dir=snap_dir,
                    created_at=created_at,
                    tool_version=__version__,
                    backend=cfg.backend,
                )
                colab_exec_bash(
                    session,
                    pack_script,
                    capture=True,
                    timeout=cfg.exec_timeout,
                    colab_config=cfg.colab_config,
                )
                packed = True
                if not as_json:
                    console.print(f"[green]Final pack complete:[/green] {pack_src} -> {snap_dir}")
            except Exception as exc:
                last_exc = exc
                errors.append(f"pack: {exc}")
    finally:
        failed = (push_plan is not None and not pushed) or (pack_plan is not None and not packed)
        if _should_stop_after_finish(no_stop=no_stop, keep_on_fail=keep_on_fail, backup_failed=failed):
            if cfg.backend == "drive-api":
                try:
                    colab_exec_bash(
                        session,
                        render_cleanup_oauth_script(),
                        capture=True,
                        timeout=15,
                        local_timeout=15,
                        colab_config=cfg.colab_config,
                    )
                except Exception:
                    pass
            try:
                colab_stop(
                    session,
                    colab_config=cfg.colab_config,
                    capture=as_json,
                    stream_to_stderr=as_json,
                )
                stopped = True
            except Exception as exc:
                last_exc = exc
                failed = True
                errors.append(f"colab_stop: {exc}")

    result_data = {
        "session": session,
        "pushed": pushed,
        "packed": packed,
        "stopped": stopped,
        "errors": errors,
    }

    if failed:
        if isinstance(last_exc, CommandError):
            err_class, exit_code, retryable = classify_error(last_exc.stderr, last_exc.stdout, last_exc.returncode)
        elif isinstance(last_exc, BridgeError):
            err_class, exit_code, retryable = last_exc.error_class, last_exc.exit_code, last_exc.retryable
        else:
            err_class, exit_code, retryable = "UNKNOWN", ExitCode.UNKNOWN, False
        summary = "; ".join(errors)
        if as_json:
            emit_error("finish", err_class, summary, retryable, data=result_data)
        else:
            err_console.print(f"[red]Finish completed with errors (stopped={stopped}):[/red] {summary}")
        raise typer.Exit(int(exit_code))

    if as_json:
        emit_ok("finish", result_data, time.monotonic() - t0)
    else:
        stop_note = "stopped" if stopped else "left running per --no-stop"
        console.print(f"[green]Colab session '{session}' {stop_note}.[/green]")


@app.command("vm-info")
def vm_info(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    as_json: Annotated[bool, typer.Option("--json", help="Emit structured JSON on stdout")] = False,
) -> None:
    """Inspect Colab VM GPU, driver, CUDA version, Python version, and local disk space."""

    def _run() -> dict[str, Any]:
        cfg = _get_config()
        info = colab_exec_json(
            session,
            (
                "import platform, re, shutil, subprocess\n"
                "gpu = ''\n"
                "driver = ''\n"
                "cuda = ''\n"
                "if shutil.which('nvidia-smi'):\n"
                "    gpu = subprocess.run(['nvidia-smi', '--query-gpu=name,memory.total,memory.used', '--format=csv,noheader'], capture_output=True, text=True).stdout.strip()\n"
                "    driver = subprocess.run(['nvidia-smi', '--query-gpu=driver_version', '--format=csv,noheader'], capture_output=True, text=True).stdout.strip().splitlines()[0] if gpu else ''\n"
                "    smi_out = subprocess.run(['nvidia-smi'], capture_output=True, text=True).stdout\n"
                "    m = re.search(r'CUDA Version:\\s*([0-9.]+)', smi_out)\n"
                "    if m:\n"
                "        cuda = m.group(1)\n"
                "disk = shutil.disk_usage('/content')\n"
                "_result = {\n"
                "    'python': platform.python_version(),\n"
                "    'gpu': gpu or 'CPU',\n"
                "    'driver': driver or None,\n"
                "    'cuda': cuda or None,\n"
                "    'disk_total': disk.total,\n"
                "    'disk_free': disk.free,\n"
                "}\n"
            ),
            colab_config=cfg.colab_config,
        )
        if not as_json:
            extra = f" | Driver: {info.get('driver') or '-'} | CUDA: {info.get('cuda') or '-'}"
            console.print(
                f"Python: [bold]{info['python']}[/bold] | GPU: [bold]{info['gpu']}[/bold]{extra} | "
                f"/content Free: [bold]{_fmt_bytes(info['disk_free'])}[/bold] / {_fmt_bytes(info['disk_total'])}"
            )
        return info

    _execute("vm-info", as_json, _run)


if __name__ == "__main__":
    app()
