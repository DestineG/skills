# Path B — Existing Local Asset Store Onboarding

Load this reference **only** when onboarding or standardizing an existing local skill or project for `skill-hub` (*"把这个加进我们的商店"*, *"add to store"*, *"standardize for skill-hub"*). Make **zero** edits to any repository, `catalog.toml`, git index, or host configuration before explicit user approval at Gate A.

## 1. Read-Only Readiness Audit (Mandatory First Step)

Run the pure-stdlib, strictly read-only audit script before reading extra files or proposing edits:

```bash
python3 -I -B "<skill_dir>/scripts/readiness.py" "<target_dir>" --hub-dir <skill_hub_repo> --json
```

*(Windows: use an existing Python 3.11+ interpreter or `uv run --offline --no-project --python 3.11 python -I -B "<skill_dir>\scripts\readiness.py" "<target_dir>" --hub-dir <skill_hub_repo> --json`; add `--skills-dir <skills_repo>` if needed.)*

**Strict Audit Invariants**:
- Never mutate `<target_dir>`, `<skill_hub_repo>`, git locks, or real host configs (`~/.gemini`, `~/.claude`, `~/.codex`, `~/.skill-hub`).
- Treat contaminated dev/cache/credential directories (`.venv`, `.work`, `.local`, `node_modules`, `.pytest_cache`, `.ruff_cache`, `.browser-tools`, `credentials`, `sessions`) and `.env*` files as **metadata-only** — never inspect or echo secret values or token prefixes.
- `--hub-dir` is **mandatory** (`"validator": "skill_hub"` only; zero offline fallback). Everything the store decides comes from `shub check` and `shub catalog` in that checkout. If `--hub-dir` is missing/invalid, or its `skill_hub` cannot run or is too old to have `check`, `readiness.py` exits with code `2` and emits `{"ok": false, "ready": false, "error": "skill_hub_unavailable", ...}`.
- **Advisory tiering**: Tier classification is an **advisory suggestion** (`"tier_advisory": true`) confirmed by the user at Gate A and verified by Gate ① sandbox `shub install` + `shub doctor`. Lightweight top-level AST import listing (`advisory_third_party_imports`) emits an advisory warning when a `T1` script imports non-stdlib modules (never a hard blocker); `scripts/run.py` still enforces pure stdlib for `T2`.
- **Non-Goals**: `readiness.py` is an advisory pre-flight tool for `trust = "own"` local repos, not an adversarial security sandbox. It does not defend against hostile Python obfuscation or esoteric shell/`env -S` tricks, does not re-implement an offline `skill_hub` validator, and does not perform AST control-flow or exception-propagation simulation. Authoritative security and runtime enforcement is performed by `skill-hub` (`shub install` / `shub doctor`) in an isolated sandbox.

## 2. Capability Tier Architecture

Classify the target into exactly one store tier before proposing changes:

| Tier | Scope | Required Store Contract |
|---|---|---|
| **T0** — Doc-Only | `SKILL.md` + optional `references/`, zero scripts or runtime deps | Valid `SKILL.md` (`name` matches dir, `description <= 250` chars, LF, UTF-8 without BOM), zero hardcoded host paths, zero `lint_bytes` hits, optional `requires_cli` in `catalog.toml`. |
| **T1** — Thin Stdlib / CLI Wrapper | Pure Python 3.11+ stdlib (`python -I -B`), Node stdlib, or shell wrappers + external CLI (`requires_cli` only) | Same as T0 + neutral-CWD `<skill_dir>/scripts/...` invocation, zero third-party packages or venv, clean `shub check`. |
| **T2** — Thick Python Skill | Third-party Python dependencies requiring an isolated managed runtime | All of T1 **plus**: (1) **URL-free, cross-platform, SHA-256 hash-pinned `requirements.lock`** (only `pkg==ver ; markers` + `--hash=sha256:<64hex>`, zero HTTP/mirror URLs, remove `uv.lock`); (2) **`skill-runtime.toml`** (`schema_version = 1`, `kind = "python-uv"`, `python`, `lock`, `verify_imports`, `timeout_sec`); (3) hub-managed sibling venv at **`revisions/<rev_id>/.runtime/venv`** (outside mounted `revisions/<rev_id>/skill/`); (4) **pure-stdlib `scripts/run.py`** launching sibling venv python with `-I -B`, stripping `PYTHONPATH`/`PYTHONHOME`/`PYTHONSTARTUP`/`PYTHONUSERBASE`/`VIRTUAL_ENV`, **fail-closed** when runtime/receipt is missing (never fall back to system Python, never `uv run`, never mutate `revisions/`). |
| **T3** — MCP Bundle | Skill + bundled MCP server/daemon/API | **`skill-bundle.toml`** v1 (`[[skills]]`, `[[mcp_servers]]`, env var names only, `smoke_expect_tool`, zero secrets), isolated build/venv outside mounted skill dir, and headless `shub doctor --mcp-smoke` on reviewed configs only. |

