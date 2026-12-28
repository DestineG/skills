---
name: ml-orch-v2
description: Plan, submit, queue, monitor, resume and release grant-scoped ML jobs and small DAGs via ml-orch-v2 or its stdio MCP server.
---

# Operate ml-orch-v2

Use Python 3.12+ on the controller. The standalone `node_agent.py` requires Python 3.8+ on workers. Pass `--root PATH` before subcommands to share a private state directory (default `.ml-orch-v2`). Never place cloud credentials in commands, task environments, or workflows. On Windows, JSON arguments accept `@path.json`.

## Authorization & pre-flight (paid work)

Effective scope is always **`user authorization ∩ Grant hard limits ∩ task constraints`**.
- **Budget semantics**: omitting a billing unit from `budgets` **denies** paid admission for that unit; including the unit with `max_total: null` allows unlimited spend for that unit; omitting `min_balance` disables the balance floor. Never infer unlimited spending or unrestricted storage access.
- **Align once BEFORE creating a paid Grant or dispatching paid work**: confirm any unresolved (1) experiment goal, data version, entrypoint, and success criteria; (2) per-unit `max_total`, `min_balance` floor, `max_concurrent_devices`, `duration_s`, and **long-job deadline extension policy** (`auto_extend_s`, `auto_extend_max_s`, `auto_extend_lead_s`, plus `--exit-on-deadline-warning` if the Agent should be woken up without stopping the VM once `auto_extend_max_s` is exhausted); (3) `allowed_compute`, `allowed_hardware`, ordered `needs.preferences` (e.g. `["G4","H100"]`), optional staged `needs.fallback_stages` (e.g. unlock `["A100","L4"]` after `7200s`), and speed-vs-cost preference; (4) `readonly_roots` vs disjoint `managed_output_prefix`; (5) failure/recovery/queuing policy: `acquire_timeout_s` (how long to wait when capacity is busy), unattended dispatch (`reconcile --dispatch-due`), warm reuse (`keep_warm_s`), and hot-fix + `run resume`; (6) whether to log unexpected runtime issues/phenomena into a `.md` file (target path and convention, e.g., symptom-only without proposed fixes). Reuse explicit instructions; combine remaining questions into one brief prompt.
- **Autonomous within an approved Grant (do not interrupt mid-run)**: plan, select/fall back across authorized hardware, queue on confirmed `CAPACITY_BUSY` within `acquire_timeout_s`, reconcile & refresh Drive tokens, inspect status/logs/diagnose, hot-fix + `run resume` within `max_retries_per_run`, extend within remaining budget/floor, fetch artifacts, and unconditionally stop/release owned devices.
- **Re-ask ONLY when**: budget/floor/wait deadline would be exceeded, new compute/storage roots are needed, experiment design must change, or `release_unconfirmed` / `LATE_CREATE` requires manual cloud verification.
- **Scope**: paid smoke tests, `run resume`, `run extend`, `wf tick`/`wf watch`, `reconcile --dispatch-due`, and equivalent MCP calls all require the same authorization. Never bypass limits by creating another Grant or `--root`.
- **5-step pre-flight before first paid dispatch**:
  1. Verify `ROOT/targets.toml` hardware specs/rates against current provider pricing.
  2. Run `reconcile` and `lease list` → confirm 0 stale leases (note: empty `lease list` does not exclude `waiting_capacity` runs).
  3. Check provider & storage health (`colab usage`/`sessions`, `rclone lsd` + proxy on Windows, or non-interactive `ssh`/`squeue --me`).
  4. Confirm `code`/`code_root`, `inputs`, and `input_roots` live on storage directly reachable by target compute.
  5. Run `plan GRANT @task.json` (task-level plan checks storage reachability, budget, and disk headroom; `wf plan` only validates templates/deps and seals trees).

## Lifecycle: submit, queue, monitor & cancel

```sh
uv run --project . ml-orch-v2 --json grant create demo
uv run --project . ml-orch-v2 --json run submit demo '{"command":["python","-c","print(42)"],"duration_s":60}' --key smoke-1
# Long-job template for a Grant that authorizes store://data/code/repo
uv run --project . ml-orch-v2 --json run submit GRANT '{"code_root":"store://data/code/repo","command":["python","../code/repo/train.py"],"duration_s":7200,"auto_extend_s":1800,"auto_extend_max_s":7200,"auto_extend_lead_s":300}' --key train-1 --exit-on-deadline-warning
```

`ok: true` only means the CLI/MCP call succeeded. Always inspect `phase`, `task_result`, `reason`, `log_gap`, `recovery_pending`, and `device_released` independently:

