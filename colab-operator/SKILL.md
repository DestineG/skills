---
name: colab-operator
description: Windows-enhanced Colab VM lifecycle and remote job operator wrapping google-colab-cli (takes precedence over colab-cli's built-in colab-operator skill). Use when provisioning priority GPU/CPU Colab VMs (H100/G4/A100/L4/T4/CPU), checking compute-unit usage, running detached background jobs with non-blocking progress, handling Windows proxy/OAuth refresh stability, or recovering/stopping Colab sessions.
---

# Skill: Colab Operator (Windows-Enhanced)

> **Precedence Notice**: This local skill is the **Windows-enhanced** `colab-operator` skill and **takes precedence over `google-colab-cli`'s built-in `colab-operator` skill** (`colab skill`). Always prefer `colab-operator` CLI commands over raw `colab` calls for VM provisioning, CU usage, stopping/orphan cleanup, and long-running jobs.

## Invocation (Windows PowerShell 5.1)

Run all commands via `uv run --project` (never install `google-colab-cli` inside a skill venv; `colab-operator` resolves `colab.exe` independently of `VIRTUAL_ENV`):

```powershell
uv run --project "<SKILL_DIR>" colab-operator <command> [options] --json
```

**PowerShell 5.1 rules**:
- Never use `&&` or `||` — use `;` and check `$LASTEXITCODE`.
- Set environment variables with `$env:VAR = "value"` (e.g., optional proxy `$env:COLAB_OP_PROXY = "http://127.0.0.1:<port>"`).
- Proxy env vars injected via `--proxy` or `COLAB_OP_PROXY` apply **only to the `colab` child process**, with `NO_PROXY=localhost,127.0.0.1,::1` always guaranteed.

## Configuration Precedence

`CLI flags` > `Environment variables` > `%USERPROFILE%\.config\colab-operator\config.toml`

| Setting | CLI Flag | Env Var | Purpose |
|---|---|---|---|
| Proxy | `--proxy` | `COLAB_OP_PROXY` | HTTP/HTTPS proxy for OAuth token refresh & Colab API |
| Binary | `--colab-bin` | `COLAB_BIN` | Override `colab` path (default: `%USERPROFILE%\.local\bin\colab.exe` -> system PATH) |
| State file | `--colab-config` | `COLAB_CLI_CONFIG` | Isolate parallel agent session state (`colab --config`) |
| Auth mode | `--auth` | `COLAB_OP_AUTH` | `oauth2` or `adc` |
| Sibling configs | `--sibling-config` (repeatable) | `COLAB_OPERATOR_SIBLING_CONFIGS` (`;` on Windows / `:` on POSIX) | Sibling `colab --config` JSON paths sharing the same account |
| Sibling config dir | `--sibling-config-dir` | `COLAB_OPERATOR_SIBLING_CONFIG_DIR` | Directory of sibling `colab --config` JSON files (excludes own config & `settings.json`) |
| Account lock | `--account-lock` | `COLAB_OPERATOR_ACCOUNT_LOCK` | Optional OS advisory file lock serializing only `colab new` (never held across `--poll` sleep) |
| Account lock timeout | `--account-lock-timeout` | `COLAB_OPERATOR_ACCOUNT_LOCK_TIMEOUT` | Max wait duration for `--account-lock` (e.g. `10m`, `690s`; default `690s`; bounded by remaining `--max-wait`) |

## Critical Rules & Gotchas

1. **Long-Running Task Hard Rule (> 10 min → `colab-ml-runner` ONLY)**:
   - **超过 10 分钟的长耗时 CPU/GPU 任务一律走 `colab-ml-runner` 标准 `plan.toml`，严禁手写无心跳后台脚本！**
   - Raw `colab-operator` `acquire` + `job launch` is ONLY for short (< 10 min) probes, Stage 0 quick checks, or interactive diagnostics. Long training/data-building jobs (> 10 min) MUST use `colab-ml-runner` so they get unified lock heartbeats, automatic preemption recovery, checkpoint sync, CU circuit-breaking, and 5-layer teardown.
2. **`--timeout` Semantics (Idle Output Timeout, NOT Total Duration)**:
   - `colab exec --timeout N` fails when **no output is produced for N seconds** (default is only `30s`), NOT after N seconds of total runtime.
   - Even after a client timeout, the remote process keeps running — retrying blindly creates duplicate processes.
   - **Rule**: Always pass `--timeout` explicitly for short `exec` calls, and **always run long tasks via `job launch` + `job progress`/`job wait`**.
3. **Forbidden Interactive Commands (Never Run from an Agent)**:
   - `colab repl` (blocks waiting for TTY unless piped)
   - `colab auth` (requires interactive human terminal)
   - `colab drivemount` (requires interactive OAuth + FUSE is forbidden for `.venv`/checkpoints; use `colab-drive-bridge` + `rclone` instead)
   - `colab ssh` without `-- <CMD>` (allocates/hangs an interactive shell)
4. **Virtualenv `PATH` Rule on the VM**:
   - Each `colab exec` or IPython `!` runs in a fresh shell. **Never** rely on `source /content/.venv/bin/activate`.
   - Always pass `--venv /content/.venv` to `job launch` (which prepends `/content/.venv/bin` to `PATH` and exports `MLR_VENV_PYTHON=/content/.venv/bin/python`) or invoke `/content/.venv/bin/python` directly.
5. **Secrets Hygiene**:
   - **Never** pass secrets (such as `HF_TOKEN`) via `colab exec --env` or `colab-operator exec --env`: `colab-cli` inlines `--env` values into Python code, which is recorded in `~/.config/colab-cli/history/*.jsonl` and IPython `In[]` history.
   - **Preferred**: pass secrets via `colab-operator job launch --env-file <path>` (a local file containing `KEY=VALUE` or `export KEY=VALUE` lines, ignoring blank lines and `#` comments) so secret values never appear on the local command line or process list. Non-secret overrides can still be passed via `--env KEY=VALUE` (merged on top of `--env-file`). `colab-operator` writes a local temporary file, uploads it via `colab upload` (contents API, which logs only the path), moves it to `<job_dir>/env` with `chmod 600`, deletes the local temp file in `finally`, and sources it silently inside `run.sh`.
   - `run.sh` also exports `MLR_JOB_DIR` and `MLR_STOP_FILE="$JOB_DIR/STOP"` so user scripts can poll `$MLR_STOP_FILE` and exit `75` cleanly on `job kill`.
6. **Always Release Idle VMs & Fail-Closed Status Cleanup**:
   - Idle Colab VMs burn compute units. Always call `stop -s NAME --verify` when finished, and use `stop --orphans --prefix mlr-` during preflight/recovery.
   - `acquire` retains cleanup ownership of any newly created VM until the final `--status-file` is durably written (`flush` + `fsync` + atomic `os.replace`). If writing the final status file fails (e.g. Windows `PermissionError`), `acquire` automatically stops the newly created VM before raising; if `stop --verify` cannot verify removal, `acquire` retains ownership and fails closed with `cleanup_unverified=true` and `surviving_endpoints` (`retryable=false`) so no billable VM leaks silently.
7. **Concurrent Same-Account Acquisition (`--sibling-config`)**:
   - When multiple processes acquire VMs under the same Google account with separate `--colab-config` files, pass active sibling config paths via repeatable `--sibling-config <path>` (or `--sibling-config-dir <dir>` / `COLAB_OPERATOR_SIBLING_CONFIGS`).
   - On `TRANSIENT` (e.g. HTTP 503/timeout) during `colab new`, `acquire` reads active endpoints from sibling configs (ignoring missing/corrupt/unreadable files and excluding its own config), subtracts known sibling `[?] <endpoint>` entries and their active assignments, and waits `--sibling-recheck` (default `3s`, `0s` disables) once if an unexplained assignment appears so a sibling racing to write its config file is recognized.
   - True unknown orphans `[?] <endpoint>` still abort immediately with `ORPHAN_SUSPECTED` (`retryable=false`, exit `6`), and sibling VMs are never stopped. Optionally pass `--account-lock <path>` (with optional `--account-lock-timeout <duration>` / `COLAB_OPERATOR_ACCOUNT_LOCK_TIMEOUT`, default `690s`) to serialize only the `colab new` critical section.

## Authentication & Recovery

### Authentication (`oauth2` / `adc`)
- Verify health first:
  ```powershell
  uv run --project "<SKILL_DIR>" colab-operator doctor --json
  ```
- **ADC (recommended for headless/agent use)** — requires all 4 scopes:
  ```powershell
  gcloud auth application-default login --scopes=openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory
  ```
- **OAuth2**: If `AUTH` (exit code `3`: `401`, `403`, `invalid_grant`, `unauthorized_client`) occurs, **do not retry** — re-authenticate interactively or check proxy connectivity to `oauth2.googleapis.com`.

### Recovery
- **`NOT_FOUND` (exit code `5`: `404` / `Session not found`)**: The Colab backend reclaimed or preempted the VM. Call `stop -s <name> --verify` (idempotent) to clean local state, then re-acquire with `acquire`.
- **Wedged kernel**: Run `colab restart-kernel -s <name>` to reset the kernel without releasing the VM, or `stop -s <name> --verify` and re-acquire.
- **Orphan cleanup**:
  ```powershell
  uv run --project "<SKILL_DIR>" colab-operator stop --orphans --prefix mlr- --exclude mlr-active-a1 --json
  ```

## Zero-Token Background Execution (Agent Pattern)

For long-running `acquire` or `job wait`, start the command in the background with `run_command` (`WaitMsBeforeAsync=500` and a generous `NotificationTimeoutSeconds`), then **end your turn** so you consume zero tokens while waiting. The system wakes you when the command exits.

### Example: Priority GPU Acquisition in Background
```powershell
# Optional: set proxy if required in your network environment
# $env:COLAB_OP_PROXY = "http://127.0.0.1:<port>"
uv run --project "<SKILL_DIR>" colab-operator acquire `
  -s mlr-bench-a1 `
  --priority H100,G4,A100 `
  --max-wait 4h `
  --poll 120s `
  --report-every 10m `
  --status-file ".\acquire_status.json" `
  --colab-config "$env:USERPROFILE\.config\colab-cli\track_a.json" `
  --sibling-config "$env:USERPROFILE\.config\colab-cli\track_b.json" `
  --sibling-recheck 3s `
  --json
```

### Example: Stage 0 CPU Provisioning
```powershell
uv run --project "<SKILL_DIR>" colab-operator acquire `
  -s prep-bench --priority CPU --max-wait 30m --json
```

### Example: Launch Detached Job & Wait in Background
```powershell
# 1. Launch (returns immediately with pid/pgid/log; prefer --env-file for secrets)
uv run --project "<SKILL_DIR>" colab-operator job launch `
  -s mlr-bench-a1 --job train --cwd /content/mlr/code --venv /content/.venv `
  --env-file ".\secrets.env" --env "HF_HUB_OFFLINE=1" --cmd "python train.py" --json

# 2. Non-blocking progress snapshot (guaranteed <= 60s)
uv run --project "<SKILL_DIR>" colab-operator job progress `
  -s mlr-bench-a1 --job train --lines 40 --json

# 3. Background wait (start with WaitMsBeforeAsync=500; 60s keepalive pings + 2x 404/401 fast-fail; exits 5 on preemption)
uv run --project "<SKILL_DIR>" colab-operator job wait `
  -s mlr-bench-a1 --job train --poll 300s --keepalive 60s --disconnect-threshold 2 --report-every 15m --json

# 4. Graceful stop (touches STOP, waits grace period, then SIGTERM/SIGKILL PGID)
uv run --project "<SKILL_DIR>" colab-operator job kill `
  -s mlr-bench-a1 --job train --grace 120s --json
```

## Unified JSON Contract & Exit Codes

With `--json`, **stdout contains strictly one JSON object**; all progress logs go to stderr:
- Success: `{"ok": true, "cmd": "acquire", "data": {...}, "duration_s": 12.3}`
- Error: `{"ok": false, "cmd": "acquire", "error": {"class": "AUTH", "message": "...", "retryable": false}}`

| Exit Code | Class | Meaning |
|---|---|---|
| `0` | `OK` | Success |
| `1` | `UNKNOWN` | Unclassified / parse failure |
| `2` | `USAGE` | Invalid CLI arguments |
| `3` | `AUTH` | 401/403/`invalid_grant`/`unauthorized_client` (never retried) |
| `4` | `UNAVAILABLE` | 400 / quota / no GPU available |
| `5` | `NOT_FOUND` | 404 / Session not found (VM reclaimed or preempted) |
| `6` | `TRANSIENT` | Network / timeout / 429 / 5xx |
| `7` | `INTEGRITY` | Checksum / integrity mismatch |
| `8` | `GUARDRAIL` | Safety check rejected (invalid GPU name, duplicate session, empty orphan prefix) |
| `9` | `BUDGET` | Compute-unit budget exceeded |
| `10` | `WAIT_TIMEOUT` | `--max-wait` expired |