> **External CLI rule (T0/T1/T3)**: Whenever a capability relies on a custom/self-authored or name-ambiguous external CLI (e.g., `ml-orch-v2`, `vm-isolated-env`, `google-colab-cli`), `SKILL.md` must explicitly state its exact install source (repo URL or package name) and verification command; standard well-known CLIs (`git`, `ssh`, `rclone`, `gh`, `gcloud`) need only `requires_cli` (or backend-specific caveats) without full install tutorials.

## 3. Gate A — Compact Standardization Plan (`<= 250` Words)

Present this compact card and **STOP** before mutating any file:

```markdown
### Gate A — Store Onboarding Plan: `<asset_name>`
- **Source & State**: `<target_dir>` · Git: `<clean|dirty|untracked|non-git>` · Catalog: `<registered|unregistered|unknown>` · Platforms: `<all|windows|linux|macos>` *(set `platforms` only when the skill fundamentally depends on a specific OS; leave all-platform and label untested OSes `UNVERIFIED`)*
- **Advisory Tier**: `<T0|T1|T2|T3>` (`advisory — confirm at Gate A; validator: skill_hub`)
- **Blockers (`N`)**: `<bullet list: missing files, uv.lock on T2, `shub check` blockers, non-stdlib T2 scripts/run.py, symlink escapes>`
- **Warnings (`M`)**: `<CRLF/BOM files, advisory third-party imports on T1, contaminated local dirs (metadata-only)>`
- **Minimal Standardization Diff**: `<exact files to add/edit/remove inside target_dir only>`
- **Verification Scope**: `<unit tests + shub check + isolated 3-host sandbox matrix>`

**Select approved gates (default: none executed until checked):**
- [ ] ① Refactor & Sandbox Verify (edit target locally + run isolated 3-host sandbox; zero git push, zero `catalog.toml` edit, zero real-host install)
- [ ] ② Publish Source & Register in `catalog.toml` (scoped commit/push source FIRST, verify remote subtree, then update `catalog.toml`)
- [ ] ③ Real-Host Install (run live `shub install` + `shub doctor` on your actual hosts)
```

Attach the **SHA-256 Baseline Appendix** (tracked-file byte-exact SHA-256 map emitted by `readiness.py`) below the 250-word decision card so pre-edit drift checks are verifiable.

## 4. Clean-Env 3-Host Sandbox Verification Matrix (Gate ①)

Before reporting Gate ① complete, run an isolated verification using disposable `--user-home`, `--hub-home`, and `--catalog` across the capability's declared hosts (`agy`, `claude`, `codex`, or the declared host subset when host-restricted, e.g., Codex-only HTTP `bearer_token_env_var` bundles) on every supported OS (label any untested supported OS as `UNVERIFIED`). For OS-restricted capabilities (`platforms`), verify on each unsupported OS that `catalog` reports `supported: false`, `install` exits `2` with zero `<tmp_hub>`/host residue, and `bootstrap --select <name> --yes` exits `0` with `action: "skip"` (label as `REJECT-VERIFIED`, not `UNVERIFIED`):

1. **Snapshot & Disposable Catalog Check**: Copy ONLY clean tracked/approved files into a disposable temp Git repo (`<tmp_repo>`), commit inside `<tmp_repo>`, generate `<file_uri>` via `Path("<tmp_repo>").resolve().as_uri()` (producing a canonical 3-slash `file:///` URI on both POSIX and Windows without `file:////`), and write a disposable `<tmp.toml>` catalog that **preserves the asset's real trust classification** (never blindly force `trust = "own"` on a third-party asset):
   ```toml
   schema_version = 1
   [defaults]
   hosts = ["agy", "claude", "codex"]

   # Owned asset (trust = "own", branch ref = "main"):
   [capabilities.<name>]
   type = "skill" # use "bundle" for T3
   trust = "own"
   description = "<summary>"
   # hosts = ["codex"] # preserve declared host restrictions (e.g. HTTP bearer_token_env_var)
   # platforms = ["windows"] # preserve declared OS restriction (windows | linux | macos; omit for all)
   [capabilities.<name>.source]
   kind = "git"
   url = "<file_uri>" # Path("<tmp_repo>").resolve().as_uri()
   ref = "main"
   # T2 own Python skills ONLY:
   runtime = "skill-runtime.toml"
   # T3 bundles ONLY (omit runtime):
   # manifest = "skill-bundle.toml"

   # Third-party asset (preserve trust = "third_party"; pinned 40-hex commit, NO ref, NO [build], NO runtime):
   # [capabilities.<third_party_name>]
   # type = "skill" # or "bundle" (must have NO [build] and compliant stdio/http servers)
   # trust = "third_party"
   # description = "<summary>"
   # [capabilities.<third_party_name>.source]
   # kind = "git"
   # url = "<file_uri>" # Path("<tmp_repo>").resolve().as_uri()
   # commit = "<40-lowercase-hex-commit-sha>"
   ```
   Then run `shub catalog --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json` and `shub check <tmp_repo> --name <name> --trust <own|third_party> --json` (passing disposable `--user-home` and `--hub-home` so the real ledger is never touched).
