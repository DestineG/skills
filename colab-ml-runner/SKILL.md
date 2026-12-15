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
#    run_state.json persists local COLAB_CLI_CONFIG automatically (override via --colab-config <path>)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner status <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner status <run_key> --remote --json

# 4. Cooperative control: skip current step (stay on same VM) or abort entire run
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner skip-step <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner abort <run_key> --json

# 5. Resume after interruption / preemption / AWAITING_DECISION (Exit 10)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner resume <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner resume <run_key> --gpu-override A100 --json

# 6. Verify output integrity locally or directly from Drive (exits 7 on any 1-byte tamper)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner verify <output_dir> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner verify --drive <run_id> --json

# 7. Offline diagnostics (stage timings, subproc latency, GPU util alerts), orphan sweep, ledger & telemetry
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner diagnose <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner diagnose --all --last 10 --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner sweep --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner ledger <run_key> --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner telemetry backfill --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner telemetry show --json

# 8. Event wake-up (read-only, never touches the GPU): launch as a SECOND background command next to `run`/`resume`;
#    exits within ~2s when state matches --until or health alert matches --until-alert (cpu_stall,gpu_idle_chatty,ram_high)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner wait-event <run_key> --until-alert all --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner wait-event --plan plan.toml --require-change --until-alert all --json

# 9. Opt-in HOLDING Commit-Only hot-patch / immediate GPU release (Architecture A'; never touches GPU directly)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner patch <run_key> --test-cmd "uv run pytest -q" --wait 120s --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner release <run_key> --reason "cannot fix in window" --json

# 10. Opt-in live-VM session handoff / run chaining (Route A; zero-contamination 3-phase CLAIM -> ACK -> ARMED)
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner run plan1.toml --handoff-window 10m --json
uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner run plan2.toml --reuse-vm-from <run1_key> --json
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

### GPU 吞吐与数据管线自检清单（Pre-Flight Throughput & IO Audit）
在编写/审阅训练代码、`validate` 及正式大跑前的 1–2 epoch 冒烟阶段，Agent **必须**逐项核对以下防呆项，避免在大卡上出现“高单价低利用率”：
1. **数据读取、并发拉取与缓存构建铁律（按需选型，实测验收）**：
   - **PROVISIONING 并发拉取（Runner 层通用提速）**：多 `[[inputs]]` 计划默认启用受控并发拉取（`max_parallel_inputs = 3` + `pull_workers = 8`），以 VM 端独立后台进程（`pull --background --tag prov-<alias>`）并发从 Drive 内网拉取并按体积 LPT 大文件优先调度，避免多流在 Colab 单 Jupyter kernel 排队串行或触发 `colab exec` 超时；首次调高 `pull_workers`（如 `8 -> 12`）前，先在 CPU VM 跑一次 `~0.1 CU` 吞吐探针确认多流带宽上限。
   - **缓存命中顺序与并行构建（杜绝假未命中与 HDF5 锁串行）**：
     - 尽量避免在 `DataLoader` worker `__getitem__` 中对压缩 HDF5/Parquet 做高频随机小块解压或重复的 `df.iloc`/字符串时间解析；
     - **`READY` 先检后建**：永远**先遍历全部候选目录查找已有 `READY` 标记并校验 `.bin` 精确字节数**，命中即直接复用；仅当所有候选目录均未命中时，才按剩余空间选址新建（重建前先 `unlink` 旧 `READY`；严禁先估空间跳过已有缓存导致重复重建）；
     - **`ProcessPoolExecutor` 分块构建**：解包 HDF5/压缩源时严禁用 `ThreadPoolExecutor`（会撞 `libhdf5` 全局锁退化为单核）；改用 `ProcessPoolExecutor` 按小块（如 `~256` 行）流式读取以控内存峰值，fork 前父进程不持任何 `h5py` 句柄，worker 函数置于轻量独立模块（仅 `import numpy/h5py/hdf5plugin`，**严禁顶层 `import torch`/模型代码**，并尽量跨模态复用进程池）且直接写 `np.memmap(mode="r+")`；**严禁在每个 worker 内调用全文件 `mm.flush()`**（避免对 20+ GB 文件触发多次全量 `msync` 风暴），统一由父进程在 `os.replace` 前做 1 次 `os.fsync`；
     - **分级落盘、跳过单次读与实测埋点**：大体积临时缓存默认落入 `$MLR_SCRATCH_DIR`（`/content` 网络持久盘实测写速约 `150–500 MB/s`，改造前先用 `dd ... oflag=direct` 实测写速）；仅在主机 RAM 充裕时将热模态放入 `/dev/shm` 且**硬上限 `<= 40% RAM`**（防止与 DataLoader 抢内存 OOM）；只在最终评测读一遍的 `test_ds` **跳过缓存**；严禁在确认零下游消费者前删除原始 HDF5；每个模态打印 `cache_hit/build`、读入/写出字节数与耗时秒数；
     - 无论选用哪种本地临时缓存，**严禁落入 `$MLR_OUT` 或 `$MLR_CKPT_DIR`**（避免被哈希或误传 Drive）。
   - **中期标准（Stage 3 / 预计冷启 `>= 5` 台 VM 的高频复用新数据集）**：数据生产源头直接产出训练原生 **`Flat FP16` + byte-shuffle + 64 MB `zstd` 分块**（配 Parquet 索引与内容哈希 `manifest.json`，不依赖路径/mtime），拉取时按块并发流式解码直落 `$MLR_SCRATCH_DIR`（支持断点续传、将建缓存耗时压至 `0` 并缩小 Drive 传输体积）；HDF5 退居冷备主档，不进入训练关键路径。
   - Worker 尽量只传最小原生精度切片（如 `fp16`）减少 PCIe H2D 带宽，可并行化的插值/增强按需迁到 GPU batch 侧执行。
