---
name: colab-ml-runner
description: Top-level reproducible ML experiment orchestrator for Google Colab combining colab-operator, colab-drive-bridge, and git exp-branch guardrails. Use when running end-to-end training/benchmarking plans on Colab GPUs with automatic preemption resume, CU budget circuit-breaking, SHA256 manifest verification, and 5-layer GPU teardown guarantees.
---

# colab-ml-runner

Reproducible, single-VM linear-step experiment orchestrator for Google Colab. Calls `colab-operator --json` and `colab-drive-bridge --json` as subprocesses (zero Python imports between skills).

## Quick Commands (Windows PowerShell 5.1)

```powershell
# 1. Generate, advise (GPU option cards + preflight estimates), and validate a plan
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner init --task llm-bench --out plan.toml
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner advise plan.toml --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner validate plan.toml --json

# 2. Run in background (Agent MUST use WaitMsBeforeAsync=500 + NotificationTimeoutSeconds; do NOT poll)
$env:COLAB_OP_PROXY = "http://127.0.0.1:7897"
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner run plan.toml --create-branch --json

# 3. Check status only when the user asks (non-blocking local read; add --remote to query live VM)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner status <run_key> --json

# 4. Cooperative control: skip current step (stay on same VM) or abort entire run
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner skip-step <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner abort <run_key> --json

# 5. Resume after interruption / preemption / AWAITING_DECISION (Exit 10)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner resume <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner resume <run_key> --gpu-override A100 --json

# 6. Verify output integrity locally or directly from Drive (exits 7 on any 1-byte tamper)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner verify <output_dir> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner verify --drive <run_id> --json

# 7. Sweep expired orphan sessions, inspect CU ledger, or manage billing/queue telemetry
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner sweep --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner ledger <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner telemetry backfill --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner telemetry show --json
```

---

## GPU 选型协商协议（Planning-Time Interactive GPU Selection）

在正式启动中长周期实验（Stage 0 规划期）前，Agent **必须**执行以下 5 步协商流程，让用户在开跑前“锁定数值、定好耐心”，让编排器在运行期“只在兼容卡池内灵活调度”。GPU 能力表、实测吞吐、排队数据与换卡公式见 [references/gpu_catalog.md](references/gpu_catalog.md)。

### 5 步标准流

1. **自动采集上下文（不打扰用户）**
   - **工作负载**：各阶段类型（预训练 / SFT / RL / Eval）、参数量 $N$、步数/tokens、`seq_len`/batch、ckpt 与数据集体积（核算本地 200 GB SSD 余量）。
   - **脚本能力**：通过读取脚本或 `--help` 确认是否支持 FP8、是否依赖 FA3（如 `window_pattern=SSSL`）、是否支持 `resume`、是否响应 `$MLR_STOP_FILE`、是否自动调 micro-batch。
   - **经济与排队**：执行 `colab-operator usage --json` 获取账户余额与实时费率；结合 [references/gpu_catalog.md](references/gpu_catalog.md) 或运行 `colab-ml-runner advise plan.toml --json` 汇总估算（优先读取 `~/.colab-ml-runner/telemetry.jsonl` 滑动窗口统计，可用 `telemetry show --json` 查看）。
   - **硬约束自动推导**：需要 BF16 → 自动排除 T4；显存需求 > 24 GB → 自动排除 L4；无需询问用户。

