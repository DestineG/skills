# Targets, Backends & Tuning Reference

Configure `ROOT/targets.toml` with named `[compute.<name>]` and `[storage.<name>]` tables and reference objects via `store://<storage>/<path>`. Storage names must be lowercase. Legacy shorthand tables (`[colab]`, `[autodl]`, `[ssh]`, `[slurm]`, `[gdrive]`, `[targets.<name>]`) remain compatible aliases. Use each name once. The controller requires Python 3.12+. Remote Linux workers run the standalone, standard-library-only `node_agent.py` on Python 3.8+. Set the target's `python` to an executable available on the worker. The trainer may require a different environment.

## Canonical Colab + Google Drive example

```toml
[master]
poll_interval_s = 10.0
heartbeat_timeout_s = 300.0
drive_refresh_lead_s = 600.0
drive_refresh_interval_s = 1800.0

[diagnostics]
level = "INFO"          # OFF | ERROR | WARN | INFO | DEBUG
max_file_mib = 8
backup_count = 4

[compute.colab]
type = "colab"
command = ["colab"]
transport = "auto"      # Both "auto" and "cli" use the installed Colab CLI
assign_request_timeout_s = 45
usage_cache_ttl_s = 20.0
breaker_cooldown_s = 900.0
reusable = true         # Released immediately unless keep_warm_s / handoff is set
absence_grace_s = 30.0
timeout = 300
high_mem = false
# billing_account_id = "my-google-acct"  # Share balance reservation across targets
# shapes = { G4 = [48, 235, 3.60], H100 = [167.1, 235, 11.80] }

[storage.data]
type = "gdrive"
root = "gdrive://research/project"
command = ["rclone"]
metadata_timeout_s = 300.0
api_timeout_s = 60.0
transfer_timeout_s = 300.0

[storage.runs]
type = "gdrive"
root = "gdrive://research/ml-runs"
command = ["rclone"]
metadata_timeout_s = 300.0
api_timeout_s = 60.0
transfer_timeout_s = 300.0
```

## Compute backends