2. **DataLoader 与计算同步（消灭等待气泡）**：
   - 使用 `num_workers > 0`（参考 `$MLR_CPU_COUNT`）时默认开启 `persistent_workers=True`、`prefetch_factor >= 2`、`pin_memory=True`、`non_blocking=True`；
   - 严禁在 `forward()` 或每步训练循环内频繁调用 `.item()` / `.cpu()` 触发隐式 `cudaStreamSynchronize`；CUDA 下优先 `AdamW(..., fused=True)` 及 `_foreach` 融合 EMA 更新。
3. **显存匹配、防单核 CPU 静默卡死与多步权重保护（0-CU 前置防呆）**：
   - **充分统计量优先 & 禁止像素级单核循环（`eval`/后处理红线）**：
     - 凡涉及 `> 10^6` 元素（如 `(2552, 200, 200)`）的评测/Bootstrap，**必须先逐样本/逐 batch 算出充分统计量**（如每样本每阈值/半径的 FSS 分子分母、累计误差），Bootstrap **严禁**在像素层堆叠或循环内调用单核 `scipy`/`sklearn`（复杂度必须锁死在 `O(B × N_samples)`）；
     - 严禁把全量 3D/4D 大张量整块转为 `float64` 拷贝（二值掩码用 `uint8`、概率用 `float32`，仅在单 batch/单切片转 `float64`）；单遍 `DataLoader` 禁开 `persistent_workers`，跨阶段显式 `del` + `gc.collect()`。
   - **强制阶段日志与本地尺度外推冒烟（2 min / 0 CU 拦截雷区）**：
     - 任何耗时 `> 30s` 的训练/评测阶段必须 `flush=True` 打印带耗时与 RSS 的阶段日志（如 `[PHASE_X] elapsed_s=82.8 rss_gb=6.50`），长循环建议原子写入 `$MLR_PROGRESS_FILE`（位于 `<job_dir>/progress.json`，不污染 `$MLR_OUT` manifest）；
     - 新增或修改 `eval`/后处理脚本时，必须在 `[smoke].local_cmd` 跑 `--limit 128`（或真实分辨率合成栈）并**按线性外推全量耗时与峰值 RSS 断言**，超预算直接在本地 0 CU 拦停。
   - 冒烟后立即检查 `colab-ml-runner diagnose <run_key> --json` 中的 `gpu_utilization`（`gpu_util_p50`、`gpu_util_p90`、`vram_peak_mb`）：若训练步 `>=180s` 触发 `low_gpu_util`（`p50 < 50%`）或显存 `<18 GB` 却占用了 `G4/A100/H100`，先修数据管线或切至 `L4/A100` 再发长跑；
   - 多步串联 plan（`len(steps) > 1`）显式设置 `ckpt_watch_mode = "copy"`（避免默认 `"mirror"` 在跨步抢占换机后反向删除 Drive 早期权重）。
   - 纯 CPU 步（如 LightGBM / 预处理）若耗时 `>= 3 min`，尽量移出高单价 GPU plan（或置于 Stage 0 / 本地 CPU），避免触发 `gpu_unused_on_gpu_vm` 烧卡。

