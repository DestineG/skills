# GPU 吞吐与数据管线自检清单（Pre-Flight Throughput & IO Audit）

在编写/审阅训练代码、`validate` 及正式大跑前的 1–2 epoch 冒烟阶段，Agent **必须**逐项核对以下防呆项，避免在大卡上出现“高单价低利用率”：

## 1. 数据读取、并发拉取与缓存构建铁律（按需选型，实测验收）

- **PROVISIONING 并发拉取（Runner 层通用提速）**：多 `[[inputs]]` 计划默认启用受控并发拉取（`max_parallel_inputs = 3` + `pull_workers = 8`），以 VM 端独立后台进程（`pull --background --tag prov-<alias>`）并发从 Drive 内网拉取并按体积 LPT 大文件优先调度，避免多流在 Colab 单 Jupyter kernel 排队串行或触发 `colab exec` 超时；首次调高 `pull_workers`（如 `8 -> 12`）前，先在 CPU VM 跑一次 `~0.1 CU` 吞吐探针确认多流带宽上限。
- **缓存命中顺序与并行构建（杜绝假未命中与 HDF5 锁串行）**：
  - 尽量避免在 `DataLoader` worker `__getitem__` 中对压缩 HDF5/Parquet 做高频随机小块解压或重复的 `df.iloc`/字符串时间解析；
  - **`READY` 先检后建**：永远**先遍历全部候选目录查找已有 `READY` 标记并校验 `.bin` 精确字节数**，命中即直接复用；仅当所有候选目录均未命中时，才按剩余空间选址新建（重建前先 `unlink` 旧 `READY`；严禁先估空间跳过已有缓存导致重复重建）；
  - **`ProcessPoolExecutor` 分块构建**：解包 HDF5/压缩源时严禁用 `ThreadPoolExecutor`（会撞 `libhdf5` 全局锁退化为单核）；改用 `ProcessPoolExecutor` 按小块（如 `~256` 行）流式读取以控内存峰值，fork 前父进程不持任何 `h5py` 句柄，worker 函数置于轻量独立模块（仅 `import numpy/h5py/hdf5plugin`，**严禁顶层 `import torch`/模型代码**，并尽量跨模态复用进程池）且直接写 `np.memmap(mode="r+")`；**严禁在每个 worker 内调用全文件 `mm.flush()`**（避免对 20+ GB 文件触发多次全量 `msync` 风暴），统一由父进程在 `os.replace` 前做 1 次 `os.fsync`；
  - **分级落盘、跳过单次读与实测埋点**：大体积临时缓存默认落入 `$MLR_SCRATCH_DIR`（`/content` 网络持久盘实测写速约 `150–500 MB/s`，改造前先用 `dd ... oflag=direct` 实测写速）；仅在主机 RAM 充裕时将热模态放入 `/dev/shm` 且**硬上限 `<= 40% RAM`**（参考 `$MLR_SHM_FREE_MB`，防止与 DataLoader 抢内存 OOM）；只在最终评测读一遍的 `test_ds` **跳过缓存**；严禁在确认零下游消费者前删除原始 HDF5；每个模态打印 `cache_hit/build`、读入/写出字节数与耗时秒数；
  - 无论选用哪种本地临时缓存，**严禁落入 `$MLR_OUT` 或 `$MLR_CKPT_DIR`**（避免被哈希或误传 Drive）。
- **中期标准（Stage 3 / 预计冷启 `>= 5` 台 VM 的高频复用新数据集）**：数据生产源头直接产出训练原生 **`Flat FP16` + byte-shuffle + 64 MB `zstd` 分块**（配 Parquet 索引与内容哈希 `manifest.json`，不依赖路径/mtime），拉取时按块并发流式解码直落 `$MLR_SCRATCH_DIR`（支持断点续传、将建缓存耗时压至 `0` 并缩小 Drive 传输体积）；HDF5 退居冷备主档，不进入训练关键路径。
- Worker 尽量只传最小原生精度切片（如 `fp16`）减少 PCIe H2D 带宽，可并行化的插值/增强按需迁到 GPU batch 侧执行。

## 2. DataLoader 与计算同步（消灭等待气泡）

- 使用 `num_workers > 0`（参考 `$MLR_CPU_COUNT`）时默认开启 `persistent_workers=True`、`prefetch_factor >= 2`、`pin_memory=True`、`non_blocking=True`；
- 严禁在 `forward()` 或每步训练循环内频繁调用 `.item()` / `.cpu()` 触发隐式 `cudaStreamSynchronize`；CUDA 下优先 `AdamW(..., fused=True)` 及 `_foreach` 融合 EMA 更新。

## 3. 显存匹配、防单核 CPU 静默卡死与多步权重保护（0-CU 前置防呆）

- **充分统计量优先 & 禁止像素级单核循环（`eval`/后处理红线）**：
  - 凡涉及 `> 10^6` 元素（如 `(2552, 200, 200)`）的评测/Bootstrap，**必须先逐样本/逐 batch 算出充分统计量**（如每样本每阈值/半径的 FSS 分子分母、累计误差），Bootstrap **严禁**在像素层堆叠或循环内调用单核 `scipy`/`sklearn`（复杂度必须锁死在 `O(B × N_samples)`）；
  - 严禁把全量 3D/4D 大张量整块转为 `float64` 拷贝（二值掩码用 `uint8`、概率用 `float32`，仅在单 batch/单切片转 `float64`）；单遍 `DataLoader` 禁开 `persistent_workers`，跨阶段显式 `del` + `gc.collect()`。
- **强制阶段日志与本地尺度外推冒烟（2 min / 0 CU 拦截雷区）**：
  - 任何耗时 `> 30s` 的训练/评测阶段必须 `flush=True` 打印带耗时与 RSS 的阶段日志（如 `[PHASE_X] elapsed_s=82.8 rss_gb=6.50`），长循环建议原子写入 `$MLR_PROGRESS_FILE`（位于 `<job_dir>/progress.json`，不污染 `$MLR_OUT` manifest）；
  - 新增或修改 `eval`/后处理脚本时，必须在 `[smoke].local_cmd` 跑 `--limit 128`（或真实分辨率合成栈）并**按线性外推全量耗时与峰值 RSS 断言**，超预算直接在本地 0 CU 拦停。
- 冒烟后立即检查 `colab-ml-runner diagnose <run_key> --json` 中的 `gpu_utilization`（`gpu_util_p50`、`gpu_util_p90`、`vram_peak_mb`）：若训练步 `>=180s` 触发 `low_gpu_util`（`p50 < 50%`）或显存 `<18 GB` 却占用了 `G4/A100/H100`，先修数据管线或切至 `L4/A100` 再发长跑；
- 多步串联 plan（`len(steps) > 1`）显式设置 `ckpt_watch_mode = "copy"`（避免默认 `"mirror"` 在跨步抢占换机后反向删除 Drive 早期权重）。
- 纯 CPU 步（如 LightGBM / 预处理）若耗时 `>= 3 min`，尽量移出高单价 GPU plan（或置于 Stage 0 / 本地 CPU），避免触发 `gpu_unused_on_gpu_vm` 烧卡。
