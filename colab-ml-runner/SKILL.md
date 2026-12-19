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

# 3. Inspect status / offline diagnostics / ledger / telemetry / orphan sweep (non-blocking)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner status <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner status <run_key> --remote --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner diagnose <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner diagnose --all --last 10 --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner sweep --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner ledger <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner telemetry show --json

# 4. Runtime controls on a live run (atomic IPC; NEVER mutates plan.toml or plan_sha256)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner extend <run_key> --cu-budget 120 --max-gpu-hours 12 --step-timeout-min 360 --reason "converging" --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner set-handoff <run_key> --window 10m --reason "chain eval" --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner set-handoff <run_key> --cancel --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner skip-step <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner abort <run_key> --json

# 5. Resume after interruption / preemption / AWAITING_DECISION (Exit 10; restores persisted launch overrides)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner resume <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner resume <run_key> --gpu-override A100 --json

# 6. Event wake-up (read-only 2nd background cmd), Commit-Only hot-patch (HOLDING), live-VM handoff, & verify
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner wait-event <run_key> --until-alert all --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner patch <run_key> --test-cmd "uv run pytest -q" --wait 120s --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner release <run_key> --reason "cannot fix" --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner run plan1.toml --handoff-window 10m --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner run plan2.toml --reuse-vm-from <run1_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner verify --drive <run_id> --json
```

## Core Agent Iron Rules

1. **>10 分钟任务必走 `plan.toml`**：严禁手写无心跳后台脚本或裸用 `colab-operator exec`/`nohup` 跑长任务；所有 >10m 训练/构建/评测必须纳入 `plan.toml`（享受保活心跳、断点续跑、CU 熔断与 5 层清场）。
2. **远端带宽优先（>100 MB 红线）**：外部大体积数据拉取、数据集构建与上传 Drive 一律在 Colab 远端完成并直推 Drive；**严禁私自回退到本机通过本地代理传输大数据**（确需借用必须先告知预估流量并获用户同意）。
3. **首次即停诊，严禁带病原样复撞**：遇到非抢占中止（如 `contaminated=true` 触发 `budget_trip`、健康推进中撞 `step.timeout_min`、确定性 QA/门禁失败）时，**第 1 次命中必须先读 `cu_ledger.jsonl` / `diagnose` 核对 `cu_own_est` vs `account_delta`（并检查 `untracked_vm_burn_warnings`）**，定位修正根因后再重拉，严禁原参重跑第 2/3 轮。多卡并发巡检必须并列播报 `cu_own_est / cu_budget (mode, rate_source)` 与全账号 `account_delta / balance (active_assignments, api_rate)`；发车前确认 **`cu_budget >= 1.5 × 预计耗时 × 单卡费率`** 且 **`step.timeout_min >= 2 × 峰值单步耗时`**。
4. **规划期 GPU 协商与短评测铁律**：中长跑开跑前先用 `advise` + [references/gpu_catalog.md](references/gpu_catalog.md) 生成 2–3 张方案卡并用 `ask_question` 最多问 3 题拍板；**短评测（< 1h）默认 `switch_policy = "reuse-if-compatible"` 留在当前 GPU 跑完**，严禁盲目释卡换 L4。
5. **非阻塞执行与 `wait-event`**：`run`/`resume` 一律后台启动（`WaitMsBeforeAsync=500` + `NotificationTimeoutSeconds`），严禁轮询；需监听 `HOLDING`/`HANDOFF_WAIT` 或 `cpu_stall`/`ram_high` 时并行起只读 `wait-event`。
6. **严禁密钥入 `plan.toml` & Git `exp/*` 铁律**：密钥仅放本地环境变量并通过 `env_from_local` 注入（`chmod 600`）；仅在 `exp/*` 分支运行（`--create-branch`），默认 **NO push**（靠 Drive `code-<commit12>.tar` 复现），绝不运行 `gh pr`。
7. **吞吐自检与多步权重保护**：正式大跑前完成 [Pre-Flight Throughput & IO Audit](references/throughput_io_checklist.md)，冒烟后看 `diagnose` 检查 `low_gpu_util`（`p50 < 50%`）；多步串联 plan 显式设 `ckpt_watch_mode = "copy"`。
8. **5 层 GPU 清场保障**：L1 `try/finally` `stop --verify` · L2 `SIGINT`/`SIGBREAK`/`atexit` · L3 60s 心跳 + `sweep` 清孤儿 · L4 `max_gpu_hours` + 23.3h 主动轮换 + 95%/100% CU 熔断 · L5 `abort`/`teardown`/`resume` + 云端空闲回收（Windows 休眠/断电盲区醒来后立即 `sweep`）。

## User Script Contract (Essential)

Steps run in `/content/mlr/code` offline (`HF_HUB_OFFLINE=1`) with `$MLR_OUT`, `$MLR_CKPT_DIR`, `$MLR_SCRATCH_DIR`, `$MLR_CPU_COUNT`, `$MLR_SHM_FREE_MB`, `$MLR_STOP_FILE`, `$MLR_PROGRESS_FILE`, `$MLR_NUMERICS_LOCK`, `$MLR_CODE_SHA`, `$MLR_INPUT_<alias>`:
- Write JSON outputs under `$MLR_OUT/results/`; save checkpoints atomically (`.tmp` + `os.replace`) under `$MLR_CKPT_DIR` (never cache scratch into `$MLR_OUT`/`$MLR_CKPT_DIR`).
- Poll `$MLR_STOP_FILE` → save checkpoint & exit **`75`**; honor `$MLR_NUMERICS_LOCK` over `--auto-*` → exit **`78`** if GPU incompatible (excludes GPU without consuming step retries).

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
| 10 | WAIT_TIMEOUT / AWAITING_DECISION | Wait timed out or patience exhausted (`on_exhausted="ask"`, 0 CU; resume with `--gpu-override`) |
| 75 / 78 | COOPERATIVE_STOP / NUMERICS_INCOMPATIBLE *(step)* | Clean checkpoint exit on `$MLR_STOP_FILE` (`75`) / GPU incompatible with `$MLR_NUMERICS_LOCK` (`78`) |

## Detailed References

- **`plan.toml` 全字段、GPU 5 步协商、遥测、运行时覆盖（`extend` / `set-handoff`）与完整脚本契约**: [references/plan_spec.md](references/plan_spec.md)
- **GPU 吞吐与数据管线自检清单（Pre-Flight Throughput & IO Audit：并发拉取 / HDF5→memmap / DataLoader / 评测防卡死）**: [references/throughput_io_checklist.md](references/throughput_io_checklist.md)
- **生命周期控制（`wait-event`、6 门禁 Commit-Only 热修 `HOLDING`、3 阶段 `HANDOFF_WAIT` 与 5 层清场详解）**: [references/lifecycle_and_handoff.md](references/lifecycle_and_handoff.md)
- **GPU 硬件能力表、实测吞吐与排队先验**: [references/gpu_catalog.md](references/gpu_catalog.md)
- **Drive 目录布局、IPC 文件与环境变量契约**: [references/contracts.md](references/contracts.md) & `schemas/*.schema.json`
