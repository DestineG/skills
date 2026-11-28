# colab-drive-bridge

Universal automated bridge between **Google Colab VMs** and **Google Drive**, managed with `uv` and `pyproject.toml`.

## Features
- **Zero-interaction VM bootstrap**: Injects local `rclone.conf` into Colab VMs (`bootstrap`).
- **Direct sync (`push` / `pull`)**: Fast `rclone copy/sync` for large files (models, datasets, checkpoints, arbitrary files).
- **Archive snapshots (`pack` / `unpack`)**: Streams `.tar.zst` snapshots + `meta.json` directly between Colab SSD and Drive for fast backup/restore of small-file directories (`.venv`, repos, image datasets, SQLite dirs).
- **Background watcher (`watch start/stop`)**: Periodic checkpoint protection against Colab disconnects.
- **Safe finish (`finish`)**: Final backup + automatic `colab stop`.
- **Drive management (`drive about/ls/size/snapshots/rm`)**: Inspect quota and manage saved assets from local terminal.

## Quick Start

```powershell
# 1. One-time Google Drive authorization
rclone config create gdrive drive

# 2. Check Drive storage
uv run --project "D:\Projects\tools\skills\colab-drive-bridge" colab-drive-bridge drive about
```
