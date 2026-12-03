"""CLI entry point for colab-drive-bridge: universal Colab <-> Google Drive bridge."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.table import Table

from colab_drive_bridge.config import BridgeConfig
from colab_drive_bridge.runners import (
    CommandError,
    colab_exec_bash,
    colab_exec_json,
    ensure_binary,
    quote_sh,
    run_local,
    run_rclone,
)

app = typer.Typer(
    name="colab-drive-bridge",
    help="Universal automated bridge between Google Colab VMs and Google Drive.",
    no_args_is_help=True,
)
drive_app = typer.Typer(help="Inspect and manage Google Drive storage and files.", no_args_is_help=True)
watch_app = typer.Typer(help="Manage background auto-sync daemons on a Colab VM.", no_args_is_help=True)
app.add_typer(drive_app, name="drive")
app.add_typer(watch_app, name="watch")

console = Console()
err_console = Console(stderr=True)


def _fmt_bytes(num: int | float | None) -> str:
    if num is None or num < 0:
        return "-"
    val = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(val) < 1024.0 or unit == "TiB":
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TiB"


def _get_config(remote: str | None = None, root: str | None = None) -> BridgeConfig:
    return BridgeConfig.from_env(remote_name=remote, hub_root=root)


def _require_rclone_conf(cfg: BridgeConfig) -> Path:
    if not cfg.rclone_conf or not cfg.rclone_conf.is_file():
        err_console.print(
            "[red]Local rclone.conf not found.[/red]\n"
            f"Run: [bold]rclone config create {cfg.remote_name} drive[/bold] to authorize Google Drive once."
        )
        raise typer.Exit(1)
    return cfg.rclone_conf


# ---------------------------------------------------------------------------
# Drive commands (local -> Google Drive)
# ---------------------------------------------------------------------------


@drive_app.command("about")
def drive_about(
    remote: Annotated[Optional[str], typer.Option("--remote", "-r", help="rclone remote name")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print raw JSON output")] = False,
) -> None:
    """Show Google Drive storage quota (total, used, free, trash)."""
    cfg = _get_config(remote=remote)
    conf = _require_rclone_conf(cfg)
    proc = run_rclone(["about", f"{cfg.remote_name}:", "--json"], rclone_conf=conf)
    data = json.loads(proc.stdout)
    if as_json:
        typer.echo(json.dumps(data, indent=2, ensure_ascii=False))
        return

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


@drive_app.command("ls")
def drive_ls(
    path: Annotated[str, typer.Argument(help="Path under colab_hub/ (or /... for Drive root)")] = "",
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    recursive: Annotated[bool, typer.Option("--recursive", "-R")] = False,
) -> None:
    """List files and folders on Google Drive."""
    cfg = _get_config(remote=remote, root=root)
    conf = _require_rclone_conf(cfg)
    target = cfg.resolve_remote(path)
    args = ["lsjson", target]
    if recursive:
        args.append("-R")
    try:
        proc = run_rclone(args, rclone_conf=conf)
    except CommandError as exc:
        if "directory not found" in exc.stderr.lower():
            console.print(f"[yellow]Remote path does not exist yet:[/yellow] {target}")
            return
        raise
    items = json.loads(proc.stdout)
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


@drive_app.command("size")
def drive_size(
    path: Annotated[str, typer.Argument(help="Path under colab_hub/ (or /... for Drive root)")] = "",
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
) -> None:
    """Show total object count and size for a Google Drive folder."""
    cfg = _get_config(remote=remote, root=root)
    conf = _require_rclone_conf(cfg)
    target = cfg.resolve_remote(path)
    proc = run_rclone(["size", target, "--json"], rclone_conf=conf)
    data = json.loads(proc.stdout)
    console.print(f"[bold]{target}[/bold]: {data.get('count', 0)} files, {_fmt_bytes(data.get('bytes', 0))}")


@drive_app.command("snapshots")
def drive_snapshots(
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
) -> None:
    """List all packed .tar.zst snapshots stored under colab_hub/snapshots/."""
    cfg = _get_config(remote=remote, root=root)
    conf = _require_rclone_conf(cfg)
    base = cfg.resolve_remote("", default_subdir="snapshots")
    try:
        proc = run_rclone(["lsjson", base, "--dirs-only"], rclone_conf=conf)
    except CommandError as exc:
        if "directory not found" in exc.stderr.lower():
            console.print(f"[yellow]No snapshots directory yet:[/yellow] {base}")
            return
        raise
    dirs = json.loads(proc.stdout)
    table = Table(title=f"Saved Snapshots ({base})")
    table.add_column("Name", style="cyan")
    table.add_column("Source Path")
    table.add_column("Archive Size", justify="right")
    table.add_column("Created (UTC)")
    table.add_column("Note")

    for entry in dirs:
        name = entry["Name"]
        snap_dir = f"{base}/{name}"
        meta: dict[str, str] = {}
        try:
            meta_proc = run_rclone(["cat", f"{snap_dir}/meta.json"], rclone_conf=conf)
            meta = json.loads(meta_proc.stdout)
        except Exception:
            pass
        size_str = "-"
        try:
            sz_proc = run_rclone(["size", snap_dir, "--json"], rclone_conf=conf)
            size_str = _fmt_bytes(json.loads(sz_proc.stdout).get("bytes"))
        except Exception:
            pass
        table.add_row(
            name,
            meta.get("source_path", "-"),
            size_str,
            meta.get("created_at", "-"),
            meta.get("note", ""),
        )
    console.print(table)


@drive_app.command("rm")
def drive_rm(
    path: Annotated[str, typer.Argument(help="Path under colab_hub/ (or /... for Drive root) to purge")],
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Confirm deletion")] = False,
) -> None:
    """Delete a file or directory on Google Drive."""
    cfg = _get_config(remote=remote, root=root)
    conf = _require_rclone_conf(cfg)
    target = cfg.resolve_remote(path)
    if not yes:
        typer.confirm(f"Permanently delete {target} on Google Drive?", abort=True)
    try:
        run_rclone(["purge", target], rclone_conf=conf)
    except CommandError:
        run_rclone(["deletefile", target], rclone_conf=conf)
    console.print(f"[green]Deleted:[/green] {target}")


# ---------------------------------------------------------------------------
# Colab VM bootstrap
# ---------------------------------------------------------------------------


@app.command("bootstrap")
def bootstrap(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
) -> None:
    """Install rclone + zstd on a Colab VM and inject local rclone.conf securely."""
    cfg = _get_config(remote=remote, root=root)
    conf = _require_rclone_conf(cfg)
    conf_b64 = base64.b64encode(conf.read_bytes()).decode("ascii")

    script = f"""
