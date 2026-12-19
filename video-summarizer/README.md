# video-summarizer

Multi-site video subtitle/audio fetcher and summarizer skill for Antigravity, optimized for low proxy bandwidth and clean conversation contexts.

## Highlights

- **Subtitle-first**:
  - **Bilibili**: WBI-signed `/x/player/wbi/v2` AI/CC subtitle lookup (unlocked with optional `BILIBILI_SESSDATA` / `--cookies` / `--cookies-from-browser`) + `/x/web-interface/view` fallback, forced **direct connection** (`trust_env=False`) unless `--proxy` is explicitly passed.
  - **YouTube**: 4-tier cascading `youtube-transcript-api` (`list()`: preferred manual → preferred auto → any manual → any auto) + `yt-dlp` subtitle fallback before downloading audio.
- **Speech-optimized audio compression**:
  - When no subtitle is available, audio fallbacks are automatically transcoded to **16 kHz mono 24 kbps MP3** via bundled `imageio-ffmpeg` (no global `ffmpeg` required; silence is never trimmed so `[MM:SS]` timestamps stay exact), deleting the larger raw stream.
- **Zero audio retained in main chat**:
  - Each audio file gets a fresh `research` subagent. It calls `read_file` once, sends only text to the parent via `send_message`, and stops immediately.

## Layout

```text
video-summarizer/
├── SKILL.md
├── pyproject.toml
├── references/
│   └── sites.md
└── scripts/
    ├── fetch.py                # Unified CLI router + MP3 speech compression
    ├── common.py               # Shared types, subtitle cleaners, ffmpeg compression
    └── adapters/
        ├── base.py             # BaseAdapter interface
        ├── bilibili.py         # Bilibili native API + WBI subtitle + direct DASH adapter
        ├── youtube.py          # YouTube cascading transcript + yt-dlp adapter
        └── generic_ytdlp.py    # Generic yt-dlp fallback
```

## Quick Test

Replace `<SKILL_DIR>` with the directory containing this README and `pyproject.toml`.

```powershell
# Bilibili (works without login; set $env:BILIBILI_SESSDATA optionally to unlock AI subtitles)
uv run --directory "<SKILL_DIR>" python scripts/fetch.py "https://www.bilibili.com/video/BV1kz1qzgEhE/"

# YouTube
uv run --directory "<SKILL_DIR>" python scripts/fetch.py "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
```
