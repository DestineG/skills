---
name: video-summarizer
description: >-
  Extract subtitles or speech-compressed audio from video URLs (Bilibili, YouTube,
  and yt-dlp sites) and return a structured summary or transcript. Use when the user
  shares a video link to summarize, transcribe, or extract key points.
---

# Video Summarizer

Extracts subtitles (preferred when available) or compact speech-optimized audio from video URLs via an isolated runtime launcher + site-adapter router, and returns a structured summary directly in chat without creating permanent note files unless requested.

## Architecture

- Pure-stdlib isolated launcher: [run.py](./scripts/run.py) — resolves the provisioned skill-hub runtime venv (or local `.venv`), sanitizes Python environment variables, fails closed if missing (never falls back to system Python or `uv run`), and executes `fetch.py` with `-I -B`.
- Unified CLI router: [fetch.py](./scripts/fetch.py) (automatically transcodes audio fallbacks to 16 kHz mono 24 kbps MP3 via bundled `imageio-ffmpeg` without trimming silence so `[MM:SS]` timestamps stay exact).
- Runtime manifest & hash-pinned lockfile: [skill-runtime.toml](./skill-runtime.toml) + [requirements.lock](./requirements.lock).
- Site adapters in [scripts/adapters/](./scripts/adapters/):
  - `bilibili.py` — Bilibili (`bilibili.com`, `b23.tv`, bare `BV...`, multi-P `?p=N`) with forced direct connection (bypasses system proxy unless `--proxy` is set), WBI-signed `/x/player/wbi/v2` AI/CC subtitle extraction (with optional `BILIBILI_SESSDATA` / cookies), `/x/web-interface/view` fallback, and lowest-bandwidth DASH audio fallback
  - `youtube.py` — YouTube (`youtube.com`, `youtu.be`, Shorts/Live) via cascading `youtube-transcript-api` (`list()` manual → auto → any language) + `yt-dlp` subtitle fallback + smallest speech-friendly audio fallback
  - `generic_ytdlp.py` — Fallback adapter for other sites supported by `yt-dlp`
- Site-specific notes & troubleshooting: [references/sites.md](./references/sites.md)

## Workflow

### Step 1: Fetch metadata + subtitle or compressed audio

Replace `<SKILL_DIR>` with the directory containing this file. Set `<SCRATCH_DIR>` to a temporary media directory for this conversation (e.g. `<Artifact Directory Path>/scratch/video_summarizer/<unique_slug>`).

```bash
python3 -I -B "<SKILL_DIR>/scripts/run.py" "<URL>" --out-dir "<SCRATCH_DIR>"
```

On Windows PowerShell (where `python` is used instead of `python3`):

```powershell
python -I -B "<SKILL_DIR>\scripts\run.py" "<URL>" --out-dir "<SCRATCH_DIR>"
```

If `run.py` exits with code `2` reporting a missing or invalid isolated runtime, run `shub doctor --unit video-summarizer`, `shub update video-summarizer` (installed unit), or `shub install video-summarizer --dev <path> --build` (dev install). Do not invoke `uv run` inside an installed skill revision.

Useful flags & optional enhancements:
- `--force-audio`: Skip subtitle lookup and download audio directly (use if the user explicitly asks for audio transcription or if auto-captions are low quality).
- `--cookies <path>` / `--cookies-from-browser edge|chrome`: Optional login cookies (for age-restricted YouTube videos, or to unlock Bilibili AI subtitles `ai-zh`).
- **Optional Bilibili AI subtitle env var (`BILIBILI_SESSDATA`)**: Setting `BILIBILI_SESSDATA` enables Bilibili's WBI `/x/player/wbi/v2` AI subtitles (zero audio upload). **Completely optional** — if unset, invalid, or expired, `fetch.py` seamlessly falls back to compressed 24 kbps MP3 audio without error.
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

### Step 2: Process subtitle OR handle audio (host-capability aware)

- **If `content_type == "subtitle"`** (identical across `agy`, `claude`, and `codex`):
  Read `subtitle_path` directly with your file-reading tool (in line chunks if very long) and proceed to Step 3.

- **If `content_type == "audio"`**:
  - **On a host with an isolated media-capable subagent (e.g., `agy` `research` subagent with audio `read_file`) — STRICT SINGLE-UPLOAD SUBAGENT CONTRACT**:
    1. **NEVER call `read_file` on `audio_path` in the main conversation.** Reading binary audio in the main conversation pins the base64 payload into conversation history and causes it to be re-uploaded on every subsequent turn.
    2. **1 audio file = 1 fresh one-shot `research` subagent** (`invoke_subagent` with `research` agent). Never batch multiple videos/audio files into the same subagent, and never reuse an audio subagent for follow-up turns.
    3. **Inline all context into the subagent prompt** (title, author/UP 主, duration, URL, site, brief description snippet if useful, exact `audio_path`, and the exact output structure from Step 3 — including whether the user asked for a full timestamped transcript). Do **not** ask the subagent to read `SKILL.md` or any other file.
    4. **Allow at most two tool calls, in order**. Antigravity delivers results to the parent through `send_message`. Include this rule in the subagent prompt:

       > **严格约束（省流单次上传契约）**：
       > - 最多调用两次工具，严格按以下顺序执行。禁止重试或调用其他工具。
       > - 第一次调用 `read_file(<audio_path>)`，仅读取一次音频。
       > - 第二次调用 `send_message`，将完整的结构化总结和用户要求的带时间戳转写稿以文本发送给父代理。若读取失败，发送错误说明。严禁附带音频或其 Base64 内容。
       > - 发送后立即结束。仅在回复中输出文本无法将结果交给父代理。

    5. Use the text received via `send_message` for Step 3. If the subagent reports a read failure, report it without re-uploading the audio. Optionally delete the temporary audio file in the scratch directory once finished.

  - **On a text-only host without native audio inspection (e.g., `claude` or `codex` CLI)**:
    1. **NEVER** read the binary `audio_path` into context and **NEVER** fabricate or guess a transcript/summary from the title alone.
    2. Report the extracted video metadata (`title`, `author`, `duration_sec`, `site`, `url`), any `warnings`, and the exact local `audio_path` (plus `audio_size_bytes`).
    3. Explain accurately why audio was returned — either subtitles were unavailable / subtitle lookup failed (cite `warnings` if present), **or** subtitle lookup was intentionally skipped via `--force-audio` (never claim subtitles were unavailable when `--force-audio` was used) — and note that this host does not support native audio transcription. Ask the user to retry without `--force-audio` (if it was used), provide a transcript, supply cookies (`BILIBILI_SESSDATA` / `--cookies`) if subtitles exist behind login, or transcribe `audio_path` in an audio-capable host/tool.

### Step 3: Output structured summary in chat

Unless the user asks for a different format or asks to save a file, respond directly in chat (do **not** automatically save permanent Markdown files) using:

1. **视频信息**：标题、作者/UP 主、时长、来源站点（以及本次使用字幕还是压缩音频）。
2. **核心结论**：2–4 句话概括视频主旨。
3. **分段要点（带时间戳）**：按视频逻辑章节整理，每段附 `[MM:SS–MM:SS]` 时间范围与关键论据/案例/步骤。
4. **转文字稿（按需）**：
   - 如果用户只要求总结，给出结构化总结即可；
   - 如果用户要求“返回音频转文字结果和总结”，在总结后附上整理好的带时间戳转写文本（超长视频可按章节分段呈现，或询问是否导出为文件）。
