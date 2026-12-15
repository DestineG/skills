---
name: proxy-monitor
description: Benchmark and continuously monitor a local proxy / airport node (default `http://127.0.0.1:7890`) for AI-coding readiness — Anthropic/OpenAI/Gemini/Antigravity reachability, WAF & geo-blocks, exit IP/country/ASN drift and load-balancer flapping, ~110s stream & 65s idle-tunnel survival, peak vs off-peak latency and throughput — with multi-source (`airport/node`) switching, resuming, comparison and PASS/WARNING/FAIL grading. Use when the user asks to test, monitor, compare, switch, resume or report on a proxy, VPN, airport (机场) or node (节点).
---

# Proxy Monitor (`proxy-monitor`)

Zero-dependency Python 3 stdlib CLI (`uv run python`) that probes a local proxy with `curl.exe` + stdlib `socket`/`ssl`, stores everything in a SQLite WAL DB (`~/.proxy-monitor/monitor.db`, override with `--state-dir`), and grades each **source** (airport / node) for AI-coding use. One background daemon, **one active source at a time**; each `start`/`switch`/`resume` opens a new **run** segment, and stats accumulate across runs.

## Quick Commands

```powershell
$PM = "D:\Projects\tools\skills\proxy-monitor\scripts\proxy_monitor.py"

# 1. Instant check of the current exit (≈5s with --quick; full check adds 110s stream + 65s idle + 10 MiB speed)
uv run python $PM check --quick
uv run python $PM check --proxy http://127.0.0.1:7890 --source ele/美高专3 --save

# 2. Start / switch / resume the background daemon (one active source at a time)
#    Note for AI agents on Windows: if your tool runner kills child processes when a command exits,
#    launch `start <src> --foreground` as a background daemon task (e.g. IsDaemon=true); in a normal user shell `start <src>` detaches cleanly.
uv run python $PM start ele/美高专3                      # auto-resumes if the source already exists
uv run python $PM start ele/美高专3 --foreground         # use with IsDaemon=true in agent tool runners
uv run python $PM start ele/美高专3 --fresh              # archive old data, start clean
uv run python $PM switch ele/日本1                       # atomic: stop current run + start target
uv run python $PM resume                                 # omitted = last stopped/switched source
uv run python $PM resume ele/美高专3 --proxy http://127.0.0.1:7890
uv run python $PM stop                                   # graceful sentinel, OS terminate fallback after --timeout 15

# 3. Live state & inventory (safe while the daemon runs)
uv run python $PM status
uv run python $PM sources [--all]
uv run python $PM runs --source ele --limit 20

# 4. Reports & comparison (read-only WAL, never blocks the daemon)
uv run python $PM report ele/美高专3                     # default --all accumulated active runs
uv run python $PM report ele --active-last 24h           # group prefix → rollup + per-node rows
uv run python $PM report ele/美高专3 --last 24h --peak-only --by-ip
uv run python $PM report --run 7
uv run python $PM compare ele                            # one group prefix → compare its nodes
uv run python $PM compare ele/美高专3 bob/tw --json
uv run python $PM compare                                # no args = all non-archived sources

# 5. Contamination recovery (never automatic)
uv run python $PM reassign --run 7 --to ele/日本1
uv run python $PM reassign --since "2026-12-12T03:12" --to ele/日本1   # splits only the run spanning that time
uv run python $PM reassign --since 03:12 --source ele/美高专3 --to ele/日本1   # HH:MM = most recent past occurrence
uv run python $PM prune --run 7                          # exclude from stats (keeps rows)
uv run python $PM prune --run 7 --purge                  # hard delete

# 6. Config & self-check
uv run python $PM config init
uv run python $PM config show
uv run python $PM doctor
```

All subcommands accept `--format text|json` (or `--json`) and the global `--state-dir DIR` (or env `PROXY_MONITOR_STATE_DIR`). Prefer `--json` when you will post-process results. Exit codes: `0` ok, `1` runtime error / not found, `2` usage or state conflict (e.g. another source active, run still active).

## Sources, Nodes & Runs

