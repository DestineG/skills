# Recipes, Workflows & Recovery Playbooks

## 1. Paid Grant with hardware allowlist & capacity queuing

```json
{
  "allowed_compute": ["colab"],
  "allowed_hardware": {"colab": ["G4", "H100"]},
  "readonly_roots": ["store://data/code", "store://data/datasets/tc_wp_1a"],
  "managed_output_prefix": "store://runs/exp-001",
  "budgets": {"CU": {"max_total": 50, "min_balance": 20}},
  "max_concurrent_devices": 1,
  "max_retries_per_run": 3,
  "allow_reuse": true,
  "allow_extension": true,
  "max_handoff_s": 600,
  "default_acquire_timeout_s": 3600,
  "default_prefer": "speed"
}
```

## 2. Task with `code_root` / `input_roots` and warm handoff

```json
{
  "code_root": "store://data/code/my_repo",
  "input_roots": ["store://data/datasets/tc_wp_1a"],
  "command": ["python3", "../code/my_repo/train.py"],
  "needs": {"preferences": ["G4", "H100"], "ram_gb": 24, "disk_gb": 100},
  "duration_s": 7200,
  "keep_warm_s": 600,
  "input_cache": "auto",
  "acquire_timeout_s": 3600,
  "required_outputs": ["metrics.json", "model.pt"]
}
```

- Single-file code uses `"code": "store://data/code/train.py"` (`../code/train.py`). `code` and `code_root` are mutually exclusive.
- `plan`, `run submit` and workflow edits validate literal `../code/...` paths against sealed files. A missing, inaccessible or empty tree fails preflight. With `code_root` set to `.../my_repo`, include `my_repo` in the command.
- `input_roots` stages `store://data/datasets/tc_wp_1a/<relpath>` at `$ML_INPUT_DIR/tc_wp_1a/<relpath>`.
- Reuse an existing warm device manually: `run submit GRANT @task.json --reuse-device D` (or `--reuse-policy prefer|require`). Cancel warm hold with `lease handoff D --cancel`.

## 3. Multi-node warm-reuse Workflow (`flow.json`)

```json
{
  "train": {
    "code": "store://data/code/train.py",
    "input_roots": ["store://data/datasets/tc_wp_1a"],
    "command": ["python3", "../code/train.py"],
    "needs": {"preferences": ["G4", "H100"], "ram_gb": 24, "disk_gb": 100},
    "duration_s": 10800,
    "keep_warm_s": 600,
    "input_cache": "auto",
    "required_outputs": ["model.pt"]
  },
  "eval": {
    "deps": ["train"],
    "code": "store://data/code/eval.py",
    "input_roots": ["store://data/datasets/tc_wp_1a"],
    "inputs": ["@train/model.pt"],
    "command": ["python3", "../code/eval.py"],
    "needs": {"preferences": ["G4", "H100"], "ram_gb": 24, "disk_gb": 100},
    "duration_s": 1800,
    "keep_warm_s": 0,
    "reuse_policy": "prefer",
    "input_cache": "auto",
    "required_outputs": ["eval.json"]
  }
}
```

```sh
ml-orch-v2 --root PATH --json wf plan GRANT @flow.json
ml-orch-v2 --root PATH --json wf create exp1 GRANT @flow.json --reuse-policy prefer
ml-orch-v2 --root PATH --json wf watch exp1 --interval 20
```

- Patch a pending/failed node: `wf patch exp1 eval @changes.json [--resume | --retry | --skip]`.
- `wf create --reuse-policy` supplies a default for nodes that omit the field. `wf patch exp1 eval --reuse-policy require` changes that node only. Use `--skip` without edits.
- Re-supply `input_roots` or `code_root` in `@changes.json` to refresh a tree snapshot; otherwise sealed refs are preserved.

## 4. Checkpoint resume & artifact fetch

```sh
# Resume from latest (or specific) checkpoint with updated code/command and idempotency key:
ml-orch-v2 --root PATH --json run resume RUN --code store://data/code/train_v2.py --key resume-1 --reuse-policy prefer

# Stream and SHA-256 verify any artifact size:
ml-orch-v2 --root PATH --json run fetch RUN ref:... ./exports/model.pt
```

### Unattended recovery

Use `"auto_resume":"infra"` to recover agent loss or confirmed device failure. Only one consecutive retry without progress is permitted. Deadline recovery requires a checkpoint committed by the expired attempt. Use `"progress"` to also recover a nonzero exit after a new checkpoint with a higher sequence and different SHA-256. The first committed checkpoint establishes progress when there was no input checkpoint. All retries respect `max_retries_per_run` and `allow_auto_resume=false` blocks automatic recovery.

