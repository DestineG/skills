# Lifecycle Controls: Event Wake-Up, 6-Gate Hot-Patch, 3-Phase Handoff & 5-Layer Teardown

## 1. Event Wake-Up (`wait-event`)

When you must react to a mid-run state or runtime health alert without the runner exiting (e.g., opt-in `HOLDING`, `HANDOFF_WAIT`, or `cpu_stall`/`ram_high` warning), launch `colab-ml-runner wait-event <run_key> --until-alert all --json` as a separate background command (`WaitMsBeforeAsync=500`).
- Read-only (never holds or stops a GPU); refreshes a listener heartbeat under `~/.colab-ml-runner/listeners/<run_key>/`.
- Exits within ~2s on `--until` state (`DEFAULT_UNTIL`: `HOLDING,HANDOFF_WAIT,AWAITING_DECISION,DONE,FAILED,ABORTED`), `--until-alert` match (`matched_by="alert"`, pass `--after-alert-seq <alert_seq>` to resume watching without losing GPU progress), or terminal state.
- Exits `10` on `--timeout`; exits `5` if `run_state.json` never appears within `--appear-timeout`.
- Use `--require-change` when re-running a `run_key` whose previous terminal run dir is about to be archived.

---

## 2. Opt-In `HOLDING` & 6-Gate Commit-Only Hot-Patch (`patch` / `release`)

`on_step_fail = "hold"` (default `"teardown"`; overridable via `run --on-step-fail hold --hold-timeout-min 10`) enters `RunState.HOLDING` on deterministic step or VM-smoke failure **ONLY** when:
1. A live `wait-event` listener is watching for `HOLDING`;
2. The GPU is high-scarcity (`H100`/`G4`/`A100`) or `provisioning_s >= hold_min_provision_s` (default `300s`);
3. CU/balance/wall headroom covers `1.5×` hold cost (`hold_timeout_min <= 15m` hard cap);
4. `holds_used < 1` (hard limit: 1 hold per run).

### Architecture A' Execution Model
- The main runner stays alive as the **sole VM owner** (preserving all 5 teardown layers) and polls serially every 5s for `ABORT`, `RELEASE_REQUEST.json`, `max(dt_mono, dt_iso)` timeout (immune to Windows sleep drift), budget/balance guardrails, and `PATCH_REQUEST.json` (claimed atomically via `os.replace`).
- **NEVER edit files on the VM directly** — fix locally on the same `exp/*` branch (fast-forward descendant commit), commit cleanly, and run:
  ```powershell
  uv run --project D:\Projects\tools\skills\colab-ml-runner colab-ml-runner patch <run_key> --test-cmd "<cmd>" [--smoke-cmd "<cmd>"] [--from-step <id>] --wait 120s --json
  ```
- Default `--wait 120s` confirms runner acceptance/rejection; re-launch `wait-event <run_key> --until RUNNING,DONE,FAILED,ABORTED --json` as needed, or run `release <run_key>` immediately if unfixable within the window.

### 6 Reproducibility Gates
1. **Gate 1 (Local Verification & Anti-Relaxation)**: Verified local test + smoke evidence hashed into `code_revisions[]`; scans added diff lines for `strict=False`, `allow_missing=True`, `ignore_mismatched_sizes=True`, `except: pass`, `pytest.mark.skip` (requiring explicit `--i-know`).
2. **Gate 2 (Artifact & Checkpoint Hygiene)**: VM + Drive-restore cleanup of failed step outputs, rev0 checkpoints (by `ckpt_glob` & VM-relative age, never touching preserved `*_best*`), and `$MLR_SCRATCH_DIR` + `$MLR_CODE_SHA` cache key hygiene.
3. **Gate 3 (Environment Immutability)**: Rejects dependency/packaging (`pyproject.toml`, `uv.lock`, `requirements*`, etc.) and `plan.toml` file changes, detects non-editable `site-packages` copies, and records `pip_freeze_sha256` per revision *(note: atomic `/content/mlr/code` rebuild does not preserve in-place compiled C/Cython `.so` artifacts)*.
4. **Gate 4 (Mixed-Revision `code_paths` Gate)**: Checks whether completed steps' `code_paths` overlap the patch diff (requires `--from-step <id>` or `--allow-mixed-revisions`).
5. **Gate 5 (Config Change Gate)**: Flags `configs/*.yaml` (and `config`/`conf` `.yml`/`.json`/`.toml`/`.ini`/`.cfg`) changes unless `--allow-config-change` is passed.
6. **Gate 6 (Clean GPU Verification)**: Kills residual processes and verifies clean GPU state via `nvidia-smi`.

Expired `HOLDING` runs are reaped early by `sweep` only when the lock expired or owner PID is dead (never while a live runner is actively applying a patch).

---

## 3. Opt-In 3-Phase Live-VM Session Handoff (`--handoff-window` / `set-handoff` / `--reuse-vm-from`)

Decouples each run's immutable reproducibility ledger (`plan_sha256`, `code.tar`, `manifest.json`, `cu_ledger.jsonl`) from the underlying Colab VM lease so gated workflows (Pilot → inspect `eval.json` → Batch 2A/2B) reuse a warm G4/H100 and its 40 GB inputs / `$MLR_SCRATCH_DIR` caches in seconds.

