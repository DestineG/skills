---
name: colab-drive-bridge
description: >-
  Transfer data between Google Colab VMs and Google Drive using colab-cli with rclone or the Drive API.
  Use when the user asks to back up, restore, sync, pack, or transfer ANY files, directories,
  Python environments, datasets, model weights, checkpoints, or outputs between Colab and Google Drive,
  or to inspect Google Drive storage usage and snapshots.
---

# Skill: Colab ↔ Google Drive Universal Bridge

Automate bi-directional data, environment, dataset, model, and checkpoint flow between disposable **Google Colab** VMs and persistent **Google Drive** storage without interactive FUSE mounts.

## Tool Invocation

Run the skill CLI from any working directory using `uv`:

```powershell
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge <command>
```

Global options (before subcommand):
- `--exec-timeout <seconds>` — Inactivity timeout for `colab exec` (default `1800`; remote wrapper emits a heartbeat every 20s and a `__CDB_RC__=<rc>` exit-code sentinel so long transfers never trip idle timeouts and remote failures are never swallowed).
- `--colab-config <path>` (or `$env:COLAB_CLI_CONFIG`) — Isolate `colab` CLI session state file for parallel runs.
- `-v / --verbose` — Show full tracebacks on error.

Environment variables (shared with `colab-operator`):
- `COLAB_OP_PROXY` — Injected into `HTTP_PROXY`/`HTTPS_PROXY` (with `NO_PROXY=localhost,127.0.0.1,::1`) for `colab` subprocesses on Windows.
- `COLAB_OP_AUTH` — Passed as `colab --auth <oauth2|adc>`.

Every subcommand supports `--json`: stdout emits **only** one JSON object (`{"ok":true,"cmd":"...","data":{...},"duration_s":...}` or `{"ok":false,"cmd":"...","error":{"class":"...","message":"...","retryable":...}}`), and all logs/streaming output go to stderr.

### Exit Codes
| Code | Class | Meaning |
| :--- | :--- | :--- |
| `0` | `OK` | Success |
| `1` | `UNKNOWN` | Unclassified error |
| `2` | `USAGE` | Invalid CLI arguments |
| `3` | `AUTH` | 401/403/`invalid_grant`/`unauthorized_client` or missing `rclone.conf` |
| `4` | `UNAVAILABLE` | 400 quota/GPU unavailable |
| `5` | `NOT_FOUND` | 404 / session terminated or preempted |
| `6` | `TRANSIENT` | Network/timeout/429/5xx (retryable) |
| `7` | `INTEGRITY` | `sha256` checksum mismatch on `unpack` |
| `8` | `GUARDRAIL` | Blocked by safety guardrail |
| `10` | `WAIT_TIMEOUT` | `jobs wait` timed out |

## Choose a VM backend

Use one backend from `bootstrap` through `finish`. Local `drive` commands always use rclone.

- **`rclone`** is the standalone CLI default. Bootstrap uploads `rclone.conf` for rclone on the VM. A custom OAuth client is optional.
- **`drive-api`** is the `colab-ml-runner` default. Bootstrap uploads a Python Drive v3 client and the selected remote's OAuth credentials. Its local `rclone.conf` section must include `client_id`, `client_secret`, and a `token` with `refresh_token`. See [OAuth setup](#google-drive-oauth-client).

Pass `--backend drive-api` before each subcommand or set `COLAB_BRIDGE_BACKEND=drive-api` once in PowerShell with `$env:COLAB_BRIDGE_BACKEND = "drive-api"`.

## Choose a transfer mode

| Use Case | Command | Why |
| :--- | :--- | :--- |
| Large files and incremental outputs | `push` / `pull` | Copy files directly. Use `pull --background --tag <T>` for async prefetch. |
| Many small files or environments | `pack` / `unpack` | Save a `.tar.zst` archive with `meta.json`. By default, restore verifies SHA-256 before moving files into place. |
| Long training runs | `watch start/stop/pause/resume/status/list` | Periodically copy checkpoints, excluding `*.tmp`, `*.partial`, and `*.lock`. Pause during benchmarks. |
| Background IO jobs | `jobs list/status/wait/stop/pause/resume` | Manage `pull --background` and watchers uniformly. |
| Session teardown | `finish` | Stop watchers, optionally push with retries and/or pack once, then stop the VM. |
| Local Drive inspection & transfer (no VM needed) | `drive about/ls/size/snapshots/rm/dedupe/upload/download/get/cat/exists` | Runs local `rclone` directly against Google Drive. |

## Drive Path Conventions

Default remote is `gdrive:` and default hub folder is `colab_hub/`:
- `colab_hub/snapshots/<name>/` — Atomic `.tar.zst` archives (`archive.tar.zst`, `meta.json`, optional `requirements.txt`).
- `colab_hub/files/...` — Direct `push` / `pull` files, models, datasets, workspaces.
- `colab_hub/outputs/...` — Training outputs, checkpoints, logs.
- Prefix a path with `/` (e.g. `/MyFolder`) to target Drive root. With rclone, `remote:path` selects an explicit remote.

## Standard Workflows

