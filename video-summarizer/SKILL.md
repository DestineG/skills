---
name: video-summarizer
description: >-
  Extract subtitles or audio from video URLs (Bilibili, YouTube, and other yt-dlp
  supported sites), transcribe speech to text, and return a structured summary in chat.
  Use when the user provides a video link and asks to summarize, transcribe, extract
  key points, or analyze the video content.
---

# Video Summarizer

Extracts subtitles (preferred when available) or compact speech-optimized audio from video URLs via a router + site-adapter script, transcribes/summarizes with strict traffic isolation (zero audio retained in the main conversation), and outputs a structured summary directly in chat without creating permanent note files unless requested.

## Architecture

- Unified CLI router: [fetch.py](./scripts/fetch.py) (automatically transcodes audio fallbacks to 16 kHz mono 24 kbps MP3 via bundled `imageio-ffmpeg` without trimming silence so `[MM:SS]` timestamps stay exact)
- Site adapters in [scripts/adapters/](./scripts/adapters/):
  - `bilibili.py` — Bilibili (`bilibili.com`, `b23.tv`, bare `BV...`, multi-P `?p=N`) with forced direct connection (bypasses system proxy unless `--proxy` is set), WBI-signed `/x/player/wbi/v2` AI/CC subtitle extraction (with optional `BILIBILI_SESSDATA` / cookies), `/x/web-interface/view` fallback, and lowest-bandwidth DASH audio fallback
  - `youtube.py` — YouTube (`youtube.com`, `youtu.be`, Shorts/Live) via cascading `youtube-transcript-api` (`list()` manual → auto → any language) + `yt-dlp` subtitle fallback + smallest speech-friendly audio fallback
  - `generic_ytdlp.py` — Fallback adapter for other sites supported by `yt-dlp`
- Site-specific notes & troubleshooting: [references/sites.md](./references/sites.md)

## Workflow

### Step 1: Fetch metadata + subtitle or compressed audio

Run the unified fetcher via `uv`, writing temporary media into the conversation's scratch directory (e.g. `<Artifact Directory Path>/scratch/video_summarizer/<unique_slug>`):

```powershell
uv run --directory D:\Projects\tools\skills\video-summarizer python scripts/fetch.py "<URL>" --out-dir "<SCRATCH_DIR>"
```

Useful flags & optional enhancements:
- `--force-audio`: Skip subtitle lookup and download audio directly (use if the user explicitly asks for audio transcription or if auto-captions are low quality).
- `--cookies <path>` / `--cookies-from-browser edge|chrome`: Optional login cookies (for age-restricted YouTube videos, or to unlock Bilibili AI subtitles `ai-zh`).
- **Optional Bilibili AI subtitle env var (`BILIBILI_SESSDATA`)**: Setting `$env:BILIBILI_SESSDATA` enables Bilibili's WBI `/x/player/wbi/v2` AI subtitles (zero audio upload). **Completely optional** — if unset, invalid, or expired, `fetch.py` seamlessly falls back to compressed 24 kbps MP3 audio without error.
- `--proxy <url>`: Explicit HTTP/SOCKS proxy override (Bilibili runs **direct** by default even when `HTTP_PROXY`/`HTTPS_PROXY` is set in the shell).
- `--site bilibili|youtube|generic`: Override automatic adapter routing.
- `--audio-bitrate 24k` / `--no-compress`: Override target MP3 bitrate (default `24k`, 16 kHz mono) or disable compression.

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
  "subtitle_source": "bilibili_wbi:ai-zh",
  "audio_path": ".../audio.mp3",
  "audio_size_bytes": 6774000,
  "audio_original_size_bytes": 18542242,
  "audio_compressed": true,
  "warnings": []
}
```

### Step 2: Read subtitle OR transcribe audio via isolated `research` subagent

- **If `content_type == "subtitle"`**:
  Read `subtitle_path` directly with `read_file` (use `StartLine`/`EndLine` chunks if very long) and summarize in Step 3.

- **If `content_type == "audio"` — STRICT SINGLE-UPLOAD SUBAGENT CONTRACT**:
  1. **NEVER call `read_file` on `audio_path` in the main conversation.** Reading binary audio in the main conversation pins the base64 payload into conversation history and causes it to be re-uploaded on every subsequent turn.
  2. **1 audio file = 1 fresh one-shot `research` subagent** (`invoke_subagent` with `research` agent). Never batch multiple videos/audio files into the same subagent, and never reuse an audio subagent for follow-up turns.
  3. **Inline all context into the subagent prompt** (title, author/UP 主, duration, URL, site, brief description snippet if useful, exact `audio_path`, and the exact output structure from Step 3 — including whether the user asked for a full timestamped transcript). Do **not** ask the subagent to read `SKILL.md` or any other file.
  4. **Enforce strictly ONE tool call inside the subagent** using this hard rule in the subagent prompt:

     > **严格约束（省流单次上传契约）**：
     > - 你的**唯一一次工具调用**是对 `<audio_path>` 执行 1 次 `read_file`。
     > - 调用 `read_file` **之前**不要调用任何其他工具（不要 `update_focus`、`update_steps`、`run_command` 或读取其他文件）。
     > - `read_file` 返回**之后**严禁再调用任何工具（禁止 `write_file`、`run_command`、`search_web` 或再次 `read_file`），严禁多轮追问；**必须在同一轮直接以纯文本输出**完整结果并结束。

  5. After the subagent returns pure text, present the result directly to the user in Step 3 (do **not** write note files unless explicitly requested). Optionally delete the temporary audio file in scratch dir once finished.

### Step 3: Output structured summary in chat

Unless the user asks for a different format or asks to save a file, respond directly in chat (do **not** automatically save permanent Markdown files) using:

1. **视频信息**：标题、作者/UP 主、时长、来源站点（以及本次使用字幕还是压缩音频）。
2. **核心结论**：2–4 句话概括视频主旨。
3. **分段要点（带时间戳）**：按视频逻辑章节整理，每段附 `[MM:SS–MM:SS]` 时间范围与关键论据/案例/步骤。
4. **转文字稿（按需）**：
   - 如果用户只要求总结，给出结构化总结即可；
   - 如果用户要求“返回音频转文字结果和总结”，在总结后附上整理好的带时间戳转写文本（超长视频可按章节分段呈现，或询问是否导出为文件）。
