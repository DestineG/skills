---
name: video-summarizer
description: >-
  Extract subtitles or audio from video URLs (Bilibili, YouTube, and other yt-dlp
  supported sites), transcribe speech to text, and return a structured summary in chat.
  Use when the user provides a video link and asks to summarize, transcribe, extract
  key points, or analyze the video content.
---

# Video Summarizer

Extracts subtitles (preferred when available) or compact audio from video URLs via a
router + site-adapter script, reads/transcribes the result, and outputs a structured
summary directly in chat without creating permanent note files unless requested.

## Architecture

- Unified CLI router: [fetch.py](./scripts/fetch.py)
- Site adapters in [scripts/adapters/](./scripts/adapters/):
  - `bilibili.py` — Bilibili (`bilibili.com`, `b23.tv`, bare `BV...`, multi-P `?p=N`) via native public API + DASH audio
  - `youtube.py` — YouTube (`youtube.com`, `youtu.be`, Shorts/Live) via `youtube-transcript-api` subtitle-first + `yt-dlp` audio fallback
  - `generic_ytdlp.py` — Fallback adapter for other sites supported by `yt-dlp`
- Site-specific notes & troubleshooting: [references/sites.md](./references/sites.md)

## Workflow

### Step 1: Fetch metadata + subtitle or audio

Run the unified fetcher via `uv`, writing temporary media into the conversation's scratch directory (e.g. `<Artifact Directory Path>/scratch/video_summarizer`):

```powershell
uv run --directory D:\Projects\tools\skills\video-summarizer python scripts/fetch.py "<URL>" --out-dir "<SCRATCH_DIR>"
```

Useful flags:
- `--force-audio`: Skip subtitle lookup and download audio directly (use if the user explicitly asks for audio transcription or if auto-captions are low quality).
- `--cookies <path>` / `--cookies-from-browser edge|chrome`: Use when a site requires login/age verification.
- `--proxy <url>`: Use if YouTube or another site requires a local proxy.
- `--site bilibili|youtube|generic`: Override automatic adapter routing.

The command outputs a single JSON object to stdout:

```json
{
  "site": "bilibili",
  "url": "...",
  "title": "...",
  "author": "...",
  "duration_sec": 2258,
  "description": "...",
  "content_type": "subtitle" | "audio",
  "subtitle_path": ".../subtitle.txt",
  "audio_path": ".../audio.m4a",
  "audio_size_bytes": 18542242,
  "warnings": []
}
```

### Step 2: Read subtitle or transcribe audio

- **If `content_type == "subtitle"`**:
  Read `subtitle_path` with `read_file` (use `StartLine`/`EndLine` chunks if very long).
- **If `content_type == "audio"`**:
  Read `audio_path` directly with `read_file` — Antigravity natively transcribes audio with timestamps.

### Step 3: Output structured summary in chat

Unless the user asks for a different format or asks to save a file, respond directly in chat (do **not** automatically save permanent Markdown files) using:

1. **视频信息**：标题、作者/UP 主、时长、来源站点。
2. **核心结论**：2–4 句话概括视频主旨。
3. **分段要点（带时间戳）**：按视频逻辑章节整理，每段附 `[MM:SS–MM:SS]` 时间范围与关键论据/案例/步骤。
4. **转文字稿（按需）**：
   - 如果用户只要求总结，给出结构化总结即可；
   - 如果用户要求“返回音频转文字结果和总结”，在总结后附上整理好的带时间戳转写文本（超长视频可按章节分段呈现，或询问是否导出为文件）。