2. **生成 2–3 张带数字的方案卡（省钱 / 均衡 / 最快）**
   每张方案卡必须包含：**卡池与等待耐心**、**数值锁**、**预估 CU**、**GPU 时长**、**墙钟（含 P50~P90 排队）**、**24h 会话数**、**主要风险与明确取舍**（例如：锁 `fp8` 会排除 A100；用 `SSSL` 则只能上 H100）。示例结构：

   | 方案 | 卡池 / 等待耐心 | 数值锁 | 预估 CU | GPU 时长 | 墙钟（含排队） | 24h 会话数 | 主要风险 / 取舍 |
   |---|---|---|---:|---:|---|---:|---|
   | A 省钱 | 仅 G4，耐心不限 | `fp8` + `L` | ~346 | 28h | 30~40h | 2 | G4 排队长（实测可达 2h23m）；锁 FP8 排除 A100 |
   | B 均衡（推荐） | 先等 G4/H100 45m，之后放开 A100 | `bf16` + `L` | 346~475 | 28~50h | 30~55h | 2~3 | 跨卡速度有差异，但数值严格一致 |
   | C 最快开跑 | H100/A100/G4 任一立即接受 | `bf16` + `L` | ≤475 | ≤50h | 最短 | 3 | CU 成本最高 |

3. **用 `ask_question` 最多问 3 题拍板**（推荐项放第一位）
   - **Q1**：选择哪张方案卡；
   - **Q2**：等待耐心耗尽时的策略（`on_exhausted`）：自动降级 / 先问我（`ask`） / 继续等（`wait`）；
   - **Q3**（仅在相关时提问）：是否接受对应的数值锁取舍（如固定 `window_pattern=L` 或 `bf16` 以换取多卡兼容）。

4. **落盘至 `plan.toml`（可追溯）**
   将拍板结果写入 `[requires]`、`[gpu.profiles.*]`、`[numerics]` 及 `[meta.gpu_decision]`（记录所选方案、理由、估算快照），随 `plan.toml` 一起提交并进入 Drive manifest 追溯。

5. **运行期零成本再协商（`AWAITING_DECISION`, Exit `10`）**
   - 当等待耐心耗尽且 `on_exhausted = "ask"` 时，编排器不会判 `FAILED`，而是进入 `AWAITING_DECISION` 并以 **Exit `10`** 退出。此时未持有任何 GPU，**等待成本为 0 CU**。
   - Agent 收到后台进程结束通知后，向用户确认是否换卡或继续等，随后执行 `colab-ml-runner resume <run_key> --gpu-override <GPU> --json` 恢复运行（override 记入 `run_state.json` 历史，不改变 `plan.toml` 的 SHA256）。

### 计费与排队滑动窗口遥测（`telemetry.jsonl`）
- **独立持久化**：`~/.colab-ml-runner/telemetry.jsonl` 与 `runs/` 彻底解耦（不入 git，清理旧 `runs/` 目录后 `advise` 依然保留完整计费与排队记忆；写入为 best-effort 原子更新，失败绝不中断主流程）。
- **双策略滑动窗口（30 天）**：
  - **计费费率 (`CU/hr`)**：排除 `contaminated=true` 的并发污染会话，取最近至多 10 条洁净结算样本的中位数（`n >= 1` 即生效；无洁净结算时回退 `official_rate_per_hr`，再回退静态先验），快速收敛 Colab 调价。
  - **排队时长 (`P50/P90`)**：按有效等待扣除分层 `unlock_s`；优先使用本地时段桶（`day` 08:00–19:59 / `night` 20:00–07:59，需 `n >= 8`），否则退回全天（`n >= 3`），并在 `timeout_rate >= 0.2` 时以超时等待中位数对 P90 兜底防幸存者偏差。
  - **配额与保底**：每 GPU 保留 30 天内 ≤50 条非删失 + ≤25 条超时删失记录，并保底保留最近 3 条非删失与 5 条洁净计费记录（超 30 天动态标为 `window_stale`），防止冷门卡（如 H100）失忆。
- **常用命令**：首次启用或迁移后运行 `colab-ml-runner telemetry backfill --json` 从历史 `runs/` 幂等回填；日常用 `colab-ml-runner telemetry show --json` 查看各卡费率来源（`rate_source`）、排队来源（`queue_source`）与超时率；`advise --json` 会优先读取 `telemetry.jsonl`（若不存在则纯只读回退扫 `runs/`）。

