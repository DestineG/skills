# video-summarizer

Multi-site video subtitle/audio fetcher and summarizer skill (`agy`, `claude`, `codex`), optimized for low proxy bandwidth, hash-pinned isolated runtimes, and clean conversation contexts.

## Highlights

- **Isolated hash-pinned runtime**:
  - `skill-runtime.toml` + `requirements.lock` pin all wheels with SHA-256 hashes (URL-free, cross-platform Windows/Linux Python 3.11+).
  - Pure-stdlib `scripts/run.py` launches `scripts/fetch.py` under `-I -B` inside the provisioned runtime venv and fails closed if missing.
- **Subtitle-first**:
  - **Bilibili**: WBI-signed `/x/player/wbi/v2` AI/CC subtitle lookup (unlocked with optional `BILIBILI_SESSDATA` / `--cookies` / `--cookies-from-browser`) + `/x/web-interface/view` fallback, forced **direct connection** (`trust_env=False`) unless `--proxy` is explicitly passed.
  - **YouTube**: 4-tier cascading `youtube-transcript-api` (`list()`: preferred manual → preferred auto → any manual → any auto) + `yt-dlp` subtitle fallback before downloading audio.
- **Speech-optimized audio compression**:
  - When no subtitle is available, audio fallbacks are automatically transcoded to **16 kHz mono 24 kbps MP3** via bundled `imageio-ffmpeg` (no global `ffmpeg` required; silence is never trimmed so `[MM:SS]` timestamps stay exact), deleting the larger raw stream.
- **Host-capability-aware audio handling**:
  - On media-capable hosts (`agy`), each audio file gets a fresh one-shot `research` subagent that calls `read_file` once and returns text via `send_message`.
  - On text-only CLI hosts (`claude`, `codex`), reports metadata and exact `audio_path` without reading binary audio or fabricating transcripts.

## Layout

```text
video-summarizer/
├── .gitattributes
├── SKILL.md
├── skill-runtime.toml
├── requirements.lock
├── pyproject.toml
├── references/
│   └── sites.md
├── scripts/
│   ├── run.py                  # Pure-stdlib isolated launcher (-I -B, fail-closed)
│   ├── fetch.py                # Unified CLI router + MP3 speech compression
│   ├── common.py               # Shared types, subtitle cleaners, ffmpeg compression
│   └── adapters/
│       ├── base.py             # BaseAdapter interface
│       ├── bilibili.py         # Bilibili native API + WBI subtitle + direct DASH adapter
│       ├── youtube.py          # YouTube cascading transcript + yt-dlp adapter
│       └── generic_ytdlp.py    # Generic yt-dlp fallback
└── tests/
    ├── test_audio.py
    ├── test_fetch.py
    ├── test_subtitles.py
    └── test_runtime_integration.py
```

## Quick Test & Development Workflows

Replace `<SKILL_DIR>` with the directory containing this README and `skill-runtime.toml`.

### 1. Standalone Local Checkout (`.venv`)

For direct local development/testing outside `skill-hub`, create `.venv` once from `requirements.lock` (non-hub checkouts resolve **only** `<SKILL_DIR>/.venv` and ignore any unrelated sibling `../.runtime`):

```bash
uv venv --no-project --no-config --python ">=3.11" "<SKILL_DIR>/.venv"
uv pip install --no-config --python "<SKILL_DIR>/.venv" --require-hashes --only-binary :all: --no-deps -r "<SKILL_DIR>/requirements.lock"
```

Then invoke via the isolated launcher:

```bash
# POSIX (Linux/macOS)
python3 -I -B "<SKILL_DIR>/scripts/run.py" "https://www.bilibili.com/video/BV1kz1qzgEhE/"
python3 -I -B "<SKILL_DIR>/scripts/run.py" "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
```

```powershell
# Windows PowerShell
python -I -B "<SKILL_DIR>\scripts\run.py" "https://www.bilibili.com/video/BV1kz1qzgEhE/"
python -I -B "<SKILL_DIR>\scripts\run.py" "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
```

### 2. Clean `skill-hub` `--dev --build` Snapshots

`skill-hub` enforces that `.venv` and `.runtime` do **not** exist inside the source tree passed to `--dev --build` (because hub-managed runtimes live in `revisions/<rev>/.runtime/` outside the mounted `skill/` directory).

- If you have a local `.venv` inside `<SKILL_DIR>`, remove it or export a clean Git copy/worktree before running:
  ```bash
  shub install video-summarizer --dev "<CLEAN_SKILL_DIR>" --build
  ```
- To diagnose or repair an installed revision, run `shub doctor --unit video-summarizer`, `shub update video-summarizer` (installed unit), or `shub install video-summarizer --dev "<CLEAN_SKILL_DIR>" --build` (dev install).