- **Colab (`type = "colab"`)**: named sessions via `colab new` / `colab ssh --proxy-mode` (configure a recognized SSH key) and local `colab usage` / `colab sessions`. `reusable = true` by default (never stays alive unless `keep_warm_s` or `lease handoff` is set). `H100`, `G4`, `L4`, `CPU`, `v5e1`, `v6e1` ignore `high_mem` by default (override via `fixed_ram`). `ram_gb` is host RAM, not GPU VRAM.
- **Local (`type = "local"`)**: define `[compute.workstation]` with `hardware`, `gpus = [0]` (isolates `CUDA_VISIBLE_DEVICES`), `ram_gb`, `disk_gb`, `network_zones`, `mounted_volumes`, `reusable`, optional `billing_unit`/`rate_per_hour`. Defining any `type = "local"` compute replaces the built-in default `local` slot.
- **SSH (`type = "ssh"`)** reserves the configured GPU set together. Use `gpus = []` for CPU-only jobs. Verify non-interactive login and storage access. See [SSH targets](#ssh-targets) for billing, power controls and forwarding.
- **Slurm (`type = "slurm"`)**: run on a trusted Linux submit host (`sbatch`/`squeue`/`scancel`) with `partition`, `gpu_count` (`0` for CPU jobs), `sbatch_args` (existing `--gres`/`--gpus` are not duplicated), optional `bootstrap_output`, and shared slot directory visible at the same path on submit and worker hosts. Wall time is fixed (no `run extend`). Drive token refresh and opt-in `reusable = true` require `srun --overlap`.

### Colab acquisition

Use `transport = "auto"` or `"cli"`. The adapter runs `colab new` with CLI assignment retries disabled. Keep `assign_request_timeout_s` at 45 or higher to cover a long poll. `timeout` bounds the create command, while `startup_timeout_s` covers supervisor startup. `usage_cache_ttl_s` controls balance caching. Set the same `billing_account_id` on targets sharing an account and state directory to serialize assignment requests and share balance reservations.

The controller tries compatible hardware in preference order. HTTP 412 defers the account, while 429 or repeated fast 503s can trigger `breaker_cooldown_s`. An ambiguous create enters `pending_verify`. Reconcile the original lease before deciding whether another attempt is safe. Read `provider_capacity_state` in `run status RUN` for the failure count, last subcode and cooldown per model. A fallback stage or a newly freed slot can shorten ordinary backoff. Explicit provider retry deadlines still apply.

### SSH targets

Use `[ssh]` for a single target named `ssh` or `[compute.<name>]` with `type = "ssh"` for a named target. Both accept the same options. The default `lifecycle = "auto"` infers the lifecycle from billing settings. Existing free targets can keep their defaults.

| Lifecycle | Target | What happens at release |
|---|---|---|
| `free_attached` | Always-on SSH host with `billing_unit = "NONE"` and `rate_per_hour = 0` | Clean up only the lease's processes and files. Leave the host running. |
| `paid_attached` | SSH with managed shutdown or a pinned AutoDL instance | Attempt remote cleanup and confirm shutdown. The disk is retained. |
| `paid_attached` | Externally managed SSH with explicit `release_mode = "cleanup"` | Release the slot only. Host billing can continue. |
| `paid_ephemeral` | AutoDL without a pinned instance | Destroy the instance by default. Choose `release_mode = "stop"` to retain its disk. |

Paid leases have **no receipt grace after `stop_by`**, including a paid target with a zero hourly rate. A free attached supervisor can finish reporting results during `receipt_grace_s` after the trainer stops.

#### Always-on lab host

```toml
[ssh]
host = "trainer@lab.example.org"
gpus = [0]
hardware = "L4"
ram_gb = 64
disk_gb = 200
lifecycle = "free_attached"
release_mode = "cleanup"
port = 2222
ssh_identity = "keys/lab_ed25519"
```

Omit `port` to use the SSH client's settings or choose an integer from 1 to 65535. Relative `ssh_identity` paths resolve against the state directory containing `targets.toml`. Other options include `ssh_args`, `remote_root`, `python`, `mounted_volumes` and `reusable` (default `true`). Free targets reject power-on and stop commands and `release_mode = "stop"`.

#### Metered SSH host

Replace the illustrative `vmctl` commands with controller-side commands for one existing instance. Only enable shutdown on a dedicated machine where you control all workloads.

```toml
[compute.rental]
type = "ssh"
host = "trainer@rental.example.org"
physical_host_id = "gpu-17"
gpus = [0]
hardware = "A100"
ram_gb = 128
disk_gb = 500
lifecycle = "paid_attached"
billing_unit = "CNY"
rate_per_hour = 6.50
billing_account_id = "lab-cloud"
release_mode = "auto"
power_on_command = ["vmctl", "start", "gpu-17"]
status_command = ["vmctl", "state", "gpu-17"]
stop_command = ["vmctl", "stop", "gpu-17"]
balance_command = ["vmctl", "balance", "lab-cloud"]
ready_timeout_s = 180.0
usage_cache_ttl_s = 20.0
reverse_tunnel = true
```

**Billing.** A positive hourly rate, a paid lifecycle or any power control requires a `billing_unit` other than `NONE`, including in `auto` mode. A billed SSH target uses `paid_attached`. Use a finite, nonnegative rate and a matching Grant budget such as `budgets.CNY`. Give targets sharing a wallet the same `billing_account_id`.

**Host ownership.** If any SSH target has a start or stop command or selects `release_mode = "stop"`, it must be the only target on that physical host. The registry compares normalized host and port, ignoring the login name. For aliases, forwarded ports or client configuration that hides the real endpoint, set the same `physical_host_id` on every alias. A different GPU list does not isolate a machine from shutdown.

**Power controls.** Supply commands as arrays of strings. The controller runs the executable directly without a shell. Keep secrets out of arguments. A `power_on_command` requires `stop_command` and either `release_mode = "auto"` or `"stop"`. Configure `status_command` to print `running`, `booting` or `stopped` for asynchronous operations. After power-on the controller waits up to `ready_timeout_s` (180 seconds by default) for SSH and Python 3.8 or later before binding storage. Warm handoffs reuse the running host.

Make start and stop commands safe to repeat. A stale `stopped` report may precede a delayed start. After a lost start acknowledgement, a failed stop keeps the slot reserved even if the readiness window has elapsed. Without a status command, an uncertain start may require manual verification. Keep the target, key path and power controls unchanged until release is confirmed.

Immediately before invoking the SSH bootstrap, the controller writes `bootstrap_dispatched` in the generation directory. It removes the marker on confirmed activation or proof that the command never started. If the controller loses the acknowledgement and the target's `owner` file disappears, the marker keeps the lease unresolved. Preserve the lease directory for reconciliation. A contender that never acquired the slot writes no dispatch marker.

**Release.** With a `stop_command`, `auto` selects managed shutdown. Without power commands, a billed target requires explicit `release_mode = "cleanup"`. This mode cleans up the lease and returns its GPU slot. **The host remains running and charges can continue.** Arrange external shutdown and verify billing with the provider.

**Shutdown and retained files.** On managed-shutdown SSH and pinned AutoDL, the controller attempts remote process, sandbox and input cache cleanup before shutdown. This cleanup is best-effort. A failed SSH cleanup does not delay the stop request. For a known running SSH host, the controller checks for `stopped` when a `status_command` is configured. Otherwise it requires a successful stop command. AutoDL verifies the stopped state by UUID.

After shutdown is confirmed and local tunnels have been retired, `device_released=true` can coexist with a `release_unconfirmed` event warning that remote cleanup failed. Read the warning for that lease. Code, inputs, checkpoints and outputs can remain on the retained disk. Inspect the lease directory and clear any residue before transferring the machine. If shutdown or tunnel termination is still uncertain, `device_released` stays false. Check provider inventory and continue reconciliation.

**Balance.** Use `balance_command` to report a finite live balance in the billing unit. The cache lasts 20 seconds by default. Set `usage_cache_ttl_s = 0` to disable it. A failed command or invalid value blocks admission when the Grant sets `min_balance`. Without a command, `account_balance` is an opening estimate for this state database. Admission subtracts all settled charges and outstanding reservations for the wallet across Grants, including after restart. Use live reporting for top-ups or spending outside the controller.

Each paid `run extend` checks all configured targets sharing the billing unit and account for live balances, including newly added targets outside the Grant or with incompatible hardware or storage. Extensions and warm handoffs keep the committed rate, the lowest recorded opening estimate and all required live sources. The controller saves changes to `wallet_live_providers` and `wallet_opening_balance` in the same transaction as the new deadline and reservation. If an extension lowers the opening estimate from 20 to 8, restarting with 20 leaves that lease capped at 8.

For older SSH leases that lack both `wallet_opening_balance` and `balance_refreshable`, the controller recovers an opening estimate only when the target uses a static balance. It takes `account_balance` from the matching actual offer when available. The requested offer is a fallback because it may already include a lower live quote. Historical live quotes remain separate.

If a required source disappears, restore it before extending or reusing that lease. Planning and dispatch can still select an eligible candidate on a different wallet. An explicit device request stays tied to that device.

**Loopback storage.** Set `reverse_tunnel = true` to forward explicitly ported IPv4 and IPv6 loopback endpoints in HTTP(S) storage and presigned URLs. The controller records addresses and ports without query parameters. This adds `ssh_tunnel` to the default network zones. If you supply `network_zones` yourself, include `ssh_tunnel` and use `reachable_from = ["ssh_tunnel"]` on the controller's HTTP storage. Forwarding defaults to off.

SSH and AutoDL keep the requested endpoints in `tunnel_desired.json`. Before launching SSH they write `tunnel_pending.json` with a startup ID and add the PID when a handle arrives. A timeout or interruption leaves the pending record with the cleanup worker. If a late process identity lookup fails, that worker uses its original handle to attempt termination. The pending record can retain the verified identity of a surviving process.

After a successful bind, `tunnel.json` contains the endpoints and verified process identity. After a failed bind, it can instead contain only `pid` and `birth` for a surviving process. That record authorizes cleanup only after a matching creation-time check. It does not establish a usable forward. Authorized shutdown can proceed while cleanup is pending, but the controller retains the lease until cleanup is confirmed. Keep the markers intact and repeat reconciliation. A PID alone never authorizes a signal.

### AutoDL Container Instance Pro

AutoDL offers always use **CNY**. Set `budgets.CNY` in the Grant. The target constructor does not accept `billing_unit`. Register the controller's public SSH key with AutoDL for noninteractive login. The controller reads `AUTODL_TOKEN` by default. To use a different variable, set `token_env`. Optional `token_file` and `ssh_identity` paths resolve relative to the state directory. Keep credential values out of the TOML, tasks and agent environment.

This example restricts new instances to one center and GPU shape. Replace the example image UUID and verify the Python path, capacity and hourly rate before use.

```toml
[compute.pro]
type = "autodl"
lifecycle = "paid_ephemeral"
proxy = "direct"                 # AutoDL control API
data_center_list = ["beijingDC2"]
release_mode = "release"         # Destroy an ephemeral instance after cleanup
image_uuid = "blackwell"
shapes = { Pro6000 = ["pro6000-p", 1, 120.0, 50.0, 4.50] }

[compute.pro.image_profiles.blackwell]
image_uuid = "REPLACE_WITH_PRIVATE_IMAGE_UUID"
cuda_v_from = 128
min_cuda = 128
python = "/root/miniconda3/bin/python3"
```

Each shape lists the provider GPU specification, GPU count, host RAM in GiB, disk in GiB and CNY per hour. The adapter's catalog also includes `3090-48G`, `4080S-32G`, `4090D`, `4090-48G`, `5090-32G` and `H800`. Specify `billing_account_id` when multiple targets draw on one wallet.

**Placement and images (#32, #33).** The 11 Pro data center codes accepted by `data_center_list` are `beijingDC1`, `beijingDC2`, `beijingDC3`, `beijingDC4`, `chongqingDC1`, `foshanDC1`, `neimengDC1`, `neimengDC3`, `westDC2`, `westDC3` and `yangzhouDC1`. Pass an array. The inventory field `region_sign` has different values, for example `bj-B1` corresponds to `beijingDC2`. Omit the array to leave placement open.

For `Pro6000` and `5090-32G`, select a private or custom image with CUDA 12.8+ and a framework build supporting `sm_120`. Verify the installed build and driver on the intended hardware. The legacy `base-image-l2t43iu6uk` CUDA 11.8 image is rejected for these models. Raising `cuda_v_from` alone does not update the installed framework. The task can select an image profile or literal UUID with `image_uuid` and override `cuda_v_from` subject to `min_cuda`. Warm reuse requires the same resolved image. Private image discovery uses `POST /api/v1/dev/instance/pro/image/private/list` with validated pagination. A successful task can request `save_image_name` to save the system disk before final release.

**Adopting an existing instance (#34).** AutoDL's default `lifecycle = "auto"` selects `paid_attached` with `pinned_instance_uuid` and `paid_ephemeral` without it. Explicit lifecycle values must match the pin. To adopt a retained machine, remove `data_center_list` from `[compute.pro]`, replace the lifecycle and release settings with the following lines and configure the exact existing hardware and image.

```toml
lifecycle = "paid_attached"
pinned_instance_uuid = "REPLACE_WITH_INSTANCE_UUID"
release_mode = "stop"
```

The default for pinned targets is `"stop"` and `"release"` is rejected. Each UUID can belong to only one target in a registry. Other AutoDL targets automatically exclude those UUIDs from inventory adoption. Use `ignore_instance_uuids` to exclude additional machines.

The adapter claims exclusive local ownership, queries the specified instance and calls `POST /api/v1/dev/instance/pro/power_on` with `payload="gpu"` when stopped. An already running GPU instance can be adopted. A running CPU-only instance is busy. A lost power-on response requires verification. On release, the adapter confirms shutdown before relinquishing ownership. Remote cleanup is best-effort. Check the retained disk for leftover sandbox and cache files and verify storage charges separately.

For both create and power-on requests, the adapter prepares the token and opens the HTTP connection before refreshing the visibility deadline and checking cancellation, lease identity and remaining time one last time. A release during connection setup prevents the paid POST. After dispatch, an empty inventory or stale `shutdown` observation from within the verification window cannot establish that the request had no effect. The window starts at dispatch. The adapter sets `pending_verify_timeout_s` to the greater of 330 seconds and `ready_timeout_s + 30`. For ephemeral creation the window also ends no later than 120 seconds after `create_by`.

**Shared inputs.** For repeated runs in one center, provision a versioned, read-only dataset once under `/autodl-fs/data/<version>`. Verify that each selected instance sees the same mount and manifest. Pass that worker path directly to the trainer for a pre-provisioned dataset. This bypasses controller sealing, so record the manifest digest in your experiment. To use `input_roots` instead, provide a storage service visible to both controller and worker. A shared POSIX target requires the same paths, a matching `volume_id` in `mounted_volumes` and a common network zone. Keep writable scratch on `/root/autodl-tmp` and publish results through `ML_OUTPUT_DIR`.

**Loopback storage.** For an HTTP service on the controller, specify an explicit loopback port. AutoDL opens SSH reverse forwarding for the ports in the access plan. Keep the service running for the lifetime of the task. This example restricts reachability to targets that advertise `autodl_tunnel`.

```toml
[storage.bridge]
type = "http"
base_url = "http://127.0.0.1:8787/objects"
proxy = "direct"
reachable_from = ["autodl_tunnel"]
auth_mode = "scoped"
token_env = "ML_ORCH_STORAGE_TOKEN"
transfer_timeout_s = 900
```

## Storage backends

- **Local / Shared POSIX (`type = "local"`)**: configure `root`, optional `volume_id` (must match `mounted_volumes` on compute for cross-host NFS/shared mounts).
- **Google Drive (`type = "gdrive"`)**: requires an authorized local `rclone` remote (`rclone listremotes`). On Windows behind a proxy, set `HTTP_PROXY` and `HTTPS_PROXY`. Nodes transfer directly via Drive REST v3 (4-thread `Range` download, 16 MiB resumable upload) using short-lived access tokens (`refresh_token` never leaves the controller). Keep a single writer per task namespace.
- **HTTP (`type = "http"`)**: configure `base_url`, `reachable_from`, `auth_mode` (`"anonymous"`, `"scoped"` task HMAC token, `"bearer"` only if safe to share with worker, or read-only `"presigned"`), `token_env`, `api_timeout_s`, `transfer_timeout_s`.
  - Built-in server: `python -m ml_orch_v2.storage_server --root ./objects` (binds loopback by default; set `ML_ORCH_STORAGE_TOKEN` for scoped HMAC; supports paginated `list_tree` and 16 MiB chunked resumable upload; use TLS for external endpoints).
- Missing `Storage offers ∩ Compute capabilities ∩ Grant` returns `NO_COMPATIBLE_ACCESS`.

HTTP and Google Drive storage accept `proxy = "auto"` (default) or `proxy = "direct"`. Direct mode bypasses proxy discovery for Python requests, including Drive OAuth refresh. The external `rclone` executable has its own environment. Controllers running as the same user share one folder creation lock per Drive remote under `~/.ml-orch-v2/drive-locks`, even when their state roots and temporary directories differ. If the home location is unwritable, controllers fall back to the system temporary directory and must share that directory to coordinate. A missing executable is a controller installation error. An absent Drive object produces `RemoteObjectNotFoundError`.

For controller downloads, `transfer_timeout_s` covers connection setup, retries and the media body, including slow trickles. Each read has at most 60 seconds and is also bounded by the remaining total time. Set this high enough for the largest artifact. Drive metadata and OAuth use separate limits. Worker input stalls use `input_stall_s`.

**Credential renewal.** Foreground reconciliation waits up to the storage timeout for a batch of renewals, with a shared 20-second wait limit across all devices in the pass. A timeout records `refresh_pending`. While the same binding is renewing, Drive reads use a valid cached token or report temporary unavailability for that scan. The controller rechecks the running task, device generation, deadline, stop and revocation flags before sending credentials and recording delivery. A warm device cannot receive renewals for its previous task.

The CLI reports `renewal_pending=true` in `reconcile` and `run status` while renewal is still outstanding for a running task. Run reconciliation again if a short-lived command exits before delivery. Background maintenance services up to four devices concurrently for renewal. If a worker fails to start, the device keeps its slot until the other bindings already in progress finish.

## Default tuning parameters

| Scope | Key | Default | Notes |
|---|---|---|---|
| `[master]` | `poll_interval_s` | `5.0` | Remote wait cadence (use `10–20s` for long Colab runs) |
| `[master]` | `heartbeat_timeout_s` | `180.0` | Keep comfortably above `heartbeat_interval_s` |
| `[master]` | `drive_refresh_lead_s` / `drive_refresh_interval_s` | `600` / `2100` | Drive 1h token proactive refresh thresholds |
| `Grant` | `max_concurrent_devices` / `max_retries_per_run` | `2` / `3` | Retry limit applies to run failures, never 0-CU capacity queuing |
| `Grant` | `max_handoff_s` / `default_acquire_timeout_s` | `900` / `0` | Set `default_acquire_timeout_s = 1800`–`3600` for contested GPUs |
| `TaskSpec` | `download_workers` / `input_stall_s` | `4` (1–16) / `120` | Parallel input staging and per-stream stall timeout |
| `TaskSpec` | `retry_backoff_s` / `final_ckpt_grace_s` | `[1,2,4,8,16]` / `30` | Transfer retry schedule & non-zero exit checkpoint drain grace |
| `TaskSpec` | `heartbeat_interval_s` / `checkpoint_keep` | `15` / `3` | Heartbeat cadence and retained checkpoint count (pinned preserved) |

### Warm slots
A failed trainer can leave a reusable slot healthy. Set `keep_warm_s` within the grant window. The master waits for cleanup, checks disk and GPU visibility and, after a failed task, tests a small CUDA allocation in an isolated process. CPU and TPU targets skip CUDA. V100 uses the GPU checks. The free disk floor is 0.1 GiB for a local CPU and 1 GiB for GPU or remote targets. Set a positive `min_free_disk_gb` under `[master]` to override it. Probes share a 20-second budget capped by the lease deadline. An unreachable host is released without attributing an ordinary training failure to hardware. Slurm requires a reusable job with `srun --overlap`.

For a generation-1 cold start with a positive `startup_timeout_s`, SSH bootstrap retries exit code 255 and transport timeouts until the startup window closes, subject to `create_by` and `stop_by`. Later generations and cold starts with `startup_timeout_s = 0` retry exit code 255 at most twice, with delays of 2 and 4 seconds. A per-generation launch lock protects retries. An uncertain launch remains under observation until the trainer is found or a locked abort proves it never started.

### Hardware admission and temporary demotion
An empty `allowed_hardware` list or map adds no restriction. A nonempty map is closed. For example, `{"workstation":["L4"]}` excludes every other provider, even when listed in `allowed_compute`. An empty list inside a nonempty map denies that entry.

Within the authorized preferences, two confirmed faults on the same provider and model move it behind other options for one hour by default. Set `hardware_demote_threshold` to zero to disable, or change `hardware_demote_ttl_s`. The order is preferred healthy warm, healthy cold, demoted warm, then demoted cold. Explicit device selection stays binding, and `require` excludes cold candidates. Agent disconnects alone do not count as hardware faults. Success clears the experiment's fault history.