### 短评测换卡铁律
> **短评测（< 1h）默认 `switch_policy = "reuse-if-compatible"`，直接留在当前 GPU 执行，严禁盲目释放训练卡再排队换 L4。**
> 实测表明，LLM 推理评测受显存带宽限制，留在 A100 上跑完 12–20 分钟（~2–3 CU）比销毁 A100 再排队 10–25m + 冷启 10m 换 L4 跑 1h（~4.35 CU + ~2h 墙钟）**既更快又更省钱**。仅在独立长评测（> 2h）且差价显著大于冷启动与排队成本时，才在 segment 边界考虑 `cheapest-est` 换卡。

---

## `plan.toml` Fields & Secret Hygiene

> **NEVER put secrets (`HF_TOKEN`, API keys, passwords) into `plan.toml`.** `plan.toml` is uploaded verbatim to Drive (`runs/<run_key>/plan.toml`) and copied into `outputs/<run_id>/scripts/plan.toml`. Set `HF_TOKEN` in your local shell environment instead — Stage 0 forwards it to the VM via `colab-operator`'s `chmod 600` env file.

### Top-Level & GPU Scheduling Fields
- `task` (required): Experiment identifier (`[a-zA-Z0-9._-]`).
- `gpu_priority` (required unless `[gpu.profiles.*]` is used): Ordered whitelist of GPUs from `["T4", "L4", "G4", "A100", "H100"]` (kept for backward compatibility as single-profile, single-tier shorthand).
- `cu_budget` (required): Maximum compute units; 95% triggers soft STOP + grace, 100% triggers immediate COLLECTING -> TEARDOWN -> ABORTED.
- `max_gpu_hours` (required): Wall-clock GPU safety cap (uses cooperative STOP with `stop_grace_s`).
- `session_max_hours` (optional, default `23.3`): Proactive Colab session rotation threshold (hours) before the 24h hard preemption limit.
- `ckpt_watch_mode` (optional, default `"mirror"`): Drive checkpoint watcher sync mode (`"copy"` | `"mirror"`).
- `ckpt_watch_bwlimit` (optional, default `"25M"`): Bandwidth limit for the background checkpoint watcher (`rclone --bwlimit`).
- `high_mem` (optional, default `false`), `max_rate` (optional CU/hr cap).
- `env_snapshot` (optional): Named `.tar.zst` venv snapshot under `colab_hub/snapshots/`.
- `requirements_file` (optional): Fallback requirements file inside repo if `python_mismatch=true` or no `env_snapshot` is set.
- `venv_path` (optional, default `null`): Explicit VM venv path; omitted or absent falls back to system `python3`.
- `[requires]` (optional): Hardware hard constraints (`bf16`, `fp8`, `fa3`, `min_vram_gb`, `min_sm`) auto-filtering incompatible GPUs via the capability table.
- `[gpu.profiles.<name>]` (optional): Tiered wait-patience pools (`tiers = [{ gpus = ["G4", "H100"], from_min = 0 }, { gpus = ["A100"], from_min = 45 }]`, `max_wait_min`, `on_exhausted = "ask" | "wait" | "fail"`).
- `[numerics]` (optional): Precision & architecture lock (`precision = "bf16" | "fp8" | "fp16" | "fp32" | "auto-pin"`, `window_pattern = "L" | "SSSL"`, `allow_change = "never" | "eval_only" | "warn"`).
- `[meta.gpu_decision]` (optional): Planning-time decision audit record (selected option, rationale, CU/time estimate snapshot).

