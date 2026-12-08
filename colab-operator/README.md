# colab-operator

Windows-enhanced Colab VM lifecycle and remote background-job operator wrapping `google-colab-cli` (`colab`).

## Features

- **Isolated Subprocess Environment**: Injects `HTTP_PROXY`/`HTTPS_PROXY` only into `colab` child processes (never mutating parent `os.environ`), always preserves `NO_PROXY=localhost,127.0.0.1,::1`, enforces UTF-8 encoding, strips `VIRTUAL_ENV`, and locates `colab.exe` independently of any active Python venv.
- **Structured Error Classification & Exit Codes**: Maps `colab` stderr/stdout into unified JSON results and exit codes (`0=OK`, `3=AUTH`, `4=UNAVAILABLE`, `5=NOT_FOUND`, `6=TRANSIENT`, `8=GUARDRAIL`, `10=WAIT_TIMEOUT`, etc.).
- **Priority GPU & CPU Acquisition**: `acquire -s NAME --priority H100,G4,A100` (or `--priority CPU`) validates accelerator names against an explicit whitelist, verifies actual hardware via `nvidia-smi` (stopping and retrying on silent fallback), enforces optional `--max-rate`, aborts immediately on `AUTH` errors, cleans up created sessions on `--max-wait` timeout, and writes atomic JSON snapshots to `--status-file`.
- **Idempotent Stop & Orphan Sweep**: `stop -s NAME --verify` confirms session removal; `stop --orphans --prefix mlr- --exclude ...` cleans up stale managed sessions safely.
- **Detached VM Background Jobs**: `job launch`, `job progress` (clamped `<= 60s`), `job wait` (exits `5` on preemption), and `job kill` (touches `STOP`, waits grace period, then signals `-PGID`). Prefer `--env-file <path>` for passing secrets (so values never appear on the command line); `--env-file` and `--env` entries are merged into a `chmod 600` file on the VM and never written to `run.sh` or logs.

## Quick Start

```powershell
# Check environment & auth
uv run --project "D:\Projects\tools\skills\colab-operator" colab-operator doctor --json

# Check compute-unit balance & burn rate
uv run --project "D:\Projects\tools\skills\colab-operator" colab-operator usage --json

# List active sessions
uv run --project "D:\Projects\tools\skills\colab-operator" colab-operator sessions --json

# Acquire GPU by priority
uv run --project "D:\Projects\tools\skills\colab-operator" colab-operator acquire -s mlr-exp-a1 --priority H100,G4,A100 --max-wait 4h --poll 120s --json

# Stop with verification
uv run --project "D:\Projects\tools\skills\colab-operator" colab-operator stop -s mlr-exp-a1 --verify --json
```

## Configuration

Precedence: CLI flags > environment variables (`COLAB_OP_PROXY`, `COLAB_BIN`, `COLAB_CLI_CONFIG`, `COLAB_OP_AUTH`) > `%USERPROFILE%\.config\colab-operator\config.toml`.

Example `config.toml`:
```toml
proxy = "http://127.0.0.1:7897"
auth = "oauth2"
```

## Running Tests

All tests are 100% offline using mocked subprocess calls and real CLI output fixtures:

```powershell
uv run --project "D:\Projects\tools\skills\colab-operator" pytest -v
```