set -euo pipefail
if ! command -v zstd >/dev/null 2>&1; then
  apt-get update -qq && apt-get install -y -qq zstd >/dev/null
fi
if ! command -v rclone >/dev/null 2>&1; then
  curl -fsSL https://rclone.org/install.sh | bash >/dev/null
fi
mkdir -p /root/.config/rclone
printf '%s' {quote_sh(conf_b64)} | base64 -d > /root/.config/rclone/rclone.conf
chmod 600 /root/.config/rclone/rclone.conf
rclone about {quote_sh(cfg.remote_name + ':')} --json >/dev/null
rclone mkdir {quote_sh(cfg.resolve_remote('', default_subdir='snapshots'))}
rclone mkdir {quote_sh(cfg.resolve_remote('', default_subdir='files'))}
rclone mkdir {quote_sh(cfg.resolve_remote('', default_subdir='outputs'))}
echo "BOOTSTRAP_OK"
"""
    colab_exec_bash(session, script, capture=False)
    console.print(f"[green]Colab session '{session}' is bridged to {cfg.remote_name}:{cfg.hub_root}/[/green]")


# ---------------------------------------------------------------------------
# Direct file/folder transfer: push (Colab -> Drive) & pull (Drive -> Colab)
# ---------------------------------------------------------------------------


@app.command("push")
def push(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    src: Annotated[str, typer.Argument(help="Source file or directory on Colab VM (e.g. /content/output)")],
    dest: Annotated[str, typer.Argument(help="Destination path on Drive (under colab_hub/files/ or /... for root)")],
    sync: Annotated[bool, typer.Option("--sync", help="Use rclone sync (mirror) instead of rclone copy")] = False,
    exclude: Annotated[list[str], typer.Option("--exclude", help="Glob patterns to exclude")] = [],
    transfers: Annotated[int, typer.Option("--transfers", help="Parallel transfer count")] = 8,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview changes without transferring")] = False,
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
) -> None:
    """Copy or sync ANY file/directory directly from Colab VM to Google Drive."""
    cfg = _get_config(remote=remote, root=root)
    target = cfg.resolve_remote(dest, default_subdir="files")
    op = "sync" if sync else "copy"
    flags = [f"--transfers={transfers}", "--fast-list", "--stats=10s", "-v"]
    if dry_run:
        flags.append("--dry-run")
    for pat in exclude:
        flags.append(f"--exclude={pat}")

    cmd_parts = ["rclone", op, src, target, *flags]
    script = " ".join(quote_sh(p) for p in cmd_parts)
    colab_exec_bash(session, script, capture=False)
    console.print(f"[green]Pushed[/green] {src} -> {target}")


@app.command("pull")
def pull(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    src: Annotated[str, typer.Argument(help="Source path on Drive (under colab_hub/files/ or /... for root)")],
    dest: Annotated[str, typer.Argument(help="Destination path on Colab VM (e.g. /content/models)")],
    sync: Annotated[bool, typer.Option("--sync", help="Use rclone sync (mirror) instead of rclone copy")] = False,
    exclude: Annotated[list[str], typer.Option("--exclude", help="Glob patterns to exclude")] = [],
    transfers: Annotated[int, typer.Option("--transfers", help="Parallel transfer count")] = 8,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview changes without transferring")] = False,
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
) -> None:
    """Copy or sync ANY file/directory directly from Google Drive to Colab VM."""
    cfg = _get_config(remote=remote, root=root)
    source = cfg.resolve_remote(src, default_subdir="files")
    op = "sync" if sync else "copy"
    flags = [f"--transfers={transfers}", "--fast-list", "--stats=10s", "-v"]
    if dry_run:
        flags.append("--dry-run")
    for pat in exclude:
        flags.append(f"--exclude={pat}")

    cmd_parts = ["rclone", op, source, dest, *flags]
    script = f"mkdir -p {quote_sh(dest)}\n" + " ".join(quote_sh(p) for p in cmd_parts)
    colab_exec_bash(session, script, capture=False)
    console.print(f"[green]Pulled[/green] {source} -> {dest}")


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
    zstd_level: Annotated[int, typer.Option("--level", help="zstd compression level (1-9, default 3)")] = 3,
    stream: Annotated[bool, typer.Option("--stream", help="Stream directly via rclone rcat instead of staging to /tmp (uses less VM disk, less resilient to API blips)")] = False,
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
) -> None:
    """Compress ANY Colab directory into a single .tar.zst snapshot and upload to Drive.

    Ideal for Python venvs, node_modules, git repos, small-file datasets, or SQLite folders.
    If the directory is a Python virtualenv, also exports requirements.txt for fallback rebuilds.
    """
    cfg = _get_config(remote=remote, root=root)
    snap_dir = cfg.snapshot_dir(name)
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    exclude_args = " ".join(f"--exclude={quote_sh(p)}" for p in ("__pycache__", "*.pyc", ".cache", *exclude))
    src_clean = src.rstrip("/")
    parent_dir = str(Path(src_clean).parent).replace("\\", "/")
    base_name = Path(src_clean).name

    meta = {
        "name": name,
        "source_path": src_clean,
        "parent_dir": parent_dir,
        "base_name": base_name,
        "created_at": created_at,
        "note": note,
    }
    meta_json = json.dumps(meta, indent=2, ensure_ascii=False)

    if stream:
        upload_block = f"""tar {exclude_args} -C {quote_sh(parent_dir)} -cf - {quote_sh(base_name)} \\
  | zstd -T0 -{zstd_level} -q \\
  | rclone rcat {quote_sh(snap_dir + '/archive.tar.zst')}
