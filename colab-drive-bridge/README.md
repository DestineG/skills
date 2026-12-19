# colab-drive-bridge

Universal automated bridge between **Google Colab VMs** and **Google Drive**, managed with `uv` and `pyproject.toml`.

## VM transfer backends

Use the same backend for `bootstrap`, transfers, and `finish`. Local `drive` commands always use rclone.

| Backend | Default for | What `bootstrap` uploads |
| --- | --- | --- |
| `rclone` | Standalone CLI | Local `rclone.conf` for use by rclone on the VM. A custom OAuth client is optional. |
| `drive-api` | `colab-ml-runner` | The Python Drive v3 client and OAuth credentials from the selected remote in `rclone.conf`. Requires `client_id`, `client_secret`, and a token containing `refresh_token`. |

Pass `--backend drive-api` per command or set `COLAB_BRIDGE_BACKEND=drive-api` for the session. See [OAuth client setup](SKILL.md#google-drive-oauth-client) for configuration.

## Finishing a session

`finish -s work` stops watchers and the VM without a backup. Add either or both pairs to back up first.

- `--src /content/out --dest run-01` pushes files under `colab_hub/outputs/run-01` with retries.
- `--pack-src /content/env --pack-name env1` creates a snapshot under `colab_hub/snapshots/env1`.

An incomplete pair exits with `USAGE` (2) before contacting the VM. By default the VM stops even if a backup fails. Use `--keep-on-fail` to leave it running on backup failure or `--no-stop` to skip VM shutdown unconditionally.

## Features
- **Structured `--json` contract & exit codes**: Every command supports `--json` (single JSON object on stdout; logs/progress on stderr) and deterministic exit codes (`0` OK, `3` AUTH, `4` UNAVAILABLE, `5` NOT_FOUND, `6` TRANSIENT, `7` INTEGRITY, `8` GUARDRAIL, `10` WAIT_TIMEOUT).
- **VM bootstrap** uses `colab upload` to keep credentials out of `colab exec` history. Use `--conf-only` to refresh credentials.
- **Heartbeat-backed remote execution**: Base64-staged bash scripts (zero nested-quote bugs) executed via `Popen` line-streaming with a 20s heartbeat thread so long transfers never trip `colab exec --timeout`.
- **Direct sync** with `push` or `pull` requires `--yes` for destructive `--sync`. Use `pull --background --tag <T>` for async prefetch.
- **Checksummed snapshots** use `pack` to upload a temporary archive, rename it, and record its checksum, size, and Python version in `meta.json`. By default `unpack` verifies SHA-256 (exit `7` on mismatch) and warns on Python version mismatch.
- **Process-group watcher & jobs (`watch`, `jobs`)**: `setsid` process groups for clean `stop`, `pause` (`SIGSTOP`), `resume` (`SIGCONT`), `status`, `list`, and `wait`.
- **Local Drive tools (`drive`)**: `about`, `ls`, `size`, `snapshots`, `rm` (guarded), `dedupe`, `upload`, `download`/`get`, `cat`, `exists` — all local, no VM needed.

## Quick Start

Replace `<SKILL_DIR>` with the directory containing this README and `pyproject.toml`.

```powershell
# 1. One-time Google Drive authorization
rclone config create gdrive drive

# 2. Check Drive storage
uv run --project "<SKILL_DIR>" colab-drive-bridge drive about --json

# 3. Run unit tests
Set-Location "<SKILL_DIR>"
uv run pytest -v
```
