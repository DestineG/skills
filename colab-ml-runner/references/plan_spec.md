# `plan.toml` Specification, GPU Selection Protocol & User Script Contract

> **NEVER put secrets (`HF_TOKEN`, API keys, passwords) into `plan.toml`.** `plan.toml` is uploaded verbatim to Drive (`runs/<run_key>/plan.toml`) and copied into `outputs/<run_id>/scripts/plan.toml`. Set `HF_TOKEN` in your local shell environment instead — Stage 0 forwards it to the VM via `colab-operator`'s `chmod 600` env file.

---

## GPU 选型协商协议（Planning-Time Interactive GPU Selection）

在正式启动中长周期实验（Stage 0 规划期）前，Agent **必须**执行以下 5 步协商流程，让用户在开跑前“锁定数值、定好耐心”，让编排器在运行期“只在兼容卡池内灵活调度”。GPU 能力表、实测吞吐、排队数据与换卡公式见 [gpu_catalog.md](gpu_catalog.md)。

### 5 步标准流

1. **自动采集上下文（不打扰用户）**
   - **工作负载**：各阶段类型（预训练 / SFT / RL / Eval）、参数量 $N$、步数/tokens、`seq_len`/batch、ckpt 与数据集体积（核算本地 200 GB SSD 余量）。
   - **脚本能力**：通过读取脚本或 `--help` 确认是否支持 FP8、是否依赖 FA3（如 `window_pattern=SSSL`）、是否支持 `resume`、是否响应 `$MLR_STOP_FILE`、是否自动调 micro-batch。
   - **经济与排队**：执行 `colab-operator usage --json` 获取账户余额与实时费率；结合 [gpu_catalog.md](gpu_catalog.md) 或运行 `colab-ml-runner advise plan.toml --json` 汇总估算（优先读取 `~/.colab-ml-runner/telemetry.jsonl` 滑动窗口统计，可用 `telemetry show --json` 查看）。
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

## `plan.toml` Top-Level & Scheduling Fields