rclone copy "$TMP_DIR" {quote_sh(snap_dir)}"""
    else:
        upload_block = f"""tar {exclude_args} -C {quote_sh(parent_dir)} -cf - {quote_sh(base_name)} \\
  | zstd -T0 -{zstd_level} -q -o "$TMP_DIR/archive.tar.zst"
rclone copy "$TMP_DIR" {quote_sh(snap_dir)} --transfers 4 --drive-chunk-size 64M --stats 15s --stats-one-line"""

    script = f"""
set -euo pipefail
if [ ! -e {quote_sh(src_clean)} ]; then
  echo "Source path does not exist: {src_clean}" >&2
  exit 1
fi
TMP_DIR="/tmp/colab_bridge_pack_{quote_sh(name)}"
rm -rf "$TMP_DIR" && mkdir -p "$TMP_DIR"
cat <<'EOF_META' > "$TMP_DIR/meta.json"
{meta_json}
EOF_META
if [ -x {quote_sh(src_clean + '/bin/pip')} ]; then
  {quote_sh(src_clean + '/bin/pip')} freeze > "$TMP_DIR/requirements.txt" || true
fi
rclone mkdir {quote_sh(snap_dir)}
{upload_block}
rm -rf "$TMP_DIR"
echo "PACK_OK: {snap_dir}"
"""
    colab_exec_bash(session, script, capture=False)
    console.print(f"[green]Snapshot saved:[/green] {src_clean} -> {snap_dir}/archive.tar.zst")


@app.command("unpack")
def unpack(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    name: Annotated[str, typer.Option("--name", "-n", help="Snapshot name on Drive")],
    dest: Annotated[Optional[str], typer.Option("--dest", "-d", help="Override target parent dir (defaults to original parent_dir in meta.json)")] = None,
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
) -> None:
    """Download and stream-extract a .tar.zst snapshot from Drive onto Colab local SSD."""
    cfg = _get_config(remote=remote, root=root)
    snap_dir = cfg.snapshot_dir(name)

    dest_expr = quote_sh(dest) if dest else ""
    script = f"""