Follow `auto_resumed_to` to the next Run. Waiting, workflow ticks and `reconcile --dispatch-due` can dispatch retries. Manual and automatic recovery share a single successor claim per failed task. Stopping an ancestor cancels its automatic successors. Admission can wait for cleanup or capacity. A warm retry uses the remaining device time only with reuse enabled. Set `reuse_policy="prefer"` to opt in. The default `never` stays in effect on recovery. Keep a failed trainer's healthy device only for a bounded handoff. Use `diagnose` to compare `cache_fast_hits`, `cache_rehash_bytes` and `cache_invalidations`.

For a queued or acquiring Run, add waiting time with `run extend RUN --acquire-timeout-s 600 --key extra-1`. The alias `--acquire-timeout` remains valid. MCP takes `acquire_timeout_s` and `request_key`. Repeating the same key and delta is safe. For a running task, use `run extend RUN 600` or MCP `run_extend` with `seconds`. Both forms require `allow_extension` and bypass blocked MCP watches. If automatic extension fails, inspect the `auto_extend_failed` event for the reason and `remaining_allowance_s`.

## 5. Diagnostics & outage recovery order

1. **After a controller outage**: run `ml-orch-v2 --root PATH --json reconcile` with the same `targets.toml` (never triggers new paid allocations). Add `--dispatch-due` only when authorized to advance queued runs and automatic retries.
2. **Diagnose a slow or failed run**. `diagnose` and `events` read local state. `run logs` may contact storage for an active lease.
   - `ml-orch-v2 --root PATH --json diagnose RUN --min-level WARN --limit 30` → check `phases_ms`, `transfer.goodput_mib_s`, `transfer.cache_hits`, `retries`, and `diagnostic_gap`.
   - `ml-orch-v2 --root PATH --json run logs RUN --tail-bytes 8192` → check training stdout/stderr tail.
   - `ml-orch-v2 --root PATH --json events --run RUN --limit 50` → check lease/billing/release timeline.
3. **Storage layout markers**: task objects are named `ckpt-SEQ` and `out-NAME`; `latest.json` and `terminal.json` are the atomic commit markers.
4. **Guaranteed cleanup**: `run stop RUN` or `lease release D`, then repeat `reconcile` until `device_released: true` and `lease list` is empty.

When a Run has no active task, `diagnose RUN` can still show earlier probes. During acquisition, look at `provider_capacity_state` for per-model failures, `last_subcode` and `cooldown_remaining_s`. Do not submit a second Run to bypass a provider cooldown. A Colab target uses the CLI with `transport = "auto"` or `"cli"`. For Drive, check that `rclone` is installed before treating a failed lookup as a missing object.

If `trainer_started` is false and `exit_code` is null, inspect `failure_phase`. For `download`, verify the input manifest, access and timeouts. For `launch`, verify the command, executable and worker Python environment. A nonzero integer exit from a started trainer is separate evidence.

## 6. Reusing an AutoDL Pro instance and shared data (#32–#34)

1. Configure `compute.pro` using the [AutoDL example](targets-and-backends.md#autodl-container-instance-pro). AutoDL bills in **CNY** automatically. Set an authorized CNY cap and balance floor in the Grant. Omit `billing_unit` from the target.
2. For a fresh Blackwell instance (#32), select a CUDA 12.8+ image supporting `sm_120` and `cuda_v_from = 128` or higher. Use an official data center code such as `beijingDC2` for creation. Find a private image UUID through `POST /api/v1/dev/instance/pro/image/private/list` (#33).
3. For adoption (#34), set `pinned_instance_uuid` and `release_mode = "stop"` on the target, with the existing shape and image. Confirm exclusive use of the machine. A stopped instance receives `power_on` with `payload="gpu"`. For an ambiguous reply, reconcile that lease. Check `diagnose RUN --op autodl` for API timing and errors.
4. On instances with the same shared filesystem, prepare `/autodl-fs/data/v1` once, verify its manifest and keep it read-only. The example below passes the existing path directly. Put only sealed code and managed results on `store://bridge`. A worker-only path cannot be sealed as a controller-local `input_roots` entry.

### Grant for a single pinned target

Replace the illustrative limits with authorized amounts.

```json
{
  "allowed_compute": ["pro"],
  "allowed_hardware": {"pro": ["Pro6000"]},
  "readonly_roots": ["store://bridge/code"],
  "managed_output_prefix": "store://bridge/runs/pro-v1",
  "budgets": {"CNY": {"max_total": 30, "min_balance": 10}},
  "max_concurrent_devices": 1
}
```

### Task for the pinned target

```json
{
  "code_root": "store://bridge/code/repo",
  "command": ["python3", "../code/repo/train.py", "--data", "/autodl-fs/data/v1"],
  "needs": {"preferences": ["Pro6000"]},
  "image_uuid": "blackwell",
  "duration_s": 3600,
  "acquire_timeout_s": 900,
  "required_outputs": ["metrics.json"]
}
```

Run `plan GRANT @task.json` before authorized submission. After completion, fetch the committed output and reconcile until the provider confirms shutdown. A pinned target retains its disk. Future Runs can use the same target with a new device lease.