---

## `plan.toml` Fields & Secret Hygiene

> **NEVER put secrets (`HF_TOKEN`, API keys, passwords) into `plan.toml`.** `plan.toml` is uploaded verbatim to Drive (`runs/<run_key>/plan.toml`) and copied into `outputs/<run_id>/scripts/plan.toml`. Set `HF_TOKEN` in your local shell environment instead — Stage 0 forwards it to the VM via `colab-operator`'s `chmod 600` env file.

### Top-Level & GPU Scheduling Fields
- `task` (required): Experiment identifier (`[a-zA-Z0-9._-]`).
- `gpu_priority` (required unless `[gpu.profiles.*]` is used): Ordered whitelist of GPUs from `["T4", "L4", "G4", "A100", "H100"]` (kept for backward compatibility as single-profile, single-tier shorthand).
- `cu_budget` (required): Maximum compute units; 95% triggers soft STOP + grace, 100% triggers immediate COLLECTING -> TEARDOWN -> ABORTED.
- `cu_budget_mode` (optional, default `"per_vm"`): Budget accounting mode (`"per_vm"` | `"strict_account"`). Under `"per_vm"`, solo runs use `max(bal_at_acquired - bal_now, own_rate_integrated_cu)` while concurrent runs (`active_assignments > 1`) switch smoothly to piecewise per-VM rate attribution (solo/gated `Δrate` > same-account local sibling conservation share > prior × `1.15`), preventing cross-VM double-counting from tripping innocent runs. Parallel tracks on the same host (`track_a_mlr.json`, `track_b_mlr.json`) share the default account scope automatically; set `COLAB_MLR_ACCOUNT_ID` when running multiple distinct Google accounts on the same host to isolate sibling pools. Use `"strict_account"` to explicitly cap total account CU drop.
- `min_account_balance` (optional, default `50.0` via `COLAB_MLR_MIN_BALANCE`): Global account CU safety floor (set `0` to disable); when account balance hits `<= min_account_balance`, all runners trigger cooperative `soft_stop` regardless of `cu_budget_mode`.
- `account_delta_cap` (optional, default `null`): Optional cap on total account CU drop during a run (triggers cooperative `soft_stop`).
- `transfer_backend` (optional, default `"drive-api"`): VM Drive transfer backend (`"drive-api"` pure-Python REST v3 or `"rclone"` manual override; never silently falls back to `rclone` on error).
- `max_parallel_inputs` (optional, default `3`, range `1..8`): Maximum concurrent VM-side background Drive input pulls during `PROVISIONING` (`pull --background --tag prov-<alias>`, LPT largest-first scheduling, polled via one `jobs list` RPC per tick; set `1` for serial foreground pull).
- `pull_workers` (optional, default `8`, range `1..16`): Per-input parallel transfer streams passed as `--transfers` to `colab-drive-bridge pull` (`drive-api --workers` up to 16 for pulls / capped at 4 for uploads; `rclone --transfers`).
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
- `[smoke]` (optional, **strongly recommended for train steps that load prior checkpoints**): fail-fast checks that cost 0 CU / ~2 min instead of a 15–45 min re-provision:
  - `local_cmd` + `local_timeout_min` (default 10): runs on the host in PREFLIGHT (cwd = git repo root, env `MLR_SMOKE=1`, `MLR_SMOKE_MODE=local`) before any GPU is acquired — e.g. strict `load_state_dict` of the real init ckpt + 1 forward pass on CPU. Non-zero exit → exit 8 (GUARDRAIL), run `FAILED`, no CU spent. Also runs under `--dry-run`; emergency bypass `run --skip-local-smoke` (recorded in `run_state.json` + ledger).
  - `vm_cmd` + `vm_inputs` + `vm_timeout_min` (default 10): runs on the VM during PROVISIONING right after env/code/ckpt restore and the pull of the small `vm_inputs` only, **before the remaining (large) inputs are pulled**. Same env as steps (`MLR_INPUT_<alias>`, `MLR_CKPT_DIR`, `MLR_SCRATCH_DIR`, offline HF) plus `MLR_SMOKE=1`; venv `bin/` first on `PATH`; `$MLR_OUT` = `/content/mlr/smoke/<run_id>` (never hashed into the manifest). Failure/timeout → exit 8, immediate 5-layer teardown.
