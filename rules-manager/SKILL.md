---
name: rules-manager
description: List, compare, apply, switch, and safely remove curated global or project agent rule presets (AGENTS.md / CLAUDE.md) with token budgets across AGY, Claude Code, and Codex using tamper-checked managed blocks.
---

# Rules Manager

Manage curated **global** and **project** agent rule presets through `<skill_dir>/scripts/rulesctl.py` (pure Python 3.11+ stdlib) using SHA-256 verified managed blocks (`<!-- rules-manager:begin id=... sha=... -->` .. `<!-- rules-manager:end -->`).

> **Important path rule**: Always invoke `rulesctl.py` using `<skill_dir>/scripts/rulesctl.py`, where `<skill_dir>` is the installed root directory containing this `SKILL.md` file. Do **not** assume the current working directory (`CWD`) is the skill directory.

## Target Files

- **Global host rules** (`--host agy,claude,codex`):
  - `agy`: `~/.gemini/config/AGENTS.md`
  - `claude`: `~/.claude/CLAUDE.md`
  - `codex`: `~/.codex/AGENTS.md`
- **Project rules** (`--project PATH`, `--project-file AGENTS.md|CLAUDE.md|both`, default `AGENTS.md`):
  - `<PATH>/AGENTS.md` and/or `<PATH>/CLAUDE.md`

## Standard Conversation Workflow

Replace `<skill_dir>` below with the absolute path to this skill's root directory (on Windows PowerShell 5.1, use `uv run --no-project --python 3.11 python -B "<skill_dir>\scripts\rulesctl.py"`):

1. **List presets with characteristics and token footprint** before changing anything:
   ```bash
   python3 -B "<skill_dir>/scripts/rulesctl.py" list
   ```
2. **Present choices clearly to the user**: show each preset's `id`, `scope` (`global` or `project`), `token_estimate`, summary, and key characteristics so the user can pick the right preset and target host(s) or project path.
3. **Preview full preset text if requested**:
   ```bash
   python3 -B "<skill_dir>/scripts/rulesctl.py" show <preset-id>
   ```
4. **Check current status before mutating**:
   ```bash
   python3 -B "<skill_dir>/scripts/rulesctl.py" status --host agy,claude,codex
   python3 -B "<skill_dir>/scripts/rulesctl.py" status --project /path/to/repo
   ```
5. **Apply or switch the chosen preset** (always confirm target host(s) or project path with the user first; use `--dry-run` to preview):
   ```bash
   python3 -B "<skill_dir>/scripts/rulesctl.py" apply minimal-safe --host agy,claude,codex --dry-run
   python3 -B "<skill_dir>/scripts/rulesctl.py" apply minimal-safe --host agy,claude,codex
   python3 -B "<skill_dir>/scripts/rulesctl.py" apply project-strict --project /path/to/repo
   ```
6. **Remove a managed preset cleanly**:
   ```bash
   python3 -B "<skill_dir>/scripts/rulesctl.py" remove --host agy,claude,codex
   python3 -B "<skill_dir>/scripts/rulesctl.py" remove --project /path/to/repo
   ```
7. **Restore from a verified pre-mutation backup if needed**:
   ```bash
   python3 -B "<skill_dir>/scripts/rulesctl.py" restore --host agy
   ```

## Safety Guarantees

- **Byte-exact preservation of external content**: hand-written bytes outside `<!-- rules-manager:begin ... -->` .. `<!-- rules-manager:end -->` (including files without trailing newlines, whitespace-only files, and multiline CRLF sections) are never stripped or normalized on apply, switch, or remove.
- **Tamper & marker protection (exit code `4`)**: SHA-256 binds both the header `id` and block body, and any broken/unpaired `rules-manager:` marker aborts all mutations (`apply`, `remove`, `restore`) with exit code `4` and zero writes.
- **Concurrent-edit conflict protection (exit code `3`)**: mutating commands serialize via an advisory lock file (`~/.rules-manager/rules.lock`) and re-verify target and ledger snapshot SHA-256 hashes immediately before atomic temp-file replacement (plus Windows delete-eligibility lock preflight and symlink/hard-link refusal), preventing silent overwrites and mid-write truncation.
- **Zero-secret backup guard (exit code `5`)**: before copying an existing target file into `~/.rules-manager/backups/`, secret-like literals (token prefixes, JWTs, sensitive assignments, high-entropy credentials) are rejected with zero writes so secrets are never duplicated into backups.
- **All-target preflight & clean baselines**: multi-target runs validate every target before mutating any file; 0-byte existing files are restored to exact 0 bytes on `remove`; newly created files are deleted on `remove` when no external content was added; verified backups and baseline snapshots are stored under `~/.rules-manager/`.
- **JSON output**: pass `--json` (before or after the subcommand) for structured envelopes on both success and errors; pass `--user-home PATH` for isolated testing.