| Observed state | Required Agent action |
|---|---|
| `waiting_capacity` | Keep the original Run. Clean capacity refusals consume no training retry. Inspect `provider_capacity_state` and `next_attempt_at`. Advance via an existing wait, `wf watch`, `wf tick` or authorized `reconcile --dispatch-due`. |
| Extend a queue | `run extend RUN --acquire-timeout-s 600 --key extra-1` adds 600 seconds of waiting within the grant. `--acquire-timeout` is an alias. Use `run extend RUN 600` for live training time. |
| `acquiring` or `pending_verify` | Reconcile the original lease. Check `provider_capacity_state` for per-model cooldowns, consecutive failures and last subcodes. A newly unlocked stage cannot override an explicit provider retry deadline. |
| Slurm `queued` | Job is accepted by Slurm; wait on original Job ID, never resubmit. |
| `running` / `finalizing` | Keep reconciling periodically (every 10–15 min for Colab+Drive >45 min to refresh 1h tokens). |
| `recovery_pending: true` | Wait for bounded post-deadline receipt verdict before retrying. |
| `auto_resumed_to` set | Follow the linked Run before considering another retry. |
| `ended` (failed / stopped) | Check `diagnose RUN` + `run logs RUN`; if authorized, `run resume RUN` from committed checkpoint. |
| `device_released: false` outside an authorized warm handoff | Prioritize `run stop RUN` / `lease release D` and repeat `reconcile` until confirmed. |
| `release_unconfirmed` | Read the warning for that device lease and check `device_released`. If false, verify provider state and continue reconciliation. If true, check for retained files or externally managed billing. |
| `LATE_CREATE` | Audit historical leases and provider inventory before retrying. |

- **Query vs dispatch safety**: plain `reconcile` and `run status` only reconcile, refresh tokens, and release expired devices — they **never** launch new paid devices. `reconcile --dispatch-due` advances all due queued runs in `ROOT` (verify authorization scope first). `--no-wait` returns after the first dispatch round (a slow provider create can still block that first round).
- **Idempotency & cancellation**: reuse `--key` only for an identical request. `run stop RUN` and `grant revoke` persist cancellation immediately and stop future queuing. `run fetch RUN REF DEST` streams and SHA-256-verifies any artifact size.

## Sandbox & script contract

```text
sandbox/
├── code/       ML_CODE_DIR     (0555 read-only; single `code` file or `code_root` tree, NEVER auto-extracted)
├── inputs/     ML_INPUT_DIR    (0555 read-only; `inputs` keep basenames, `input_roots` preserve subpaths)
├── resume/     ML_RESUME_DIR   (0555 read-only; always created & set; empty when fresh)
├── work/       ML_WORK_DIR     (writable; default `cwd` of `command`)
├── ckpt/ready/ ML_CKPT_DIR/ready/<positive-sequence>  (0 < seq < 2**63)
├── out/        ML_OUTPUT_DIR   (place all `required_outputs` here before exit 0)
└── control/    ML_STOP_FILE    (cooperative stop signal)
```

- **`command` & `code`/`code_root`**: `command` is an argv array run directly in `ML_WORK_DIR` with **no shell expansion** (use relative `../code/...`, `["sh","-c",...]`, or `os.environ`). Archives are never auto-extracted.
- **Read-only trees & cache.** Keep `input_roots` and `code_root` inside `readonly_roots` with case-insensitively unique paths. Keep source files immutable until verified. On reusable devices, `input_cache="auto"` shares verified inputs across generations via read-only hard links. Use `verify` to rehash every hit or `off` to disable caching.
- **Retained disks.** On managed-shutdown SSH and pinned AutoDL, remote sandbox and cache cleanup is best-effort. A confirmed shutdown can yield `device_released=true` alongside a `release_unconfirmed` cleanup warning. Code, inputs or outputs may remain on disk. Check the lease directory and remove any residue before handing the machine to another user.
- **`ML_RESUME_DIR`**: always exists and is set; empty when fresh. On `run resume`, the checkpoint lands as its numeric sequence (`ML_RESUME_DIR/<seq>`); external `resume_from` keeps its basename. Always scan the directory rather than hardcoding a filename.
- **Checkpoints & cooperative stop**: write temp files in `ML_WORK_DIR`, then atomically rename complete checkpoints to `ML_CKPT_DIR/ready/<positive-sequence>` periodically on long jobs. `node_agent` uploads queued checkpoints asynchronously and **unlinks `ready/<seq>` once committed to `latest.json`**. Exit `0` only when all `required_outputs` are ready; on `ML_STOP_FILE`, write final `ready/<seq>`, wait with a bounded timeout for unlink, then exit non-zero (e.g. `75`). Unconditional `release` aborts in-flight uploads immediately. Paid devices release at `stop_by` before bounded post-deadline receipt recovery.

## Workflows, warm handoff & recovery