### Inputs & Steps
- `[[inputs]]`: `alias`, `kind` (`model` | `dataset` | `artifact`), `id`, `revision` (pinned to commit SHA in Stage 0), optional `drive_path`.
- `[[steps]]`:
  - Core: `id`, `kind` (`train` | `eval` | `bench_latency` | `bench_throughput` | `preprocess` | `custom`), `io` (`quiet` | `overlap`), `cmd`, `resumable`, `max_retries`, `timeout_min`, `prefetch`, `inputs`.
  - New lifecycle & scheduling fields:
    - `rerun_on_new_vm` (optional, default `false`): Set `true` for local setup/seed steps (e.g., `seed_ckpt`) so they automatically re-execute after preemption or VM rotation instead of being skipped as `done`.
    - `stop_grace_s` (optional, default `600` for `train`): Cooperative STOP grace window (seconds) before hard kill; should be `>= 1 step duration + checkpoint save time`.
    - `gpu_profile` (optional): Reference a named `[gpu.profiles.<name>]` for this step.
    - `switch_policy` (optional, default `"reuse-if-compatible"`): Segment-boundary switching policy (`"reuse-if-compatible"` | `"cheapest-est"`).
  - Secrets/Env: `env` (non-secret static key/value map; keys matching `TOKEN|SECRET|KEY|PASSWORD` are rejected with exit 8), `env_from_local` (local env var names forwarded ONLY via `colab-operator job launch --env-file <tmpfile>`; redacted as `***` in markers and logs).

## User Script Contract

Every step command runs inside `/content/mlr/code` with these environment variables:
- `MLR_RUN_ID`: Run identifier (`<task>-<commit12>`)
- `MLR_OUT`: `/content/mlr/out/<run_id>` (write structured JSON outputs to `$MLR_OUT/results/`)
- `MLR_CKPT_DIR`: `/content/mlr/ckpt` (shared across GPU attempts for resumable training; restored from Drive on new VM)
- `MLR_STOP_FILE`: Path to the job's STOP file (`<job_dir>/STOP`, touched by `colab-operator job kill`, `abort`, `skip-step`, timeout, or 23.3h rotation)
- `MLR_NUMERICS_LOCK`: JSON/key-value numerics lock injected by the runner (e.g., `precision`, `window_pattern`). **Must take precedence over `--auto-*` flags.**
- `MLR_INPUTS_JSON` & `MLR_INPUT_<alias>`: Local SSD paths to cached inputs
- `HF_HUB_OFFLINE=1`, `HF_DATASETS_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1` (strict offline Stage 1)

User scripts MUST:
1. Write result JSON files under `$MLR_OUT/results/` (and optionally `$MLR_OUT/results/numerics.<step>.json` on first training step to pin effective numerics).
2. Write checkpoints atomically (write `.tmp`, then `os.replace`) under `$MLR_CKPT_DIR`.
3. On startup, detect and resume from the latest checkpoint in `$MLR_CKPT_DIR` if present (and fail-fast if expected resume state is missing rather than silently restarting from step 0).
4. Poll `$MLR_STOP_FILE` periodically; when it exists, save a final checkpoint and exit with code **`75`**.
5. Honor `$MLR_NUMERICS_LOCK` over `--auto-*` flags; if the allocated GPU cannot satisfy the lock (e.g., FP8 requested on A100, or FA3/SSSL on non-H100), exit immediately with code **`78`** — the runner excludes that GPU and re-acquires without consuming step retry count.

## Drive Artifact Layout (`gdrive:colab_hub/`)

- `cache/hf/<org>__<name>@<sha12>/` & `cache/datasets/<name>@<sha12>/`: Pinned Stage 0 caches.
- `runs/<task>-<commit12>/`: `run_state.json`, `cu_ledger.jsonl`, `code/code-<commit12>.tar`, `plan.toml`.
- `outputs/<task>-<commit12>/`: `scripts/{plan.toml, commands.sh, code/}`, `logs/<step>.attempt<N>.log`, `results/*.json`, `steps/<step>.json`, `manifest.json`.
- `ckpt/<task>-<commit12>/`: Cross-GPU training checkpoints (restored on new VM for resumable runs).

## Agent Operating Rules