- `task` (required): Experiment identifier (`[a-zA-Z0-9._-]`).
- `gpu_priority` (required unless `[gpu.profiles.*]` is used): Ordered whitelist of GPUs from `["T4", "L4", "G4", "A100", "H100"]` (kept for backward compatibility as single-profile, single-tier shorthand).
- `cu_budget` (required): Maximum compute units; 95% triggers soft STOP + grace, 100% triggers immediate COLLECTING -> TEARDOWN -> ABORTED.
- `cu_budget_mode` (optional, default `"per_vm"`): Budget accounting mode (`"per_vm"` | `"strict_account"`). Under `"per_vm"`, solo runs use `max(bal_at_acquired - bal_now, own_rate_integrated_cu)` while concurrent runs (`active_assignments > 1`) switch smoothly to piecewise per-VM rate attribution (solo/gated `Δrate` > same-account local sibling conservation share > prior × `1.15`), preventing cross-VM double-counting from tripping innocent runs. Parallel tracks on the same host (`track_a_mlr.json`, `track_b_mlr.json`) share the default account scope automatically (and forward active sibling `--colab-config` paths to `colab-operator acquire`); set `COLAB_MLR_ACCOUNT_ID` when running multiple distinct Google accounts on the same host to isolate sibling pools. Use `"strict_account"` to explicitly cap total account CU drop.
- `min_account_balance` (optional, default `50.0` via `COLAB_MLR_MIN_BALANCE`): Global account CU safety floor (set `0` to disable); when account balance hits `<= min_account_balance`, all runners trigger cooperative `soft_stop` regardless of `cu_budget_mode`.
- `account_delta_cap` (optional, default `null`): Optional cap on total account CU drop during a run (triggers cooperative `soft_stop`).
- `transfer_backend` (optional, default `"drive-api"`): VM Drive transfer backend (`"drive-api"` pure-Python REST v3 or `"rclone"` manual override; never silently falls back to `rclone` on error).
- `max_parallel_inputs` (optional, default `3`, range `1..8`): Maximum concurrent VM-side background Drive input pulls during `PROVISIONING` (`pull --background --tag prov-<alias>`, LPT largest-first scheduling, polled via one `jobs list` RPC per tick; set `1` for serial foreground pull).
- `pull_workers` (optional, default `8`, range `1..16`): Per-input parallel transfer streams passed as `--transfers` to `colab-drive-bridge pull` (`drive-api --workers` up to 16 for pulls / capped at 4 for uploads; `rclone --transfers`).
- `max_gpu_hours` (required): Wall-clock GPU safety cap (uses cooperative STOP with `stop_grace_s`).
- `session_max_hours` (optional, default `23.3`): Proactive Colab session rotation threshold (hours) before the 24h hard preemption limit.
- `ckpt_watch_mode` (optional, default `"mirror"`): Drive checkpoint watcher sync mode (`"copy"` | `"mirror"`). Multi-step plans (`len(steps) > 1`) should set `ckpt_watch_mode = "copy"`.
- `ckpt_watch_bwlimit` (optional, default `"25M"`): Bandwidth limit for the background checkpoint watcher (`rclone --bwlimit`).
- `high_mem` (optional, default `false`), `max_rate` (optional CU/hr cap).
- `env_snapshot` (optional): Named `.tar.zst` venv snapshot under `colab_hub/snapshots/`.
- `requirements_file` (optional): Fallback requirements file inside repo if `python_mismatch=true` or no `env_snapshot` is set.
- `venv_path` (optional, default `null`): Explicit VM venv path; omitted or absent falls back to system `python3`.
- `[requires]` (optional): Hardware hard constraints (`bf16`, `fp8`, `fa3`, `min_vram_gb`, `min_sm`) auto-filtering incompatible GPUs via the capability table.
- `[gpu.profiles.<name>]` (optional): Tiered wait-patience pools (`tiers = [{ gpus = ["G4", "H100"], from_min = 0 }, { gpus = ["A100"], from_min = 45 }]`, `max_wait_min`, `on_exhausted = "ask" | "wait" | "fail"`).
- `[numerics]` (optional): Precision & architecture lock (`precision = "bf16" | "fp8" | "fp16" | "fp32" | "auto-pin"`, `window_pattern = "L" | "SSSL"`, `allow_change = "never" | "eval_only" | "warn"`).
- `[meta.gpu_decision]` (optional): Planning-time decision audit record (selected option, rationale, CU/time estimate snapshot).
- `[smoke]` (optional, **strongly recommended for train steps that load prior checkpoints**): fail-fast checks that cost 0 CU / ~2 min instead of a 15–45 min re-provision:
  - `local_cmd` + `local_timeout_min` (default 10): runs on the host in PREFLIGHT (cwd = git repo root, env `MLR_SMOKE=1`, `MLR_SMOKE_MODE=local`) before any GPU is acquired — e.g. strict `load_state_dict` of the real init ckpt + 1 forward pass on CPU. Non-zero exit → exit 8 (GUARDRAIL), run `FAILED`, no CU spent. Also runs under `--dry-run`; emergency bypass `run --skip-local-smoke` (recorded in `run_state.json` + ledger).
  - `vm_cmd` + `vm_inputs` + `vm_timeout_min` (default 10): runs on the VM during PROVISIONING right after env/code/ckpt restore and the pull of the small `vm_inputs` only, **before the remaining (large) inputs are pulled**. Same env as steps (`MLR_INPUT_<alias>`, `MLR_CKPT_DIR`, `MLR_SCRATCH_DIR`, offline HF) plus `MLR_SMOKE=1`; venv `bin/` first on `PATH`; `$MLR_OUT` = `/content/mlr/smoke/<run_id>` (never hashed into the manifest). Failure/timeout → exit 8, immediate 5-layer teardown.
- `[retry]` (optional): `policy = "smart"` (default) | `"always"` (legacy), `fast_fail_window_s` (default 60), `transient_patterns` (extra regexes). `smart` keeps retrying **transient** failures (exit 75/137/143, lost exit code, job missing, NCCL / connection reset / 5xx / Drive FUSE IO, user patterns) up to `max_retries`, swaps to a fresh VM on **hardware faults** (ECC / Xid / CUDA device-side assert / GPU fallen off bus — no in-place retry, no hold, no GPU-type exclusion), and stops a step as soon as the **same Python exception line** repeats on two consecutive attempts (or the same bare `rc` repeats with both attempts `< fast_fail_window_s`). Each failure is recorded under `run_state.json → steps.<id>.failures[]` (signature, exception, transient/hardware reason, duration); a stop records `steps.<id>.fast_fail` + a `step_fast_fail` ledger event.
- `on_step_fail` (optional, default `"teardown"`): Failure lifecycle policy (`"teardown"` | `"hold"`). See [lifecycle_and_handoff.md](lifecycle_and_handoff.md) for all 6 hot-patch gates.
- `hold_timeout_min` (optional, default `10`, hard cap `<= 15`), `hold_min_provision_s` (optional, default `300`): Hold timeout window (enforced via `max(dt_mono, dt_iso)` against Windows sleep drift) and provisioning threshold for non-scarce GPUs.
- `on_done` (optional, default `"teardown"` | `"handoff"`) & `handoff_timeout_min` (optional, default `10`, hard cap `<= 15`): Opt-in post-`COLLECTING` live-VM session handoff (also via `run --handoff-window 10m` or runtime `set-handoff <run_key> --window 10m`). See [lifecycle_and_handoff.md](lifecycle_and_handoff.md).
- Runtime stall & memory watchdogs (top-level defaults, also overridable per step; zero extra RPCs via 30s `job_progress`):
  - `stall_action` (optional, default `"warn"`): Action when `cpu_stall` hits `stall_timeout_min`: `"warn"` (non-destructive alert + `wait-event` wakeup, **default — never false-kills**), `"hold"` (stop hung step and enter `HOLDING` for in-place hot-patch), or `"kill"` (terminate rc=124 -> smart retry/fail).
  - `stall_timeout_min` (default `15`), `stall_warn_min` (default `10`), `gpu_idle_warn_min` (default `20`, warn-only for chatty/multi-core CPU without GPU), `stall_grace_min` (default `10`, startup prewarm exclusion), `ram_warn_pct` (default `85`, 2 consecutive polls -> `ram_high` warn-only with `pg_rss_mb` + `shm_used_mb`).
  - `cpu_stall` requires ALL THREE on non-`preprocess` GPU steps after startup grace: `gpu_util < 5%`, silent `log_bytes` + `$MLR_PROGRESS_FILE`, and instantaneous 30s-differential `pg_cpu_pct <= 130%` (covers both 0% deadlocks and 100% single-core Python loops while sparing multi-core `ProcessPoolExecutor`). Alerts are written to `run_state.json -> current.alerts[]` (capped at last 50) and `events.jsonl` (`type="step_alert"`).