- **Source** = long-lived bucket named by the user. Use `/` for nodes: `ele/美高专3` → `group_name="ele"`, `name="ele/美高专3"`. Unicode/Chinese names are fine; always quote them in PowerShell if they contain spaces.
- **Group prefix**: `report ele` rolls up all `ele/*` nodes and shows per-node rows; `compare ele` ranks the nodes of `ele`.
- **Run** = one continuous daemon segment (`stop_reason`: `active` / `stopped` / `switched` / `crashed`). Crashed runs are reconciled automatically with `ended_at = last_heartbeat_at`.
- **Hours** = observed tick time only (`SUM(tick_interval_sec)`), never wall-clock span; host-sleep gaps (>7 min between ticks) are disclosed, not counted as outages.

## Agent Playbook (中文意图 → 动作)

| 用户说 | 动作 |
|---|---|
| “测一下现在的代理/节点能不能用” | `check --quick` → 汇报出口 IP/国家/ASN、AI 端点状态码、是否有 403/HTML 拦截 |
| “完整测一次” / “测下速度和长连接” | `check`（含 110s 慢流、65s 空闲隧道、10 MiB 测速，约 4 分钟）|
| “开始 24 小时监控 X” / “挂着测 X” | `sources` 确认名称 → `start X` → `status` |
| “换了新机场/新节点接着测” | 先 `check --quick` 看新出口 → 展示给用户 → **询问名称**（可按地区建议，如 `ele/日本1`，绝不猜测已有 source）→ `switch <新名>` → `status` |
| “切回 A” / “继续测昨天的 A” | `sources` → `check --quick` 比对 A 的 baseline 国家/ASN → 不一致先警告并确认 → `resume A`（或 `switch A`）→ `status` |
| “停掉监控” | `stop` → `status` |
| “现在测得怎么样” / “看下报告” | `status` + `report <当前source>`（运行中可直接读，不要停 daemon）|
| “对比一下这几个机场/节点” | `compare <A> <B> ... --json` 或 `compare <group>` → 总结 Winner + 覆盖不足的 PRELIMINARY 警告 |
| “ele 下面哪个节点最好” | `compare ele` |
| “看看高峰期表现” | `report <src> --peak-only` |
| “出口 IP 变了/我中途换过节点忘了切” | `runs --source <src>` 找漂移时间点 → 与用户确认 → `reassign --since <ts> --to <正确source>` |
| “这段数据不准，删掉” | `prune --run <id>`（默认仅排除）；用户明确要求才加 `--purge` |
| “环境有问题/测不了” | `doctor` |

**Always end mutating actions (`start` / `switch` / `resume` / `stop` / `reassign` / `prune`) with `status`.**

## Grading Rubric

Each graded dimension reports the exact threshold that triggered WARNING/FAIL. Off-Peak and Peak (`20:00–23:30` local, configurable) are graded separately with `n=`; `manual` speed tests are excluded from peak/off-peak medians.

| Dimension | PASS | WARNING | FAIL (unsafe for AI) |
|---|---|---|---|
| **Availability (All / Peak)** | `≥99.5%` / `≥99%`, 0 consecutive drops | `98.0–99.4%` or 1 isolated peak drop | `<98%` or `≥2` consecutive failed ticks (≥10 min) |
| **AI Status & WAF** | 100% valid API status (`401` JSON for Anthropic/OpenAI, `400/403` JSON for Gemini), 0 blocks | Rare `429` or GitHub `403` rate-limit | Any geo-block `403` or repeated Cloudflare HTML challenge |
| **IP & Geo Stability** | 1 IP (≤2 same-country), 0 flaps | 2–3 same-country IPs, 0 flaps | Any country hop, HK/CN/MO exit on AI, LB flap (`ip1≠ip2`), `>3` IPs |
| **~110s Stream / 65s Idle** | `≥98%` stream & `≥95%` idle | `92–97%` stream (non-peak only) | `<92%` stream or repeatable ~60s cutoff |
| **Peak Latency & Speed** | P50 `<450ms`, P95 `<1s`, jitter (P95−P50) `<400ms`, `≥3 MB/s` | P95 `1–1.8s` or `1–3 MB/s` | P95 `>1.8s` or `<1 MB/s` |