1. **Non-blocking execution**: Always launch `run` and `resume` as background commands (`WaitMsBeforeAsync=500`, with `NotificationTimeoutSeconds`), then end your turn and wait for system notification. Never poll in a loop.
2. **Cooperative single-step stop (`skip-step`)**: When the user wants to end a training/RL step early and immediately proceed to the next step (e.g., eval) **on the same VM**, run `colab-ml-runner skip-step <run_key> --json` instead of `abort`. It writes a `SKIP_STEP` sentinel, triggers `$MLR_STOP_FILE` → Exit `75` atomic save, marks the step `done`, and continues without teardown/re-queue.
3. **Proactive 23.3h Colab Session Rotation**: Colab Pro+ enforces a hard 24h single-session preemption limit. At **23.3h** of session uptime, the runner proactively triggers cooperative STOP (`stop_grace_s`) → atomic checkpoint save & Drive sync → clean VM rotation, avoiding ungraceful 24h preemption step loss.
4. **Git / Experiment Branch Contract**:
   - Experiments only run on `exp/*` branches (pass `--create-branch` to auto-create `exp/<task>-<yyyymmdd>`).
   - Dirty working trees are rejected unless `--allow-dirty` is passed (which captures `dirty.patch` + SHA256).
   - Default is **NO push** (reproducibility uses the Drive code snapshot). Opt-in `--push-branch` only pushes `exp/*` after verifying repository ownership. Never runs `gh pr`.
5. **5-Layer GPU Teardown Guarantee**:
   - Layer 1: `try/finally` around all GPU-holding stages calls `colab-operator stop --verify`.
   - Layer 2: `SIGINT`, `SIGBREAK` (Windows), and `atexit` emergency stop handlers (unregistered only after teardown succeeds).
   - Layer 3: Background lock heartbeat (60s) + `sweep` / `teardown --orphans` stops `mlr-*`/`prep-*` sessions whose lock heartbeat is >10 min old while sparing active runs.
   - Layer 4: `max_gpu_hours` wall-clock cap + 23.3h rotation + CU budget circuit-breaker (95% soft STOP + grace, 100% immediate COLLECTING -> TEARDOWN -> ABORTED).
   - Layer 5: Manual / idempotent recovery (`colab-ml-runner abort <run_key>` cooperative sentinel / `--force`, `colab-ml-runner teardown <run_key>`, and `colab-ml-runner resume <run_key>` completing pending `TEARDOWN`, with Colab idle reclaim as final cloud backstop).
   - **Known blind spot**: If the local Windows host sleeps or loses power, Layers 1–4 cannot fire; rely on Colab's idle reclaim (Layer 5) and run `colab-ml-runner sweep` on wake.

## Unified Exit Codes

| Code | Class | Meaning |
|---|---|---|
| 0 | OK | Success |
| 1 | UNKNOWN | Unexpected error |
| 2 | USAGE | Invalid CLI args or plan schema |
| 3 | AUTH | OAuth/auth failure (no retry) |
| 4 | UNAVAILABLE | GPU quota/availability exhausted |
| 5 | NOT_FOUND | Session lost / preempted |
| 6 | TRANSIENT | Network/timeout/429/5xx |
| 7 | INTEGRITY | SHA256 mismatch (`verify` tamper or code snapshot mismatch) |
| 8 | GUARDRAIL | Safety rule rejected action |
| 9 | BUDGET | CU budget exceeded |
| 10 | WAIT_TIMEOUT / AWAITING_DECISION | Acquire wait timed out or patience exhausted (`on_exhausted="ask"`, zero GPU cost; resume with `--gpu-override`) |
| 75 | COOPERATIVE_STOP *(step script)* | User script saved checkpoint cleanly on `$MLR_STOP_FILE` |
| 78 | NUMERICS_INCOMPATIBLE *(step script)* | Allocated GPU cannot satisfy `$MLR_NUMERICS_LOCK` (runner excludes GPU & re-acquires; no step retry consumed) |

See [references/contracts.md](references/contracts.md), [references/gpu_catalog.md](references/gpu_catalog.md), and `schemas/*.schema.json` for full JSON contracts and GPU benchmarks.