### 1. Inspect & Transfer on Google Drive Locally (No VM Needed)
```powershell
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive about --json
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive snapshots --json
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive upload .\plan.toml runs/exp1/plan.toml --json
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive exists runs/exp1/plan.toml --json
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive cat runs/exp1/plan.toml
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive download runs/exp1/plan.toml .\downloaded.toml
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive dedupe outputs/run-01 --mode newest
```

### 2. Bootstrap a Colab Session
```powershell
colab new -s work --gpu L4
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge bootstrap -s work

# Refresh credentials without reinstalling tools
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge bootstrap -s work --conf-only
```

### 3. Atomic Checksummed Snapshot & Restore (`pack` / `unpack`)
```powershell
# Save any directory as an atomic, sha256-checksummed snapshot (zstd level 1-19)
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge pack -s work /content/.venv --name py312-torch --note "PyTorch + AI Toolkit" --json

# Restore on a brand-new VM (stages, verifies sha256, checks python_version mismatch)
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge unpack -s work --name py312-torch --json

# Overwrite existing directory or stream-extract (skips sha256):
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge unpack -s work --name py312-torch --force
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge unpack -s work --name py312-torch --stream
```

### 4. Direct Push / Pull & Background Prefetch
```powershell
# Pull model weights from Drive to Colab SSD
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge pull -s work models/flux-dev /content/models/flux-dev

# Background prefetch + wait
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge pull -s work models/qwen7b /content/models/qwen7b --background --tag prefetch-qwen --json
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge jobs wait -s work --tag prefetch-qwen --json

# Push outputs from Colab to Drive (destructive --sync requires --yes)
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge push -s work /content/output outputs/run-01
```

### 5. Periodic Auto-Backup + Quiet Pause + Safe Stop

`finish -s work` alone stops watchers and the VM without a backup. For a final push, supply `--src` and `--dest` together. For a snapshot, supply `--pack-src` and `--pack-name` together. You can use both pairs. Incomplete pairs exit 2 before any VM action.

By default, backup failure still stops the VM. Use `--keep-on-fail` to keep it running after a failed backup, or `--no-stop` to leave shutdown to an orchestrator.

```powershell
# Start background checkpoint sync every 3 minutes
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge watch start -s work /content/output run-01 --interval 180

# Pause during latency benchmarks, then resume
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge watch pause -s work --tag default
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge watch resume -s work --tag default

# Stop the VM only after the final push succeeds
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge finish -s work --src /content/output --dest run-01 --keep-on-fail --json
```

## Rules & Safety Guardrails (Exit Code 8)
- **Remote-first bandwidth rule (local proxy approval required)**: Large external dataset downloads and bulk Drive uploads (`> 100 MB` single or cumulative) MUST run on a Colab VM (`push`/`pull`/`pack`) over Google's internal network by default. Never silently fall back to local `drive upload`/`download` or local data fetching over the user's proxy when Colab is unavailable — always disclose the estimated traffic and ask for explicit user approval first.
- Any VM path targeting `/content/drive` (FUSE mount) or containing `..` traversal is rejected with exit code `8` (`GUARDRAIL`). Always operate on Colab local SSD (`/content/...`).
- `drive rm` rejects empty paths, `/`, `<remote>:`, hub root (`colab_hub`), and `..` paths with exit code `8`.
- `push --sync` and `pull --sync` require `--yes`, otherwise rejected with exit code `8`.
- `bootstrap` uses `colab upload` to keep credentials out of `colab exec` history. With `drive-api`, `finish` attempts to remove VM OAuth files immediately before stopping the VM.
- Always call `finish` (or `colab stop -s <name>`) once backup is confirmed so idle VMs do not burn compute units.

## Google Drive OAuth client

`drive-api` requires a dedicated client. With `rclone`, a dedicated client avoids sharing rclone's public API quota.
1. Open [Google Cloud Console](https://console.cloud.google.com/), enable **Google Drive API** (`apis/library/drive.googleapis.com`).
2. Under **Google Auth Platform → Audience**, choose **External** and click **PUBLISH APP** (switch Publishing status from `Testing` to `In production` — no Google verification submission is needed for personal use; this prevents Google's forced **7-day test refresh token expiry**).
3. Under **Clients → Create Client**, pick **Desktop app** and copy `Client ID` + `Client Secret`.
4. Update local `rclone.conf`, re-authorize, and verify:
   ```powershell
   rclone config update gdrive client_id "<CLIENT_ID>" client_secret "<CLIENT_SECRET>"
   rclone config reconnect gdrive:
   rclone lsd gdrive:
   ```
   *(When the browser shows **"Google hasn't verified this app"**, click **Advanced → Go to `<App Name>` (unsafe) → Continue** — this is expected for an unverified personal production Desktop App. Windows proxy note: if `reconnect` hangs after `Got code` or fails with `unauthorized_client`, set `$env:HTTP_PROXY` / `$env:HTTPS_PROXY` to your local proxy in PowerShell before running `rclone config reconnect gdrive:` so rclone can reach `oauth2.googleapis.com` to save the new token.)*
5. Hot-reload onto any running VM with `colab-drive-bridge bootstrap -s <session> --conf-only`.
