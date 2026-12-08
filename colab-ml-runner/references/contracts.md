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

## Subprocess Environment Overrides

- `MLR_OPERATOR_PROJECT`: Override path to `colab-operator` project directory.
- `MLR_BRIDGE_PROJECT`: Override path to `colab-drive-bridge` project directory.
- `MLR_STATE_DIR`: Override local state directory (default `~/.colab-ml-runner`).
- `COLAB_OP_PROXY`, `COLAB_OP_AUTH`, `COLAB_CLI_CONFIG`: Forwarded to both `colab-operator` and `colab-drive-bridge`.
