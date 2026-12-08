# Colab GPU Catalog, Benchmarks & Switching Cost Reference

> Reference data for `colab-ml-runner` Stage 0 planning, `advise` estimation, and `[requires]` / `[numerics]` compatibility filtering.
> Rates are typical Google Colab Pro+ Compute Unit (CU) burn rates; always run `colab-operator usage --json` during Stage 0 to fetch live account balance and current rates.

---

## 1. Colab GPU Capability Table

| GPU (`gpu_priority` key) | `nvidia_smi_name` (Typical) | Arch / SM | VRAM | BF16 | FP8 | FA3 | Typical Rate (`CU/hr`) | Best Fit |
|---|---|---|---:|:---:|:---:|:---:|---:|---|
| **`H100`** | `NVIDIA H100 80GB HBM3` | Hopper / SM 90 | 80 GB | Yes | Yes | **Yes** | ~15.0–20.0 | Max-speed pretrain, FA3 (`SSSL`) workloads |
| **`G4`** | `NVIDIA RTX PRO 6000 Blackwell` | Blackwell / SM 120 | **96 GB** | Yes | Yes | No | `~12.35` | **Best CU/token for FP8 pretrain** & large micro-batch |
| **`A100`** (40GB) | `NVIDIA A100-SXM4-40GB` | Ampere / SM 80 | 40 GB | Yes | No | No | `~9.59` | Steady 24h BF16 pretrain / SFT / RL workhorse (common Colab Pro+ allocation) |
| **`A100`** (80GB) | `NVIDIA A100-SXM4-80GB` | Ampere / SM 80 | 80 GB | Yes | No | No | `~11.0–13.0` | Large-VRAM BF16 workloads (distinguish 40GB vs 80GB via `nvidia_smi_name`) |
| **`L4`** | `NVIDIA L4` | Ada / SM 89 | 24 GB | Yes | Limited | No | `~2.73` | Standalone long evals (>2h), small models, smoke gates |
| **`T4`** | `Tesla T4` | Turing / SM 75 | 16 GB | **No** (FP32 fallback) | No | No | `~1.17` | Legacy FP16/CPU-adjacent tasks only; **auto-excluded when `bf16 = true`** |

### Numerics Compatibility Matrix (`[numerics]` Lock)

When a training run pins its numerics via `[numerics]` or runtime `MLR_NUMERICS_LOCK`, candidate GPUs are intersected with the compatible hardware set:

| Numerics Lock | Compatible GPU Pool | Notes |
|---|---|---|
| `precision = "fp8"` | `{H100, G4}` | Excludes A100 / L4 / T4. Switching precision mid-run (e.g. BF16 → FP8 during warmdown) should be avoided (`allow_change = "never"` for pretrain). |
| `window_pattern = "SSSL"` (requires FA3) | `{H100}` | On non-FA3 GPUs, `--auto-window` silently falls back to `L`. Never put `H100` in the same pool as `A100`/`G4` with `--auto-window` unlocked, or resuming on H100 will silently change model architecture. |
| `precision = "bf16"` + `window_pattern = "L"` | `{H100, G4, A100-40GB, A100-80GB, L4}` | Broadest cross-GPU portability; `device_batch_size` may adapt per GPU while keeping global batch constant via `grad_accum`. |

---

## 2. Empirical Benchmarks (`nanochat d20`, 561M Params, `seq_len=2048`, 524K tok/step)

Measured during the 73-hour `nanochat-bilingual d20` end-to-end campaign (16 runs, 18,200 pretrain steps):

| GPU (Actual Hardware) | Precision / Micro-Batch | Measured Throughput | Step Time | Rate (`CU/hr`) | Cost / Step | Notes |
|---|---|---:|---:|---:|---:|---|
| **`G4` (RTX PRO 6000 Blackwell, 96GB)** | FP8 / `bs=16` | **`~94.8k tok/s`** (`94,867`) | **`5.53 s`** | `12.35` | **`0.0190 CU`** | ~1.8× faster than A100-40GB due to **FP8 + 2× micro-batch combined**; ~27% cheaper per token. Note: `bf16_mfu` logged as `0.00` (unmeasured under FP8). |
| **`A100-SXM4-40GB`** | BF16 / `bs=8` | **`~53.5k–54k tok/s`** | `9.80 s` | `9.59` | `0.0261 CU` | ~60% BF16 MFU; very stable across full 24h sessions. |
| **`L4` (24GB)** | BF16 | `~12k tok/s` (est.) | `~43 s` | `2.73` | `~0.033 CU` | Unsuitable for `d20` pretrain (slower AND more expensive per token than A100/G4). |
| **`T4` (16GB)** | FP32 fallback (no BF16) | — | — | `1.17` | Unviable | Must be excluded via `[requires] bf16 = true`. |

