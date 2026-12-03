# video-summarizer

Multi-site video subtitle/audio fetcher and summarizer skill for Antigravity.

## Layout

```text
video-summarizer/
├── SKILL.md
├── pyproject.toml
├── references/
│   └── sites.md
└── scripts/
    ├── fetch.py                # Unified CLI router
    ├── common.py               # Shared types and subtitle cleaners
    └── adapters/
        ├── base.py             # BaseAdapter interface
        ├── bilibili.py         # Bilibili native API adapter
        ├── youtube.py          # YouTube transcript + yt-dlp adapter
        └── generic_ytdlp.py    # Generic yt-dlp fallback
```

## Quick Test

```powershell
uv run --directory D:\Projects\tools\skills\video-summarizer python scripts/fetch.py "https://www.bilibili.com/video/BV1kz1qzgEhE/"
```
