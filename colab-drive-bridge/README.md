# colab-drive-bridge

Universal automated bridge between **Google Colab VMs** and **Google Drive**, managed with `uv` and `pyproject.toml`.

## Features
- **Structured `--json` contract & exit codes**: Every command supports `--json` (single JSON object on stdout; logs/progress on stderr) and deterministic exit codes (`0` OK, `3` AUTH, `4` UNAVAILABLE, `5` NOT_FOUND, `6` TRANSIENT, `7` INTEGRITY, `8` GUARDRAIL, `10` WAIT_TIMEOUT).
- **Zero-leak VM bootstrap (`bootstrap`)**: Uploads local `rclone.conf` via `colab upload` (never leaking `refresh_token` into `colab exec` history), supports `--conf-only` hot-reload, and warns if no custom Google Drive `client_id` is configured.
- **Heartbeat-backed remote execution**: Base64-staged bash scripts (zero nested-quote bugs) executed via `Popen` line-streaming with a 20s heartbeat thread so long transfers never trip `colab exec --timeout`.
- **Direct sync (`push` / `pull`)**: Tuned `rclone copy/sync` (`--drive-chunk-size=128M`, `--checkers=16`, `--retries=5`, `--multi-thread-streams=4`), `--yes` guard for `--sync`, and `pull --background --tag <T>` for async prefetch.
- **Atomic checksummed snapshots (`pack` / `unpack`)**: Uploads to `.partial` then `rclone moveto`, records `sha256`, `bytes`, `python_version` in `meta.json`; `unpack` stages, verifies `sha256` (exit `7` on mismatch), warns on Python mismatch, and atomically moves into place.
- **Process-group watcher & jobs (`watch`, `jobs`)**: `setsid` process groups for clean `stop`, `pause` (`SIGSTOP`), `resume` (`SIGCONT`), `status`, `list`, and `wait`.
- **Guaranteed teardown (`finish`)**: Stops watchers, retries final push/pack, and executes `colab stop` in `finally` (opt out via `--keep-on-fail` or `--no-stop`).
- **Local Drive tools (`drive`)**: `about`, `ls`, `size`, `snapshots`, `rm` (guarded), `dedupe`, `upload`, `download`/`get`, `cat`, `exists` — all local, no VM needed.

## Quick Start

```powershell
# 1. One-time Google Drive authorization
rclone config create gdrive drive

# 2. Check Drive storage
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive about --json

# 3. Run unit tests
Set-Location "D:\Projects\tools\skills\colab-drive-bridge"
uv run pytest -v
```
