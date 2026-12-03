---
name: colab-drive-bridge
description: >-
  Universal automated bridge between Google Colab VMs and Google Drive via rclone and colab-cli.
  Use when the user asks to back up, restore, sync, pack, or transfer ANY files, directories,
  Python environments, datasets, model weights, checkpoints, or outputs between Colab and Google Drive,
  or to inspect Google Drive storage usage and snapshots.
---

# Skill: Colab ↔ Google Drive Universal Bridge

Automate bi-directional data, environment, dataset, model, and checkpoint flow between disposable **Google Colab** VMs and persistent **Google Drive** storage without interactive `colab drivemount` prompts.

## Tool Invocation

Run the skill CLI from any working directory using `uv`:

```powershell
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge <command>
```

## Mental Model (Choose the Right Transfer Mode)

| Use Case | Command | Why |
| :--- | :--- | :--- |
| Large files (model weights, `.safetensors`, `.zip`, checkpoints, logs, incremental outputs) | `push` / `pull` | Direct `rclone copy/sync` over Google internal network; resumable & incremental. |
| Many small files (`.venv`, `conda`, `node_modules`, git repos, image datasets, SQLite dirs) | `pack` / `unpack` | Streams a single `.tar.zst` archive + `meta.json` directly between Colab SSD and Drive (20–40s restore, zero FUSE slowness). |
| Long training runs (anti-disconnect protection) | `watch start` / `watch stop` | Runs a background `rclone copy` loop on the VM every N seconds. |
| Safe session teardown | `finish` | Stops watchers, runs final backup, and calls `colab stop` so zero compute units are wasted. |

## Drive Path Conventions

Default remote is `gdrive:` and default hub folder is `colab_hub/`:
- `colab_hub/snapshots/<name>/` — Packed `.tar.zst` archives (`archive.tar.zst`, `meta.json`, optional `requirements.txt`).
- `colab_hub/files/...` — Direct `push` / `pull` files, models, datasets, workspaces.
- `colab_hub/outputs/...` — Training outputs, checkpoints, logs.
- Prefixing a path with `/` (e.g. `/MyFolder`) targets Drive root directly; passing `remote:path` targets any explicit rclone remote.

## Standard Workflows

### 1. Inspect Google Drive Quota & Inventory (Local, No VM Needed)
```powershell
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive about
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive snapshots
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive ls
```

### 2. Bootstrap a New Colab Session (Always Run Once Per Fresh VM)
```powershell
colab new -s work --gpu L4
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge bootstrap -s work
```

### 3. Snapshot & Restore ANYTHING (Envs, Workspaces, Datasets, Repos)
```powershell
# Save any directory as a compressed snapshot
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge pack -s work /content/.venv --name py312-torch --note "PyTorch + AI Toolkit"

# Restore on a brand-new VM (auto-extracts to original parent_dir from meta.json, or override with --dest)
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge unpack -s work --name py312-torch
```

### 4. Direct Push / Pull (Models, Checkpoints, Arbitrary Folders)
```powershell
# Pull model weights from Drive to Colab SSD
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge pull -s work models/flux-dev /content/models/flux-dev

# Push outputs from Colab to Drive
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge push -s work /content/output outputs/run-01
```

### 5. Periodic Auto-Backup + Safe Stop
```powershell
# Start background checkpoint sync every 3 minutes
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge watch start -s work /content/output run-01 --interval 180

# Final sync + stop VM
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge finish -s work --src /content/output --dest run-01
```

## Rules & Safety
- Never run SQLite or Python `.venv` directly over a FUSE-mounted Google Drive; always `unpack` onto Colab local SSD (`/content/...`).
- Always verify `rclone.conf` exists locally before calling `bootstrap` or `drive` commands.
- Always call `finish` (or `colab stop -s <name>`) once backup is confirmed so idle VMs do not burn compute units.
- For large model downloads (zero local traffic & minimal compute units), download and `push` to Drive on a cheap CPU VM (`colab new -s prep`), then `pull` onto a GPU VM over Google's internal network.

## Performance Tip: Dedicated Google Drive `client_id`
If `rclone` warns `This remote uses rclone's shared Google Drive client_id`, it is sharing rclone's global public API quota pool (slow metadata calls, timeouts, throttled transfers; retiring in 2026). Configure a free personal Desktop App `client_id` once:
1. Open [Google Cloud Console](https://console.cloud.google.com/), enable **Google Drive API** (`apis/library/drive.googleapis.com`).
2. Under **Google Auth Platform → Audience**, choose **External** and add your Gmail to **Test users** (or publish the app to avoid 7-day test token expiry).
3. Under **Clients → Create Client**, pick **Desktop app** and copy `Client ID` + `Client Secret`.
4. Update local `rclone.conf`, re-authorize, and verify:
   ```powershell
   rclone config update gdrive client_id "<CLIENT_ID>" client_secret "<CLIENT_SECRET>"
   rclone config reconnect gdrive:
   rclone lsd gdrive:
   ```
   *(Windows proxy note: if `reconnect` hangs after `Got code` or later fails with `unauthorized_client`, set `$env:HTTP_PROXY` / `$env:HTTPS_PROXY` to your local proxy in PowerShell before running `rclone config reconnect gdrive:` so rclone can reach `oauth2.googleapis.com` to save the new token.)*
5. Re-run `colab-drive-bridge bootstrap -s <session>` on any already-running VM so it picks up the updated `rclone.conf`.
