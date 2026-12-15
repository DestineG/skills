# Site Adapters & Troubleshooting

## Bilibili (`adapters/bilibili.py`)
- **Supported inputs**: `https://www.bilibili.com/video/BV...`, `av...`, `https://b23.tv/...` short links, bare `BV...` IDs, and multi-part links (`?p=2`).
- **Direct connection by default**: When `--proxy` is omitted, `httpx.Client` explicitly sets `trust_env=False` (and `yt-dlp` fallback sets `proxy=""`) so Bilibili metadata, subtitle, and DASH audio traffic bypasses system `HTTP_PROXY`/`HTTPS_PROXY` and never consumes overseas proxy quota. Pass `--proxy <url>` only if you intentionally want to route Bilibili through a proxy.
- **How it works**:
  1. Calls `https://api.bilibili.com/x/web-interface/view` for metadata (`title`, `author`, `cid`, `duration`).
  2. Unless `--force-audio` is set:
     - Fetches WBI keys from `/x/web-interface/nav`, computes WBI `wts`/`w_rid` signature, and queries `/x/player/wbi/v2?bvid=...&cid=...` for AI/CC subtitles (`ai-zh`, `zh-CN`, `zh-Hans`, `ai-en`, etc.).
     - Falls back to public `data.subtitle.list` from `/x/web-interface/view`.
  3. If no subtitle is available (or cookies are unset/expired), calls `/x/player/playurl?fnval=16`, downloads the lowest-bandwidth DASH audio stream, and `fetch.py` compresses it to **16 kHz mono 24 kbps MP3** via bundled `imageio-ffmpeg`.
- **Optional AI subtitle unlock (not required)**:
  - Bilibili only populates `subtitle_url` for AI subtitles (`ai-zh`) when logged in (`SESSDATA` cookie).
  - Provide cookies via any of:
    - Environment variable: `$env:BILIBILI_SESSDATA = "<your_sessdata_value>"`
    - Netscape file: `--cookies path/to/cookies.txt`
    - Browser extraction: `--cookies-from-browser edge` (note: on Windows, modern Chrome/Edge v20 App-Bound Encryption may block direct cookie reads; if so, use `BILIBILI_SESSDATA` or `--cookies`).
  - If unset or expired, `bilibili.py` never fails — it emits a warning and degrades cleanly to compressed audio.
- **Common issues**:
  - Region-locked / VIP-only / Bangumi episodes (`ep...` / `ss...`) are not covered by the public `view` endpoint; `fetch.py` automatically falls back to `generic_ytdlp.py` (direct by default unless `--proxy` is passed).

## YouTube (`adapters/youtube.py`)
- **Supported inputs**: `youtube.com/watch?v=...`, `youtu.be/...`, `youtube.com/shorts/...`, `youtube.com/live/...`.
- **How it works**:
  1. Fetches metadata (`title`, `uploader`, `duration`, subtitle catalogs) via `yt-dlp` (`skip_download=True`).
  2. Unless `--force-audio` is set:
     - Uses `youtube-transcript-api` `list()` with 4-tier cascading selection: **preferred manual → preferred auto-generated → any manual → any auto-generated**.
     - If `youtube-transcript-api` fails or returns nothing, falls back to `yt-dlp` subtitle download (`writesubtitles` / `writeautomaticsub`, honoring `--cookies` / `--cookies-from-browser`, excluding `live_chat`) and cleans VTT/SRT into `[MM:SS]` lines.
  3. If no captions exist or `--force-audio` is set, downloads the smallest speech-friendly audio stream (`worstaudio[abr>=24]/worstaudio/bestaudio/best`) via `yt-dlp` and `fetch.py` compresses it to **16 kHz mono 24 kbps MP3**.
- **Common issues**:
  - Network access / geo-blocks: pass `--proxy http://127.0.0.1:<port>` (or ensure `HTTP_PROXY`/`HTTPS_PROXY` is set).
  - Bot check / age-restricted videos: pass `--cookies-from-browser chrome` or `--cookies cookies.txt`.

## Audio Compression (`scripts/common.py` + `scripts/fetch.py`)
- Uses `imageio-ffmpeg`'s bundled `ffmpeg.exe` (no global FFmpeg install needed):
  `ffmpeg -vn -ar 16000 -ac 1 -b:a 24k -f mp3`
- **Never trims silence** so `[MM:SS]` timestamps match the source video 1:1.
- Deletes the larger raw downloaded file after successful transcode; if transcoding fails for any reason, keeps the original audio and appends a warning.
- Pass `--no-compress` to keep raw audio, or `--audio-bitrate 16k` / `32k` to tune bitrate.

## Adding a New Site Adapter
1. Create `scripts/adapters/<site>.py` subclassing `BaseAdapter` (`name`, `can_handle(url)`, `fetch(url, opts)`).
2. Register the adapter instance in `scripts/adapters/__init__.py` **before** `GenericYtDlpAdapter()`.