set -euo pipefail
TARGET_PARENT={dest_expr if dest_expr else '""'}
if [ -z "$TARGET_PARENT" ]; then
  META_JSON=$(rclone cat {quote_sh(snap_dir + '/meta.json')})
  TARGET_PARENT=$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(d.get("parent_dir","/content"))' "$META_JSON")
fi
mkdir -p "$TARGET_PARENT"
rclone cat {quote_sh(snap_dir + '/archive.tar.zst')} \
  | zstd -d -T0 -q \
  | tar -C "$TARGET_PARENT" -xf -
echo "UNPACK_OK -> $TARGET_PARENT"
"""
    colab_exec_bash(session, script, capture=False)
    console.print(f"[green]Snapshot restored:[/green] {snap_dir}/archive.tar.zst")


# ---------------------------------------------------------------------------
# Background periodic auto-sync daemon (anti-disconnect checkpoint protection)
# ---------------------------------------------------------------------------


@watch_app.command("start")
def watch_start(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    src: Annotated[str, typer.Argument(help="Colab VM directory to watch (e.g. /content/output)")],
    dest: Annotated[str, typer.Argument(help="Drive destination under colab_hub/outputs/ (or /... for root)")],
    interval: Annotated[int, typer.Option("--interval", "-i", help="Sync interval in seconds")] = 180,
    tag: Annotated[str, typer.Option("--tag", help="Watcher identifier")] = "default",
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
) -> None:
    """Start a background periodic rclone copy daemon on the Colab VM."""
    cfg = _get_config(remote=remote, root=root)
    target = cfg.resolve_remote(dest, default_subdir="outputs")
    pid_file = f"/tmp/colab_bridge_watch_{tag}.pid"
    log_file = f"/tmp/colab_bridge_watch_{tag}.log"

    script = f"""
set -euo pipefail
if [ -f {quote_sh(pid_file)} ] && kill -0 "$(cat {quote_sh(pid_file)})" 2>/dev/null; then
  echo "Watcher '{tag}' is already running (PID $(cat {quote_sh(pid_file)}))."
  exit 0
fi
nohup bash -c '
  while true; do
    if [ -d {quote_sh(src)} ]; then
      echo "[$(date -u +%FT%TZ)] syncing {src} -> {target}"
      rclone copy {quote_sh(src)} {quote_sh(target)} --transfers=4 --fast-list || true
    fi
    sleep {interval}
  done