- `[retry]` (optional): `policy = "smart"` (default) | `"always"` (legacy), `fast_fail_window_s` (default 60), `transient_patterns` (extra regexes). `smart` keeps retrying **transient** failures (exit 75/137/143, lost exit code, job missing, NCCL / connection reset / 5xx / Drive FUSE IO, user patterns) up to `max_retries`, swaps to a fresh VM on **hardware faults** (ECC / Xid / CUDA device-side assert / GPU fallen off bus — no in-place retry, no hold, no GPU-type exclusion), and stops a step as soon as the **same Python exception line** repeats on two consecutive attempts (or the same bare `rc` repeats with both attempts `< fast_fail_window_s`). Each failure is recorded under `run_state.json → steps.<id>.failures[]` (signature, exception, transient/hardware reason, duration); a stop records `steps.<id>.fast_fail` + a `step_fast_fail` ledger event.
- `on_step_fail` (optional, default `"teardown"`): Failure lifecycle policy (`"teardown"` | `"hold"`). `"hold"` is strictly opt-in (also overridable via `run --on-step-fail hold --hold-timeout-min 10`) and enters `HOLDING` on deterministic step or VM-smoke failure ONLY when a live `wait-event` listener is watching for `HOLDING`, the GPU is high-scarcity (`H100`/`G4`/`A100`) or `provisioning_s >= hold_min_provision_s`, CU/balance/wall headroom covers `1.5×` hold cost, and `holds_used < 1` (hard limit: 1 hold per run).
- `hold_timeout_min` (optional, default `10`, hard cap `<= 15`), `hold_min_provision_s` (optional, default `300`): Hold timeout window (enforced via `max(dt_mono, dt_iso)` against Windows sleep drift) and provisioning threshold for non-scarce GPUs.
- `on_done` (optional, default `"teardown"` | `"handoff"`) & `handoff_timeout_min` (optional, default `10`, hard cap `<= 15`): Opt-in post-`COLLECTING` live-VM session handoff (also via `run --handoff-window 10m`). Enters dedicated `RunState.HANDOFF_WAIT` (never reverts to `RUNNING`, does not consume `MAX_HOLDS_PER_RUN`) only after verified `DONE` `COLLECTING`, requiring either a live `wait-event` listener (watching `HANDOFF_WAIT`) or a pre-queued `run plan2.toml --reuse-vm-from <run1_key>`, plus `min_account_balance` and `>= 2h` remaining before 23.3h rotation. Supports `release <run_key>` / `ABORT`, and auto-runs full 5-layer `TEARDOWN` on expiry.
- Runtime stall & memory watchdogs (top-level defaults, also overridable per step; zero extra RPCs via 30s `job_progress`):
  - `stall_action` (optional, default `"warn"`): Action when `cpu_stall` hits `stall_timeout_min`: `"warn"` (non-destructive alert + `wait-event` wakeup, **default — never false-kills**), `"hold"` (stop hung step and enter Step B `HOLDING` for in-place hot-patch), or `"kill"` (terminate rc=124 -> smart retry/fail).
  - `stall_timeout_min` (default `15`), `stall_warn_min` (default `10`), `gpu_idle_warn_min` (default `20`, warn-only for chatty/multi-core CPU without GPU), `stall_grace_min` (default `10`, startup prewarm exclusion), `ram_warn_pct` (default `85`, 2 consecutive polls -> `ram_high` warn-only with `pg_rss_mb` + `shm_used_mb`).
  - `cpu_stall` requires ALL THREE on non-`preprocess` GPU steps after startup grace: `gpu_util < 5%`, silent `log_bytes` + `$MLR_PROGRESS_FILE`, and instantaneous 30s-differential `pg_cpu_pct <= 130%` (covers both 0% deadlocks and 100% single-core Python loops while sparing multi-core `ProcessPoolExecutor`). Alerts are written to `run_state.json -> current.alerts[]` (capped at last 50) and `events.jsonl` (`type="step_alert"`).

