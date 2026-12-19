# colab-ml-runner Contracts

## Drive Layout (`gdrive:colab_hub/`)

- `cache/hf/<org>__<name>@<rev12>/`: Flattened HF model downloads (`hf download --local-dir`, no symlinks).
- `cache/datasets/<name>@<rev12>/`: Cached datasets.
- `snapshots/<env>/`: Packed `.tar.zst` virtualenvs with SHA256 `meta.json`.
- `runs/<task>-<commit12>/`:
  - `run_state.json` (mirrored from local orchestrator)
  - `cu_ledger.jsonl` (append-only CU accounting)
  - `code/code-<commit12>.tar`
  - `plan.toml`
- `outputs/<task>-<commit12>/`:
  - `scripts/{plan.toml, commands.sh}`
  - `logs/<step_id>.attempt<N>.log`
  - `results/*.json`
  - `steps/<step_id>.json` (atomic step markers)
  - `manifest.json` (SHA256 over all files except `manifest.json` itself)
- `ckpt/<task>-<commit12>/`: Shared checkpoints across GPU attempts for resumable training steps.

## JSON Schemas (`schemas/`)

1. `plan.schema.json`
2. `run_state.schema.json`
3. `step_marker.schema.json`
4. `manifest.schema.json`
5. `cu_ledger.schema.json`

## Local Runtime IPC Files (`~/.colab-ml-runner/runs/<run_key>/`)

- `BUDGET_OVERRIDE.json`: Atomic runtime override written by `colab-ml-runner extend` and claimed by the runner on the 30s tick (updates `cu_budget`, `max_gpu_hours`, `step.timeout_min` without mutating `plan.toml` or `plan_sha256`).
- `HANDOFF_OVERRIDE.json`: Atomic runtime override written/removed by `colab-ml-runner set-handoff [--window 10m | --cancel]` and evaluated at the `COLLECTING -> TEARDOWN` decision point.
- `ABORT` / `SKIP_STEP` / `RELEASE_REQUEST.json` / `PATCH_REQUEST.json` / `HANDOFF_CLAIM.json` / `HANDOFF_ACK.json` / `HANDOFF_ARMED.json`: Cooperative lifecycle and handoff IPC files.

## Subprocess Environment Overrides

- `MLR_OPERATOR_PROJECT`: Override path to `colab-operator` project directory.
- `MLR_BRIDGE_PROJECT`: Override path to `colab-drive-bridge` project directory.
- `MLR_STATE_DIR`: Override local state directory (default `~/.colab-ml-runner`).
- `COLAB_OP_PROXY`, `COLAB_OP_AUTH`, `COLAB_CLI_CONFIG`: Forwarded to both `colab-operator` and `colab-drive-bridge`.
- `COLAB_MLR_ACCOUNT_ID`: Isolate sibling discovery & acquire `--sibling-config` pools when running multiple distinct Google accounts on one host.
- `COLAB_MLR_MIN_BALANCE`: Global account CU safety floor (default `50.0`).
- `COLAB_MLR_SIBLING_RECHECK`, `COLAB_MLR_ACCOUNT_LOCK`, `COLAB_MLR_ACCOUNT_LOCK_TIMEOUT`: Optional overrides unconditionally forwarded to `colab-operator acquire` (`--sibling-recheck`, `--account-lock`, `--account-lock-timeout`), even when siblings are configured via operator environment variables.
- `COLAB_MLR_STOP_TIMEOUT_S`: Optional override to raise `colab-operator stop` outer subprocess timeout (default `240s`, enforced floor `>= 240s` + retry budget, accepts duration strings such as `300s` or `5m`).