' > {quote_sh(log_file)} 2>&1 &
echo $! > {quote_sh(pid_file)}
echo "WATCH_STARTED pid=$(cat {quote_sh(pid_file)}) interval={interval}s log={log_file}"
"""
    colab_exec_bash(session, script, capture=False)
    console.print(f"[green]Watcher '{tag}' started[/green]: {src} -> {target} every {interval}s")


@watch_app.command("stop")
def watch_stop(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    tag: Annotated[str, typer.Option("--tag", help="Watcher identifier")] = "default",
) -> None:
    """Stop a running background sync daemon on the Colab VM."""
    pid_file = f"/tmp/colab_bridge_watch_{tag}.pid"
    script = f"""
if [ -f {quote_sh(pid_file)} ]; then
  PID=$(cat {quote_sh(pid_file)})
  kill "$PID" 2>/dev/null || true
  rm -f {quote_sh(pid_file)}
  echo "WATCH_STOPPED pid=$PID"
else
  echo "No watcher '{tag}' found."
fi
"""
    colab_exec_bash(session, script, capture=False)


# ---------------------------------------------------------------------------
# Safe finish: final sync + stop Colab VM
# ---------------------------------------------------------------------------


@app.command("finish")
def finish(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
    src: Annotated[Optional[str], typer.Option("--src", help="Optional VM directory to push before stopping")] = None,
    dest: Annotated[Optional[str], typer.Option("--dest", help="Drive destination under colab_hub/outputs/")] = None,
    pack_src: Annotated[Optional[str], typer.Option("--pack-src", help="Optional VM directory to pack before stopping")] = None,
    pack_name: Annotated[Optional[str], typer.Option("--pack-name", help="Snapshot name if --pack-src is used")] = None,
    remote: Annotated[Optional[str], typer.Option("--remote", "-r")] = None,
    root: Annotated[Optional[str], typer.Option("--root")] = None,
) -> None:
    """Stop watchers, perform a final backup to Drive, and stop the Colab VM."""
    colab_exec_bash(
        session,
        "for f in /tmp/colab_bridge_watch_*.pid; do [ -f \"$f\" ] && kill \"$(cat \"$f\")\" 2>/dev/null || true; rm -f \"$f\"; done",
        capture=True,
    )
    if src and dest:
        cfg = _get_config(remote=remote, root=root)
        target = cfg.resolve_remote(dest, default_subdir="outputs")
        colab_exec_bash(
            session,
            f"rclone copy {quote_sh(src)} {quote_sh(target)} --transfers=8 --fast-list -v",
            capture=False,
        )
        console.print(f"[green]Final push complete:[/green] {src} -> {target}")
    if pack_src and pack_name:
        pack(session=session, src=pack_src, name=pack_name, remote=remote, root=root)

    ensure_binary("colab", "Install with: uv tool install google-colab-cli")
    run_local(["colab", "stop", "-s", session], capture=False)
    console.print(f"[green]Colab session '{session}' safely backed up and stopped.[/green]")


@app.command("vm-info")
def vm_info(
    session: Annotated[str, typer.Option("--session", "-s", help="Colab session name")],
) -> None:
    """Inspect Colab VM GPU, Python version, and local disk space."""
    info = colab_exec_json(
        session,
        (
            "import platform, shutil, subprocess\n"
            "gpu = subprocess.run(['nvidia-smi', '--query-gpu=name,memory.total,memory.used', '--format=csv,noheader'], capture_output=True, text=True).stdout.strip() if shutil.which('nvidia-smi') else ''\n"
            "disk = shutil.disk_usage('/content')\n"
            "_result = {'python': platform.python_version(), 'gpu': gpu or 'CPU', 'disk_total': disk.total, 'disk_free': disk.free}\n"
        ),
    )
    console.print(
        f"Python: [bold]{info['python']}[/bold] | GPU: [bold]{info['gpu']}[/bold] | "
        f"/content Free: [bold]{_fmt_bytes(info['disk_free'])}[/bold] / {_fmt_bytes(info['disk_total'])}"
    )


if __name__ == "__main__":
    app()
