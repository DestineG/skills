# colab-ml-runner

Top-level ML experiment orchestrator for Google Colab. Coordinates:
- `colab-operator` (VM lifecycle, priority GPU/CPU acquire, detached VM jobs, CU usage)
- `colab-drive-bridge` (Drive cache, rclone transfers, process-group watchers, env snapshots)
- `git` / read-only `gh` (experiment branch guardrails, deterministic `git archive` snapshots)

## Architecture

- **Stage 0 (CPU)**: Archive repo HEAD locally, upload code + `plan.toml` to `runs/<run_key>/`, acquire `prep-<task>` via `colab-operator acquire --priority CPU`, download HF inputs via `hf download --local-dir`, push to `cache/`, stop CPU VM.
- **Stage 1 (GPU)**: Priority GPU acquire -> bootstrap & env unpack -> offline linear step execution (`HF_HUB_OFFLINE=1`) -> quiet/overlap IO control -> atomic step markers -> preemption recovery (re-acquire + resume from shared `ckpt/`, isolate benchmarks by `<task>-<gpu>-<commit12>`) -> `manifest.json` generation & push.
- **Stage 2 (Teardown)**: Guaranteed `try/finally` + signal/`atexit` `colab-operator stop --verify` -> usage settle polling -> append-only `cu_ledger.jsonl` with contamination & budget circuit-breaker.

## Development & Tests

```powershell
Set-Location "D:\Projects\tools\skills\colab-ml-runner"
uv run --project "D:\Projects\tools\skills\colab-ml-runner" pytest -v
```

All tests run 100% offline with mocked subprocess adapters and validate generated artifacts against all 5 JSON Schemas under `schemas/`.
