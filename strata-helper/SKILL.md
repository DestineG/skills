---
name: strata-helper
description: Offload long-context reading (up to 256K tokens), log analysis, batch text/data/code generation, and second-opinion code review to a local or remote Strata LLM service (e.g., Qwen3.8-Flash-Next IQ3_S), and manage the remote Strata service (status/gpu/logs/start/stop/restart) over SSH. Use when a task involves reading large files/codebases, delegating code/text work, reviewing diffs, or checking/restarting/stopping the Strata server.
---

# Strata Helper

Delegate long-context reading, bulk text processing, and second-opinion reviews to a self-hosted **Strata** OpenAI-compatible LLM endpoint (currently `qwen3.8-flash-next-iq3_s` with **256K context**).

## When to Use This Skill

**Good fits (offload to Strata):**
1. **256K Long-Context Pre-reading & Compression**: Summarizing massive logs, long docs, or dozens of source files into structured findings (`file:L<line>` evidence, root causes, relevant snippets) before the main agent edits code.
2. **Bulk / Repetitive Text Work**: Batch translation, docstring/comment generation, extracting structured JSON from messy text, or drafting boilerplate unit tests.
3. **Second-Opinion Code Review**: Piping `git diff` to get a blind review for edge cases and obvious bugs.

**Avoid offloading (keep in main agent):**
- Multi-file architectural refactoring, complex tool-use loops, or tasks requiring high-precision instruction following beyond 3-bit (`IQ3_S`) quantization reliability.
- Parallel fan-out bursts: when Strata runs with `DFlash2`, it processes **1 request at a time** (requests queue serially).

## Delegation Protocol (How to Prompt for Best Results)

When delegating to `qwen3.8-flash-next-iq3_s`, follow these rules so its output is concise, verifiable, and never truncated:
1. **Always ask for `file:L<line>` citations**: `strata_ask.py` automatically prefixes attached files with `L1:`, `L2:`, ... and prepends a `=== FILE INDEX ===`. Ask the assistant to cite exact `file:L<line>` locations and separate **verified facts** from **hypotheses**.
2. **Specify a strict output schema**: Request bullet lists, Markdown tables, or JSON rather than open-ended essays.
3. **Account for reasoning tokens (`--max-tokens` sizing rules)**: Qwen3.8 uses internal `reasoning_content` that counts toward `max_tokens` (often 2K–6K tokens by itself). Choose `--max-tokens` by task type:
   - **Quick extraction / short summary / yes-no verification**: `8192` (default)
   - **Detailed code review / deep log analysis / multi-file digest / large JSON**: `16384`
   - **Long translation / full doc or test-suite generation**: `32768`
   - **Auto-escalation fallback**: If stderr prints `warn: output truncated (finish_reason=length)`, double `--max-tokens` (up to `32768`) or tighten the output format and rerun.
4. **Fast code generation (`--no-think`)**: For straightforward code generation or formatting with clear specs, pass `--no-think` to disable internal reasoning tokens (~140–170 tok/s direct output). Keep thinking enabled (default) for code audits, architecture reviews, and debugging.

## Remote Service Management (`--service`)

Manage the remote Strata server directly from any conversation (uses the active profile's `ssh` + `service` settings in `~/.strata-helper.json`). On Windows, set `ssh.host` to a Linux host. Local `--service` commands require Linux.

```powershell
# Check service status and running process
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py --service status

# Check GPU VRAM/utilization and container cgroup RAM
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py --service gpu

# Tail latest engine log (default 40 lines)
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py --service logs --log-lines 30

# Start / stop / restart (optionally switching context to 128k or 256k)
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py --service start
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py --service restart --context 128k
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py --service stop

# Show masked remote API key (add --reveal-key for full plaintext) or manage another profile
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py --service key
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py --profile 545server4 --service status
```

## Quick Commands

All commands run via `uv run python` (zero third-party dependencies):

```powershell
# 1. Health check (verifies tunnel/endpoint, loaded model, and context length)
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py --health

# 2. Ask a direct question
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py -p "用三句话总结快速排序的优缺点" --stats

# 3. Feed multiple files or a filtered directory into the 256K context (with auto line numbers)
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py `
  -f path\to\src --include "*.py" --exclude "*test*" `
  -p "列出所有潜在并发或资源泄漏风险，必须附 file:L行号 证据" --stats

# 4. Pipe git diff for second-opinion code review
# Windows PowerShell 5.1 needs UTF-8 for both reading Git output and piping it to --stdin.
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
git diff | uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py `
  --stdin -p "盲审这份 diff，只列出真正的 bug、竞态或边界问题，按严重度排序" --stats

# 5. Switch backend profile (e.g., casdao vs 545server4)
uv run python D:\Projects\tools\skills\strata-helper\scripts\strata_ask.py --profile 545server4 --health
```

## Configuration

User-specific endpoints, API keys, and SSH tunnel settings live outside the git repo at:
`~/.strata-helper.json` (see `config.example.json` in this skill folder for schema).
Prefer `identity_file` (SSH key) over plaintext `password`, and restrict file permissions.

Environment variable overrides (take precedence over profile config):
- `STRATA_PROFILE`: default profile name
- `STRATA_BASE_URL`: OpenAI-compatible base URL (e.g., `http://127.0.0.1:8080/v1`)
- `STRATA_API_KEY`: Bearer token
- `STRATA_MODEL`: model ID (auto-detected from `/v1/models` if omitted)

## How SSH Tunneling Works

If the selected profile defines an `ssh` block and the target local port (e.g., `127.0.0.1:8080`) is not already listening, `strata_ask.py` automatically opens an on-demand SSH local port forward (`StrictHostKeyChecking=yes` by default; set `accept_new_host_key: true` only for first-time opt-in) for the duration of the command and tears it down cleanly on exit. If you already have a persistent tunnel running on that port, it reuses it directly.
