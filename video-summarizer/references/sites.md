# Site Adapters & Troubleshooting

## Bilibili (`adapters/bilibili.py`)
- **Supported inputs**: `https://www.bilibili.com/video/BV...`, `av...`, `https://b23.tv/...` short links, bare `BV...` IDs, and multi-part links (`?p=2`).
- **How it works**:
  1. Calls `https://api.bilibili.com/x/web-interface/view` for metadata and public subtitles.
  2. If no public subtitle exists (or `--force-audio` is set), calls `https://api.bilibili.com/x/player/playurl?fnval=16` and downloads the lowest-bandwidth DASH `m4a` audio stream (fast & small).
- **Common issues**:
  - Region-locked / VIP-only / Bangumi episodes (`ep...` / `ss...`) are not covered by the public `view` endpoint; `fetch.py` automatically falls back to `generic_ytdlp.py` (pass `--cookies-from-browser edge` or `--cookies` if login is needed).

## YouTube (`adapters/youtube.py`)
- **Supported inputs**: `youtube.com/watch?v=...`, `youtu.be/...`, `youtube.com/shorts/...`, `youtube.com/live/...`.
- **How it works**:
  1. Fetches metadata via `yt-dlp` (`skip_download=True`).
  2. Attempts fast caption extraction via `youtube-transcript-api` (preferred languages: `zh-Hans`, `zh-CN`, `zh`, `en`).
  3. If captions are unavailable or `--force-audio` is set, downloads the smallest `m4a`/audio stream via `yt-dlp`.
- **Common issues**:
  - Network access / geo-blocks: pass `--proxy http://127.0.0.1:<port>` (or ensure `HTTP_PROXY`/`HTTPS_PROXY` is set).
  - Bot check / age-restricted videos: pass `--cookies-from-browser chrome` or `--cookies cookies.txt`.

## Adding a New Site Adapter
1. Create `scripts/adapters/<site>.py` subclassing `BaseAdapter` (`name`, `can_handle(url)`, `fetch(url, opts)`).
2. Register the adapter instance in `scripts/adapters/__init__.py` **before** `GenericYtDlpAdapter()`.