### Entry & Runtime Toggle
- **Launch-time opt-in**: `on_done = "handoff"` + `handoff_timeout_min` (cap `<= 15m`) or `run plan1.toml --handoff-window 10m --json` (requires live `wait-event` listener or pre-queued `HANDOFF_CLAIM.json`).
- **Mid-run toggle (`set-handoff`)**: `colab-ml-runner set-handoff <run_key> --window 10m --json` atomically writes `<run_dir>/HANDOFF_OVERRIDE.json` (cap `<= 15m`) so a running `on_done="teardown"` run switches into interactive `HANDOFF_WAIT` at `COLLECTING -> TEARDOWN`. Revoke anytime with `set-handoff <run_key> --cancel --json` (removes/cancels the override; also terminates an active `HANDOFF_WAIT` cleanly).
- **Eligibility guardrails**: Entered **ONLY** after verified `DONE` `COLLECTING` (`RunState.HANDOFF_WAIT` never reverts to `RUNNING` and does not consume `MAX_HOLDS_PER_RUN`), requiring `min_account_balance` headroom, `account_delta_cap` headroom, `cu_budget`/`max_gpu_hours` headroom, and **`>= 2.0h`** remaining before the 23.3h rotation clock. Supports `release <run_key>` / `ABORT`, and auto-runs full 5-layer `TEARDOWN` on expiry.

### 3-Phase Atomic Ownership Transfer (`O_EXCL CLAIM -> ACK -> ARMED`)
1. **Phase 1 (`HANDOFF_CLAIM.json`)**: Run 2 (`run plan2.toml --reuse-vm-from <run1_key>`) validates 0-CU compatibility (`env_snapshot`, `requirements_file` + SHA256, `venv_path`, `--colab-config`, `[requires]`, `[numerics]`, `high_mem`) and creates `HANDOFF_CLAIM.json` via OS-exclusive `O_EXCL`. Run 2 stays unarmed before `ACK` (Ctrl+C never kills Run 1).
2. **Phase 2 (`HANDOFF_ACK.json`)**: Run 1 verifies claimant liveness/config, wipes `/content/mlr/ckpt/*`, `/content/mlr/jobs/*`, and old `out/<run1_id>`, verifies GPU clean via `nvidia-smi`, and writes `HANDOFF_ACK.json`.
3. **Phase 3 (`HANDOFF_ARMED.json`)**: Run 2 arms its Layer 1/2 stop hooks first, then writes `HANDOFF_ARMED.json`. Run 1 keeps its Layer 1/2 stop hooks armed until `ARMED` lands (15s timeout → auto-teardown).
4. **Zero-contamination rebuild & accounting**: `/content/mlr/code` is atomically rebuilt from Run 2's SHA256-verified `code.tar`; `/content/mlr/inputs/.mlr_input_meta.json` skips unchanged `(drive_path, revision_sha, bytes)` inputs in 0s (and incrementally re-pulls drifted ones); `vm_born_at` is inherited end-to-end for the 23.3h rotation clock while Run 2's `cu_budget`/`max_gpu_hours` start fresh; Run 1 closes with `settlement_mode="handoff_estimated"` without polluting `telemetry.jsonl`.

---

## 4. Cooperative `skip-step`, 23.3h Proactive Rotation & 5-Layer GPU Teardown

- **`skip-step`**: Writes `SKIP_STEP` sentinel → triggers `$MLR_STOP_FILE` → Exit `75` atomic save → marks step `done` and proceeds to the next step **on the same VM** without teardown/re-queue.
- **Proactive 23.3h Session Rotation**: Colab Pro+ enforces a hard 24h preemption limit. At **23.3h** of VM uptime (`vm_born_at`), the runner proactively triggers cooperative STOP (`stop_grace_s`) → atomic checkpoint save & Drive sync → clean VM rotation.
- **5-Layer GPU Teardown Guarantee**:
  - **Layer 1**: `try/finally` around all GPU-holding stages calls `colab-operator stop --verify`.
  - **Layer 2**: `SIGINT`, `SIGBREAK` (Windows), and `atexit` emergency stop handlers (unregistered only after teardown succeeds).
  - **Layer 3**: Background lock heartbeat (60s) + `sweep` / `teardown --orphans` stops `mlr-*`/`prep-*` sessions whose lock heartbeat is >10 min old while sparing active runs.
  - **Layer 4**: `max_gpu_hours` wall-clock cap + 23.3h rotation + CU budget circuit-breaker (95% soft STOP + grace, 100% immediate `COLLECTING -> TEARDOWN -> ABORTED`).
  - **Layer 5**: Manual / idempotent recovery (`abort <run_key>` cooperative sentinel / `--force`, `teardown <run_key>`, and `resume <run_key>` completing pending `TEARDOWN`, with Colab idle reclaim as final cloud backstop).
  - **Known blind spot**: If the local Windows host sleeps or loses power, Layers 1–4 cannot fire; rely on Colab's idle reclaim (Layer 5) and run `colab-ml-runner sweep` on wake.