### Inputs & Steps
- `[[inputs]]`: `alias`, `kind` (`model` | `dataset` | `artifact`), `id`, `revision` (pinned to commit SHA in Stage 0), optional `drive_path`.
- `[[steps]]`:
  - Core: `id`, `kind` (`train` | `eval` | `bench_latency` | `bench_throughput` | `preprocess` | `custom`), `io` (`quiet` | `overlap`), `cmd`, `resumable`, `max_retries`, `timeout_min`, `prefetch`, `inputs`.
  - Lifecycle & scheduling fields:
    - `rerun_on_new_vm` (optional, default `false`): Set `true` for local setup/seed steps (e.g., `seed_ckpt`) so they automatically re-execute after preemption or VM rotation instead of being skipped as `done`.
    - `stop_grace_s` (optional, default `600` for `train`): Cooperative STOP grace window (seconds) before hard kill; should be `>= 1 step duration + checkpoint save time`.
    - `gpu_profile` (optional): Reference a named `[gpu.profiles.<name>]` for this step.
    - `switch_policy` (optional, default `"reuse-if-compatible"`): Segment-boundary switching policy (`"reuse-if-compatible"` | `"cheapest-est"`).
    - `code_paths` (optional, default `[]` = entire repo): Repo-relative file paths/prefixes/globs this step depends on; used by hot-patch Gate 4 to decide whether a completed step is affected by a diff (`--from-step` vs `--allow-mixed-revisions`).
    - `ckpt_glob` (optional, default `*<step_id>*`): Filename glob matching this step's checkpoints under `$MLR_CKPT_DIR` / Drive `ckpt/` for rev0 cleanup on hot-patch (preserved steps' `*_best*` weights are never deleted).
  - Secrets/Env: `env` (non-secret static key/value map; keys matching `TOKEN|SECRET|KEY|PASSWORD` are rejected with exit 8), `env_from_local` (local env var names forwarded ONLY via `colab-operator job launch --env-file <tmpfile>`; redacted as `***` in markers and logs).

---

## Launch-Time & Runtime Overrides (Immutable `plan.toml` / `plan_sha256`)

- **Launch override persistence on `resume`**: CLI flags passed to `run` (`--cu-budget`, `--max-gpu-hours`, `--gpu-priority`, `--on-step-fail`, `--hold-timeout-min`, `--on-done`, `--handoff-window`) are persisted under `run_state.json -> config` (`launch_overrides`) and faithfully restored by `resume` without mutating `plan.toml` or `plan_sha256`. `resume` also accepts explicit overrides if you need to adjust limits on resume.
- **Live budget / wall / step-timeout extension (`extend`)**:
  - `colab-ml-runner extend <run_key> [--cu-budget <float>] [--max-gpu-hours <float>] [--step-timeout-min <int>] [--step <id>] [--reason <str>] [--force] [--json]`
  - Atomically writes `<run_dir>/BUDGET_OVERRIDE.json`. Raising limits is allowed by default; lowering requires `--force` (tracked per field via `force_fields` so merging multiple requests never leaks `--force` across fields).
  - Hard guardrails (never bypassed even with `--force`): cannot breach `min_account_balance` headroom (fails closed when no balance is recorded yet) or the `23.3h` Colab session rotation ceiling (`min(session_max_hours, 23.3)`).
  - Budget/timeout planning hygiene: before launch confirm `cu_budget >= 1.5 × expected_hours × gpu_rate` and `step.timeout_min >= 2 × peak_step_duration`; on any non-preemption abort inspect `cu_ledger.jsonl` / `diagnose` (`cu_own_est` vs `account_delta` and `untracked_vm_burn_warnings`) before re-running.
  - Consumed atomically on the runner's 30s tick (and on `resume` / `HOLDING` / `HANDOFF_WAIT` ticks, with explicit `resume` CLI flags taking strict precedence over stale pending overrides), updating in-memory effective limits and logging to `cu_ledger.jsonl` (`event="budget_override"`) and `run_state.json -> budget_overrides[]` without altering `plan.toml` or `plan_sha256`.