### Inputs & Steps
- `[[inputs]]`: `alias`, `kind` (`model` | `dataset` | `artifact`), `id`, `revision` (pinned to commit SHA in Stage 0), optional `drive_path`.
- `[[steps]]`:
  - Core: `id`, `kind` (`train` | `eval` | `bench_latency` | `bench_throughput` | `preprocess` | `custom`), `io` (`quiet` | `overlap`), `cmd`, `resumable`, `max_retries`, `timeout_min`, `prefetch`, `inputs`.
  - New lifecycle & scheduling fields:
    - `rerun_on_new_vm` (optional, default `false`): Set `true` for local setup/seed steps (e.g., `seed_ckpt`) so they automatically re-execute after preemption or VM rotation instead of being skipped as `done`.
    - `stop_grace_s` (optional, default `600` for `train`): Cooperative STOP grace window (seconds) before hard kill; should be `>= 1 step duration + checkpoint save time`.
    - `gpu_profile` (optional): Reference a named `[gpu.profiles.<name>]` for this step.
    - `switch_policy` (optional, default `"reuse-if-compatible"`): Segment-boundary switching policy (`"reuse-if-compatible"` | `"cheapest-est"`).
    - `code_paths` (optional, default `[]` = entire repo): Repo-relative file paths/prefixes/globs this step depends on; used by hot-patch Gate 4 to decide whether a completed step is affected by a diff (`--from-step` vs `--allow-mixed-revisions`).
    - `ckpt_glob` (optional, default `*<step_id>*`): Filename glob matching this step's checkpoints under `$MLR_CKPT_DIR` / Drive `ckpt/` for rev0 cleanup on hot-patch (preserved steps' `*_best*` weights are never deleted).
  - Secrets/Env: `env` (non-secret static key/value map; keys matching `TOKEN|SECRET|KEY|PASSWORD` are rejected with exit 8), `env_from_local` (local env var names forwarded ONLY via `colab-operator job launch --env-file <tmpfile>`; redacted as `***` in markers and logs).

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

## Drive Artifact Layout (`gdrive:colab_hub/`)

- `cache/hf/<org>__<name>@<sha12>/` & `cache/datasets/<name>@<sha12>/`: Pinned Stage 0 caches.
- `runs/<task>-<commit12>/`: `run_state.json`, `cu_ledger.jsonl`, `code/code-<commit12>.tar`, `plan.toml`.
- `outputs/<task>-<commit12>/`: `scripts/{plan.toml, commands.sh, code/}`, `logs/<step>.attempt<N>.log`, `results/*.json`, `steps/<step>.json`, `manifest.json`.
- `ckpt/<task>-<commit12>/`: Cross-GPU training checkpoints (restored on new VM for resumable runs).

## Agent Operating Rules

0. **长耗时任务硬纪律（> 10 分钟一律走标准 `plan.toml`）**：
   - **超过 10 分钟的长耗时 CPU/GPU 任务一律走 `colab-ml-runner` 标准 `plan.toml`，严禁手写无心跳后台脚本**（包括裸用 `colab-operator acquire/exec` 或 `nohup` 自拼循环）！任何 >10 分钟的训练、数据构建或评测必须纳入 `plan.toml`，统一享受自动保活心跳、早停掉线检测（连续 2 次 404/401 fast-fail）、断点续跑、CU 熔断与 5 层清场保障。
0b. **远端带宽优先 / 本地代理流量审批红线**：
   - **所有外部大体积数据拉取、数据集构建与批量上传 Drive（单次或累计 `> 100 MB`），默认一律在 Colab 远端完成并直推 Drive，再由计算节点从 Drive 内网拉取**；
   - **严禁在远端遇阻时私自回退到用户本机通过本地代理流量下载/上传大数据**；若确因云端长时间不可用需要借用本地流量，**必须先向用户说明原因与预估流量，获得明确同意后再执行**。
0c. **首次即停诊，严禁带病原样复撞（并发记账与配置缺陷纪律）**：
   - 巡检遇到非抢占型中止（如 `contaminated=true` 触发 `budget_trip`、健康推进中撞 `step.timeout_min`、确定性 QA/门禁失败）时，**第 1 次命中就必须先读 `cu_ledger.jsonl` / `diagnose` 核对 `cu_own_est` vs `account_delta`（并检查 `untracked_vm_burn_warnings`）以定位根因**，修正配置或上报用户后再重拉，**严禁原参重跑第 2/3 轮反复丢失进度**。
   - 多卡并发巡检播报必须同时并列给出单任务归因耗电 `cu_own_est / cu_budget (mode, rate_source)` 与全账号实盘 `account_delta / balance (active_assignments, api_rate)`；发车前确认 `cu_budget >= 1.5 × 预计耗时 × 单卡费率` 且 `step.timeout_min >= 2 × 峰值单步耗时`。