**Overall verdict**
- **FAIL** — any FAIL in AI Status, IP/Geo, or Streaming → unsafe for AI coding accounts regardless of speed.
- **WARNING** — warnings only → usable with a backup node.
- **PASS** — all dimensions pass → daily-driver safe.
- **PRELIMINARY** — coverage below `min_active_hours` (default 24 observed daemon hours) or `min_peak_windows` (default 2 distinct local dates with peak ticks); the report states what is missing, e.g. `need 24h + 2 peaks (have 6.3h, 0 peaks)`. `raw_verdict` / `has_hard_fail` still expose hard FAILs (compare shows `PRELIMINARY(FAIL! …)`) — report them, but never call a short/off-peak run "stable".

Scoring notes: AI-endpoint failures on ticks where the transit probes also dropped count only against Availability (not AI Status); exit-IP count is graded per local day (`unique_ips`, with `unique_ips_total` shown) so daily rotation over a multi-day `--all` window is not penalised; group rollups (`report ele`) compute IP stability per node, so a JP node + US node is not a "country hop".

## Drift & Contamination Recovery

1. Every 15 min the daemon records exit IP (`api.ipify.org` ×2 for flap detection), Cloudflare trace (`loc`/`colo`), an AI-domain trace (`claude.ai`, fallback `chatgpt.com`) for Clash rule-splits, and `ipinfo.io` country/ASN on startup or IP change.
2. On the first country/ASN shift vs the source baseline, a follow-up check runs 30s later; if confirmed, the IP check is flagged `country_shift` / `asn_shift` and `status`/`report` show **`⚠ EXIT DRIFT`** with the time. Same-ASN IP rotation is an IP-stability penalty, not drift.
3. Drift usually means the user changed node without `switch`. Workflow:
   - `runs --source <src>` → locate the run and drift timestamp.
   - Ask the user which source the post-drift traffic belongs to (never guess, never auto-reassign).
   - Whole run wrong → `reassign --run <id> --to <src>`; split at drift → `stop` (or `switch`) first, then `reassign --since <ts> [--source <src>] --to <dest>`. Only the single completed run spanning `<ts>` is split (one transaction: new run with `split_from_run_id`, child rows `ts >= T` moved, drift flags re-evaluated against the destination baseline); other/later runs are never touched. If no run spans `<ts>` it exits 1 — use `--run` instead.
   - Junk data (e.g. proxy was off) → `prune --run <id>`.
   - Re-run `report` to confirm the verdict changed as expected.

## Guardrails

1. **Credentials**: `user:pass@` is redacted from DB, PID file, logs and stdout; proxy auth goes to `curl` via `-K -` stdin, never argv. Never echo raw proxy URLs with credentials back to the user.
2. **Coverage honesty**: Always disclose observed active hours, peak coverage and host-sleep gaps. Never claim a short or off-peak run proves 24h / peak stability.
3. **Don't stop to read**: `status`, `sources`, `runs`, `report`, `compare` are read-only and safe mid-run.
4. **One active source**: `start` fails if another source is active — use `switch`. Ask before creating a new source name; never silently reuse an existing one for a different airport/node.
5. **No auto-repair of data**: drift is flagged only; `reassign` / `prune --purge` require explicit user confirmation.
6. **Bandwidth budget**: lightweight probes ≈6–7 MB/day; 10 MiB speed tests are deduplicated (startup once per source per 12h/day; scheduled slots default `10,15,21` ±20 min once per source/day/slot) and capped at 100 MB/day global / 45 MB/day per source. Use `--speed-hours 21` or `""` to reduce/disable.
7. **No API keys, no abuse**: AI endpoints are hit unauthenticated (expect `401`/`400` JSON) at ~12 req/h per endpoint.
8. **Proxy schemes**: `http://` and `socks5(h)://` are fully supported (`socks5://` is upgraded to `socks5h://` so DNS resolves through the proxy). The 65s idle test is reported as `SKIPPED` (not failed) for `https://` or other proxy schemes.

## Configuration (Kept Outside Git)

`~/.proxy-monitor/config.json` (create with `config init`; schema in `config.example.json`): `proxy_url`, `timezone`, `peak_window` (`20:00-23:30`), probe intervals, `speed_hours`, bandwidth caps, `forbidden_countries` (`["HK","CN","MO"]`). State files: `monitor.db` (+`-wal`/`-shm`), `monitor.pid`, `monitor.stop`, `monitor.log`.