- **Live post-`COLLECTING` handoff toggle (`set-handoff`)**:
  - `colab-ml-runner set-handoff <run_key> [--window 10m | --cancel] [--reason <str>] [--json]`
  - Atomically writes `<run_dir>/HANDOFF_OVERRIDE.json` (enable `<= 15m` hard ceiling, or explicit `action="cancel"` marker to prevent enable-vs-cancel races), allowing a running `on_done="teardown"` run to switch into interactive `HANDOFF_WAIT` at the `COLLECTING -> TEARDOWN` decision point (including resume from `COLLECTING`) while preserving all balance, `min(session_max_hours, 23.3h)` rotation, timeout teardown, and pre-queued handoff guardrails.

---

## User Script Contract

Every step command runs inside `/content/mlr/code` with these environment variables:
- `MLR_RUN_ID`: Run identifier (`<task>-<commit12>`)
- `MLR_OUT`: `/content/mlr/out/<run_id>` (write structured JSON outputs to `$MLR_OUT/results/`)
- `MLR_CKPT_DIR`: `/content/mlr/ckpt` (shared across GPU attempts for resumable training; restored from Drive on new VM; all `*_best.pt` / `*_best.*` weights are always preserved across preemptions)
- `MLR_SCRATCH_DIR`: `/content/mlr/scratch` (VM-local ephemeral fast SSD cache shared across steps on the same VM; NEVER hashed into `manifest.json` or synced to Drive; include `$MLR_CODE_SHA` in cache keys so hot-patched revisions never reuse stale caches)
- `MLR_CODE_SHA` & `MLR_CODE_REV`: Active git commit SHA and hot-patch revision index (`0`, `1`, ...), recorded in step markers (`code_sha`) and available for cache keying
- `MLR_CPU_COUNT`: Host vCPU count (`os.cpu_count()`) for DataLoader worker sizing
- `MLR_SHM_FREE_MB`: Free `/dev/shm` space in MiB probed at step launch (`0` on non-Linux hosts)
- `MLR_STOP_FILE`: Path to the job's STOP file (`<job_dir>/STOP`, touched by `colab-operator job kill`, `abort`, `skip-step`, timeout, or 23.3h rotation)
- `MLR_PROGRESS_FILE`: Path to the optional live progress JSON (`<job_dir>/progress.json`, outside `$MLR_OUT` so it never pollutes `manifest.json`; updating it atomically resets `cpu_stall` silence timers)
- `MLR_NUMERICS_LOCK`: JSON/key-value numerics lock injected by the runner (e.g., `precision`, `window_pattern`). **Must take precedence over `--auto-*` flags.**
- `MLR_INPUTS_JSON` & `MLR_INPUT_<alias>`: Local SSD paths to cached inputs
- `HF_HUB_OFFLINE=1`, `HF_DATASETS_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1` (strict offline Stage 1)
- *(Automatic VM-side safeguards in `mlr_step.py`)*: 30s background `nvidia-smi` sampling writes compact `gpu_metrics` (`gpu_util_p50/p90`, `vram_peak_mb/pct`) into `$MLR_OUT/steps/<step>.json`, and POSIX steps run in an isolated process group (`start_new_session=True` + `os.killpg` on exit) to prevent zombie DataLoader workers from leaking VRAM or `/dev/shm`.

User scripts MUST:
1. Write result JSON files under `$MLR_OUT/results/` (and optionally `$MLR_OUT/results/numerics.<step>.json` on first training step to pin effective numerics).
2. Write checkpoints atomically (write `.tmp`, then `os.replace`) under `$MLR_CKPT_DIR`.
3. On startup, detect and resume from the latest checkpoint in `$MLR_CKPT_DIR` if present (and fail-fast if expected resume state is missing rather than silently restarting from step 0).
4. Poll `$MLR_STOP_FILE` periodically; when it exists, save a final checkpoint and exit with code **`75`**.
5. Honor `$MLR_NUMERICS_LOCK` over `--auto-*` flags; if the allocated GPU cannot satisfy the lock (e.g., FP8 requested on A100, or FA3/SSSL on non-H100), exit immediately with code **`78`** — the runner excludes that GPU and re-acquires without consuming step retry count.