### Post-Training & Eval Reference (`d20`, 561M)
- **Bilingual SFT (750 steps, 736k conversations)** on `A100-SXM4-40GB`: ~2h55m, `~28.1 CU`.
- **Bilingual GRPO RL (`16×16` rollouts)** on `A100-SXM4-40GB`: ~`204 s/step`; 30 steps took ~1h45m (`~16.8–17.8 CU`).
- **7-Benchmark Bilingual Chat Eval (`-x 150`)** on `L4`: `chat_eval_sft` ~52m (`2.51 CU`); `chat_eval_rl` ~57.7m (`3,463 s`, 96% of 60m timeout; total run `4.23–4.35 CU` including a 32.5m control-loop stall).

---

## 3. Empirical Queue Time Observations (`ACQUIRING`)

Observed across 16 runs (~11.9h cumulative queue time, UTC+8):

| GPU | Observed Off-Peak / Fast | Observed Typical | Observed Peak | Notes |
|---|---|---|---|---|
| **`A100-SXM4-40GB`** | `2m01s – 5m12s` | `19m – 1h18m` | **`3h55m00s`** (night peak) | Run #11 queued 1h17m + 1h00m; Run #13 queued 3h55m. |
| **`G4`** | `7m34s` (d6 gate) | `~45m – 1h30m` | **`2h22m54s`** | Worth waiting up to ~45m for long pretrain runs (saves ~27% CU vs A100), then unlocking A100. |
| **`L4`** | `10m20s – 12m52s` | `25m39s` | `41m14s` | Fast to acquire off-peak, but still adds ~10–25m queue + ~10m cold-start overhead. |
| **`T4`** | `13m27s` | — | — | Only allocated when not excluded. |

> **Operational lesson**: A large fraction of total queue time comes from "fail → teardown → split plan → re-queue" churn. Always run a structurally consistent Gate and keep compatible short steps on the same VM.

---

## 4. GPU Switching Cost Formula & Short-Eval Iron Rule

When deciding at a segment boundary whether to stay on the current GPU or switch to a cheaper GPU (`switch_policy = "cheapest-est"` vs `"reuse-if-compatible"`):

$$\text{Cost}_{\text{stay}} = T_{\text{cur}} \times R_{\text{cur}}$$

$$\text{Cost}_{\text{switch}} = T_{\text{target}} \times R_{\text{target}} + C_{\text{cold\_start}} + Q_{P50} \times V_{\text{wall\_time}}$$

Where:
- $T_{\text{cur}}, T_{\text{target}}$: estimated step duration (hours) on current vs. target GPU.
- $R_{\text{cur}}, R_{\text{target}}$: GPU burn rates (`CU/hr`).
- $C_{\text{cold\_start}}$: teardown + provision + env restore + dataset/ckpt pull overhead (~8–10 minutes of GPU/wall time).
- $Q_{P50}$: median queue time for the target GPU.
- $V_{\text{wall\_time}}$: user's valuation of wall-clock time (CU-equivalent per hour).

### Real-World Counterexample (Why Switching to L4 for Short Evals Loses)
In `nanochat-bilingual` Run #15 → Run #16, tearing down `A100-SXM4-40GB` after RL and re-acquiring `L4` for `chat_eval_rl` cost **~4.35 CU** and **~2h wall clock** (10m queue + cold start + 32.5m control stall + 58m L4 eval). Because LLM inference evaluation is memory-bandwidth bound, staying on `A100` (~3–5× faster than L4) would have finished in **~12–20 minutes** for only **~2–3 CU**.

### Iron Rule
- **Short evals (`< 1h`)**: Default to `switch_policy = "reuse-if-compatible"` — stay on the current GPU if compatible; **do NOT blindly switch to L4**.
- **Long standalone phases (`> 2h`)**: Switch GPUs at segment boundaries only when the rate × duration savings clearly exceed cold-start (~10m) and P50 queue overhead.
