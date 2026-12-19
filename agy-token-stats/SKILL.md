---
name: agy-token-stats
description: Summarize and analyze local Antigravity token usage from conversation transcripts (`transcript.jsonl`) by subscription window (Ultra / billing cycle / today / 7d / custom), model group (official Gemini vs third-party Claude vs unknown), daily trend, and top conversations. Use when the user asks how many tokens they have used in Antigravity, since subscribing to Google One AI Ultra, in the current billing cycle, today, or by model group.
---

# Antigravity Token Stats (`agy-token-stats`)

Offline, zero-dependency Python CLI (`uv run python`) that parses local Antigravity conversation transcripts (`~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl`) and reports accurate token usage.

## Quick Commands

```powershell
# 1. Default: usage since Ultra subscription start (grouped by official / third_party / unknown)
uv run python D:\Projects\tools\skills\agy-token-stats\scripts\agy_token_stats.py stats --window ultra

# 2. Only official group (Gemini) since Ultra start, with daily trend
uv run python D:\Projects\tools\skills\agy-token-stats\scripts\agy_token_stats.py stats --window ultra --group official --by-day

# 3. Current monthly billing cycle, today, or last 7 days
uv run python D:\Projects\tools\skills\agy-token-stats\scripts\agy_token_stats.py stats --window cycle --by-day
uv run python D:\Projects\tools\skills\agy-token-stats\scripts\agy_token_stats.py stats --window today
uv run python D:\Projects\tools\skills\agy-token-stats\scripts\agy_token_stats.py stats --window 7d --top 5

# 4. Custom date range or JSON output for downstream processing
uv run python D:\Projects\tools\skills\agy-token-stats\scripts\agy_token_stats.py stats --from 2026-12-03 --to 2026-12-05 --format json

# 5. Environment & model discovery self-check
uv run python D:\Projects\tools\skills\agy-token-stats\scripts\agy_token_stats.py doctor

# 6. Personal config management (~/.agy-token-stats.json)
uv run python D:\Projects\tools\skills\agy-token-stats\scripts\agy_token_stats.py config show
uv run python D:\Projects\tools\skills\agy-token-stats\scripts\agy_token_stats.py config validate
uv run python D:\Projects\tools\skills\agy-token-stats\scripts\agy_token_stats.py config init --ultra-start "2026-12-03T08:54:53+08:00" --billing-day 3
```

## Accounting Rules & Scope

1. **Data source**: Reads only local `transcript.jsonl` files under `~/.gemini/antigravity/brain/`. Never touches SQLite DBs (`conversation_summaries.db`) and never prints user prompt text.
2. **Mutual exclusivity**: In Antigravity logs, `input_tokens` represents new uncached input tokens and is mutually exclusive with `cache_read_tokens`:
   - The report adds cache creation tokens to input. Only cache reads count as hits. A cache-only record counts as one call.
   - The scanner keeps valid counts on partially malformed lines and skips records with no valid counts. `doctor` counts each affected line once under `Malformed lines`.
   - `total_no_cache = input_tokens + output_tokens`
   - `total_with_cache = input_tokens + cache_read_tokens + output_tokens`
   - `cache_hit_rate = cache_read_tokens / (input_tokens + cache_read_tokens)`
3. **Filtering & deduplication**: Counts `source == "MODEL"` records with `status == "DONE"` by default (`--include-status ALL` overrides), deduplicated by `(file, step_index, source, type, model, created_at)`.
4. **Unknown model fallback**: Any model ID not matched by `groups` in config is placed in `unknown` so nothing is silently dropped. Run `doctor` to spot newly introduced raw model IDs.
5. **Scope note**: Always remind the user when reporting numbers that counts reflect **local Antigravity transcripts on this machine only** (excluding web Gemini or other devices).

## Personal Configuration (Kept Outside Git)

Personal settings live at `~/.agy-token-stats.json` (see `config.example.json` in this folder for the schema):
- `timezone`: e.g. `"Asia/Shanghai"` or `"+08:00"`
- `ultra_start`: ISO-8601 timestamp when Ultra subscription started
- `billing_day`: monthly renewal day (`1`–`31`, clamped automatically on shorter months)
- `groups`: glob patterns mapping raw model IDs to group names (`official`, `third_party`, etc.)
- `aliases`: optional human-readable display names for raw model IDs