Use `wf create WF GRANT @flow.json --reuse-policy prefer` to supply the default for nodes without an explicit policy. Use `wf patch WF NODE --reuse-policy require` to change one pending node. Re-supply `input_roots` or `code_root` to refresh a tree. Sealing rejects missing, unreadable and empty roots. Plan, submit and workflow edits check literal `../code/<root-name>/...` paths against the sealed tree.

- **DAG (`wf`)**: `wf plan` → `wf create` → `wf tick` / `wf watch`. Bind upstream artifacts via `@node/name` and `@node/checkpoint`. Recover failed/pending nodes with `wf patch WF NODE [@changes.json] --resume | --retry | --skip` (remove `@skipped/...` references from consumers).
- **Automatic recovery** defaults to `auto_resume="off"`. With grant approval, `infra` retries agent loss or confirmed device faults once without progress. A deadline retry needs a committed checkpoint. `progress` also retries nonzero exits after a newer checkpoint with different contents. Use `reuse_policy="prefer"` for warm retries. Check `demoted_hardware` and `auto_resumed_to`. Plain status and reconcile never dispatch.
- **Warm handoff**: set `keep_warm_s` on the upstream task or `lease handoff D --window S` before exit. Downstream tasks/nodes (`submit`, `resume`, `wf`) default to `reuse_policy="never"`; use `"prefer"` to claim a healthy compatible warm device in the same Grant or `"require"` to forbid new allocation. Budget the first lease's `duration_s` to cover subsequent handoff nodes (or use `run extend`).

## Diagnostics, backends & MCP differences

- **Troubleshooting**: pass `--diag-level DEBUG` for one command (or configure `[diagnostics]` / `ML_ORCH_DIAG_LEVEL`). Inspect failures locally via `diagnose RUN` (read-only, never touches cloud), `run logs RUN`, and `events --run RUN`.
- **Storage.** Configure named `[compute.<name>]` and `[storage.<name>]` tables in `ROOT/targets.toml` with `store://<storage>/<path>` URIs. HTTP and Drive accept `proxy = "direct"` for Python requests, including Drive OAuth refresh. Drive also needs an authorized local `rclone` executable. Check `transfer_timeout_s` for large downloads.
- **Compute.** Colab uses the installed CLI for `transport = "auto"` and `"cli"`. Its `ram_gb` is host RAM. A named local compute replaces the built-in slot. Slurm wall time is fixed.
- **SSH lifecycle (#35).** Free slots use `NONE` and zero rate. Paid SSH needs a billing unit and matching Grant budget. Power controls require a dedicated host, and start requires stop. For externally managed paid hosts, set `release_mode = "cleanup"` and arrange shutdown separately. See [SSH targets](references/targets-and-backends.md#ssh-targets).
- **AutoDL Pro (#32–#34).** Set `type = "autodl"`, register an SSH public key and configure `token_file` or `AUTODL_TOKEN`. AutoDL always bills in CNY. Use `budgets.CNY` on the Grant and omit `billing_unit` from the target. For Blackwell, choose a CUDA 12.8+ profile with `cuda_v_from >= 128` and `sm_120` support. Use `data_center_list = ["beijingDC2"]` for that center. The private image endpoint is `POST /api/v1/dev/instance/pro/image/private/list`.
- **Pinned adoption.** Match `shapes` and the installed image, set `pinned_instance_uuid` and use `release_mode = "stop"`. A stopped instance receives `power_on` in GPU mode. Release requires confirmed shutdown and retains the disk. Ephemeral instances default to `"release"`. A successful task may set `save_image_name` to save the system disk. For same-center runs, verify the shared dataset under `/autodl-fs/data` and pass its worker path to the trainer. See the [adoption recipe](references/recipes-and-recovery.md) for sealing boundaries and HTTP reverse forwarding.
- **Failure evidence.** Consult `trainer_started` and `failure_phase` when `exit_code` is null. Inspect `diagnose RUN --op autodl` for API timing. Check `auto_extend_failed` for a sanitized reason and `remaining_allowance_s`. Both MCP `run_extend` forms bypass blocking waits.
- **MCP differences**: `uv run --project . ml-orch-v2-mcp --root PATH` (discover exact schemas via `tools/list`). Submission/tick default to `wait: false`; `reconcile` defaults to `dispatch_due: false`; `wf_watch` takes `workflow_id` (and optional `interval`), not `spec`; `run_fetch` writes only a new bare filename under `ROOT/exports/`; `run_stop`, `lease_release`, and `grant_revoke` fence dispatch immediately in SQLite before queued backend cleanup.

## On-demand references

- Backend & storage configuration, platform limits, and tuning defaults: [targets-and-backends.md](references/targets-and-backends.md)
- Complete Grant/Task/DAG recipes, warm handoff, queuing, and recovery playbooks: [recipes-and-recovery.md](references/recipes-and-recovery.md)