2. **`install`**: Run `shub install <name> --to <declared_hosts> --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json`, preserving the capability's declared `hosts` subset in `--to` (default `agy,claude,codex`; for host-restricted bundles such as Codex-only HTTP `bearer_token_env_var`, pass `--to codex` and optionally verify expected rejection on unsupported hosts separately). Owned T3 bundles with `[build]` ONLY: add `--build`; T2 ONLY: verify sibling `revisions/<rev_id>/.runtime/venv` + `receipt.json` beside `revisions/<rev_id>/skill/`.
3. **`doctor`**: Run `shub doctor --unit <name> --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json` (T3 reviewed bundles ONLY: add `--mcp-smoke`).
4. **Neutral-CWD Run (T1/T2; skip for T0 doc-only)**: From an empty temp directory with polluted `PYTHONPATH`, invoke each entrypoint using the tier-appropriate interpreter — for T1 select the matching runtime (`python3 -I -B "<mounted_skill>/scripts/<entry>.py" --help`, `node "<mounted_skill>/scripts/<entry>.js" --help`, or the declared shell for shell wrappers); for T2 run `python3 -I -B "<mounted_skill>/scripts/run.py" --help` — and verify clean exit + isolation.
5. **Mounted SHA-256 Immutability**: Hash all files under the installed mounted skill tree (`revisions/<rev_id>/skill/` for T2; `revisions/<rev_id>/` for T0/T1; bundle skill dirs for T3) before and after Step 4; assert **byte-exact match** (zero `.pyc`, zero runtime writes inside mounted skill files).
6. **`disable` → `enable`**: Run `shub disable <name> --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json` (confirm removed from all declared hosts), then `shub enable <name> --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json` (confirm restored cleanly).
7. **`update`**:
   - **Owned (`trust = "own"`)**: Commit a clean change in `<tmp_repo>` and run `shub update <name> --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json` + `shub doctor --unit <name> --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json` PASS (T2 ONLY: mutate the lockfile/revision and verify a fresh revision + rebuilt `.runtime/venv` + updated `receipt.json`).
   - **Third-party (`trust = "third_party"`)**: Commit a clean change in `<tmp_repo>`, update the disposable `<tmp.toml>` `commit` pin to `<new_sha>`, run `shub update <name> --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json` to review the diff, apply with `shub update <name> --apply-third-party --confirm-sha <new_sha> --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json`, and verify the new revision + `shub doctor --unit <name> --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json` PASS.
8. **`revert --yes`**: Run `shub revert --yes --user-home <tmp_user> --hub-home <tmp_hub> --catalog <tmp.toml> --json` and verify zero residue across all 3 host directories and hub state; delete `<tmp>`.

## 5. Post-Approval Landing & Catalog Handoff

Once Gate ② or Gate ③ is explicitly authorized, load and strictly follow `<skill_dir>/references/landing.md`:
- **Pre-landing baseline**: Re-verify tracked-file SHA-256 baselines before mutating any approved file.
- **Scoped-path Git discipline**: Stage strictly via `git add -- <approved-paths>`; verify `git diff --cached --name-only --no-renames -z` matches the exact approved set before any authorized commit. Never run `git add -A` or `git add .`.
- **Publish-before-register**: Push source repo FIRST and verify the remote subtree exists before editing production `skill-hub/catalog.toml`:
  - `trust = "own"`: use `ref = "main"` in `catalog.toml` and record the exact tested 40-hex commit SHA in the verification handoff report.
  - `trust = "third_party"`: require exact lowercase 40-hex `commit` and **no** `ref`.
- **Non-interference**: Never hand-edit host configs or read/echo credentials; each gate (①, ②, ③) requires explicit user authorization.