1. **Non-blocking execution**: Always launch `run` and `resume` as background commands (`WaitMsBeforeAsync=500`, with `NotificationTimeoutSeconds`), then end your turn and wait for system notification. Never poll in a loop.
1b. **Event wake-up (`wait-event`)**: when you must react to a mid-run state or runtime health alert without the runner exiting (e.g. opt-in `HOLDING` or `cpu_stall`/`ram_high` warning), launch `colab-ml-runner wait-event <run_key> --until-alert all --json` as a separate background command (`WaitMsBeforeAsync=500`). It is read-only (never holds/stops a GPU), refreshes a listener heartbeat under `~/.colab-ml-runner/listeners/<run_key>/`, and exits within ~2s on `--until` state, `--until-alert` match (`matched_by="alert"`, pass `--after-alert-seq <alert_seq>` to resume watching without losing GPU progress), or terminal state (exit 10 on `--timeout`, exit 5 if `run_state.json` never appears within `--appear-timeout`). Use `--require-change` when re-running a `run_key` whose previous terminal run dir is about to be archived.
1c. **Opt-in `HOLDING` & Commit-Only Hot-Patch (`patch` / `release`)**: the main runner stays alive as the sole VM owner (preserving all 5 teardown layers) and polls serially every 5s for `ABORT`, `RELEASE_REQUEST.json`, `max(dt_mono, dt_iso)` timeout, budget/balance guardrails, and `PATCH_REQUEST.json` (claimed atomically via `os.replace`). NEVER edit files on the VM directly — fix locally on the same `exp/*` branch (fast-forward descendant commit), commit cleanly, and run `colab-ml-runner patch <run_key> --test-cmd "<cmd>" [--smoke-cmd "<cmd>"] [--from-step <id>] --wait 120s --json` (default `--wait 120s` confirms runner acceptance/rejection; re-launch `wait-event <run_key> --until RUNNING,DONE,FAILED,ABORTED --json` as needed, or run `release <run_key>` immediately if unfixable within the window). Enforces 6 reproducibility gates: (1) verified local test + smoke evidence hashed into `code_revisions[]` & diff scan for `strict=False`/`except: pass` requiring `--i-know`; (2) VM + Drive-restore cleanup of failed step outputs, rev0 checkpoints (by `ckpt_glob` & VM-relative age, never touching preserved `*_best*`) & `$MLR_SCRATCH_DIR` + `$MLR_CODE_SHA` cache key; (3) rejects dependency/plan file changes, detects non-editable `site-packages` copies, and records `pip_freeze_sha256` per revision (note: atomic `/content/mlr/code` rebuild does not preserve in-place compiled C/Cython `.so` artifacts); (4) `code_paths` mixed-revision gate (`--from-step` or `--allow-mixed-revisions`); (5) `configs/*.yaml` change gate (`--allow-config-change`); (6) residual process kill + `nvidia-smi` clean GPU check. Expired `HOLDING` runs are reaped early by `sweep` only when the lock expired or owner PID is dead (never while a live runner is applying a patch).
1d. **Opt-in Live-VM Session Handoff / Run Chaining (`--handoff-window` / `--reuse-vm-from`)**: decouples each run's immutable reproducibility ledger (`plan_sha256`, `code.tar`, `manifest.json`, `cu_ledger.jsonl`) from the underlying Colab VM lease so gated workflows (Pilot → inspect `eval.json` → Batch 2A/2B) reuse a warm G4/H100 and its 40 GB inputs / `$MLR_SCRATCH_DIR` caches in seconds. Uses OS-exclusive `O_EXCL` + 3-phase `HANDOFF_CLAIM.json -> HANDOFF_ACK.json -> HANDOFF_ARMED.json` ownership transfer: Run 2 stays unarmed before `ACK` (Ctrl+C never kills Run 1), Run 1 keeps Layer 1/2 stop hooks armed until `ARMED` lands (15s timeout -> auto-teardown), `/content/mlr/ckpt/*` + `/content/mlr/jobs/*` + old `out/<run1_id>` are wiped and GPU verified clean (`nvidia-smi`), `/content/mlr/code` is atomically rebuilt from Run 2's `code.tar`, `/content/mlr/inputs/.mlr_input_meta.json` skips unchanged `(drive_path, revision_sha, bytes)` inputs in 0s (and incrementally re-pulls drifted ones), `env_snapshot`/`requirements_file`/`venv_path`/`--colab-config`/`[requires]`/`[numerics]` mismatches fail fast at 0 CU, `vm_born_at` is inherited end-to-end for the 23.3h rotation clock while Run 2's `cu_budget`/`max_gpu_hours` start fresh, and Run 1 closes with `settlement_mode="handoff_estimated"` without polluting `telemetry.jsonl`.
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
