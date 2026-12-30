# Post-Approval Landing & Registration Contract

Load this reference **only after** the user explicitly approves specific proposal IDs at the Stage 3 User Gate. Unselected items receive zero changes.

## 1. Pre-Landing Baseline Check

Before mutating any approved target:
1. Re-verify target file existence and byte-exact SHA-256 (for every approved target: `SKILL.md`, scripts, references, presets, or `catalog.toml`) immediately before editing. If a required baseline is missing or drifted from the proposal baseline, **STOP** and report before editing.
2. Lock scope strictly to the approved IDs, target files, and explicit exclusions.

## 2. Per-Owner Landing & Authoritative Validation

Delegate deterministic validation to the authoritative owner CLI — **never** duplicate `skill-hub`, `rules-manager`, or `repo-docs` schemas in ad-hoc checks.

| Owner | Landing Steps | Authoritative Validation |
|---|---|---|
| **P — Project** | Edit only the approved **owned** repo (`.agents/verify.toml`, `docs/*`, tests, CI). Use `repo-docs` workflows when managing `AGENTS.md`/`docs/*`. Never auto-write third-party OSS repos. | Target repo's test suite + `repo-docs/scripts/check.py --repo <target>` (if applicable). |
| **R — Rules** | Edit/create `skills/rules-manager/presets/<id>.md` + `presets.toml`. Prune redundant instructions first; keep `scope`, `token_estimate`, and `canary` accurate. | `rulesctl.py` `--dry-run` in isolated `--user-home` + `rules-manager` unit tests. |
| **S — Skill** | Create/amend `skills/<name>/` following the Skill Quality Bar (§3 below). | Skill's full unit tests + `verify` adversarial inputs (>= 3 cases). |
| **B — Bundle** | `own`: author `skill-bundle.toml` v1 (`[[skills]]`, `[[mcp_servers]]`, env var names only, `smoke_expect_tool`). `third_party`: no blind fork; record exact lowercase 40-hex `commit`, confirm zero `[build]`, zero disallowed `stdio`, and `--apply-third-party --confirm-sha <40hex>` on update. | Isolated `shub catalog --catalog <tmp> --json` + sandboxed `shub install` + `shub doctor` (run `--mcp-smoke` only on reviewed configs because it executes live servers). |

## 3. Compact Skill Quality Bar (For `S` Creations & Upgrades)

- **Trigger-first frontmatter**: `description` states *what it does*, *when to use it*, and *when NOT to use it*; stays dormant on unrelated coding turns.
- **Progressive disclosure**: Keep `SKILL.md` lean (`<= 120` lines hub); move checklists/templates to `references/` loaded on demand.
- **Self-contained & clean**: UTF-8 without BOM, LF line endings, pure Python 3.11+ stdlib for helper scripts where possible, explicit path rule (`<skill_dir>/...`), concise Gotchas / failure-mode guardrails.
- **Zero secrets**: Env var names only; never embed tokens, cookies, API keys, or local absolute host paths inside distributable files.

## 4. Scoped-Path Git Discipline

Multi-skill repositories (such as `DestineG/skills`) may contain unrelated uncommitted or pre-staged changes.
- **ALWAYS** stage strictly approved paths:
  ```bash
  git add -- <approved-path-1> <approved-path-2>
  ```
- **NEVER** run `git add -A` or `git add .` across a dirty multi-skill tree.
- Before any authorized commit, compare `git diff --cached --name-only --no-renames -z` against the exact approved path set. If any unrelated pre-staged path exists, **STOP**, preserve the user's index, and report it. Never `git commit` or `git push` unless explicitly authorized.

## 5. Publish-Before-Register Sequence (Catalog Hygiene)

`shub install --dev` skips Git resolution and `shub catalog --json` does not fetch remotes; patching production `catalog.toml` before pushing the source repo produces broken remote references. Follow this exact order:

```text
1. Author & verify asset locally inside its owner repo (report any omitted/waived check as UNVERIFIED)
2. Validate against a temporary local catalog using real shub:
     - When owner-repo commits are not yet authorized, copy the approved subtree into a disposable
       temp Git snapshot (<tmp>/fixture-repo), commit inside <tmp>, and point a temp file:// catalog there
     - Run: shub catalog --catalog <tmp.toml> --json
     - Run isolated --user-home & --hub-home across the capability's effective supported-host matrix
       (default agy,claude,codex; or restricted hosts per contract) on supported OSes, and on any
       unsupported OS verify install rejection (exit 2, zero residue) + bootstrap skip (REJECT-VERIFIED):
         install -> doctor --json -> revert --yes (confirm zero residue)
     - Delete <tmp> cleanly
3. [If publishing authorized] Scoped commit & push source repo FIRST
4. Verify remote revision & complete subtree exist on GitHub
5. Update production skill-hub/catalog.toml (portable https:// URL, preserve platforms if OS-restricted,
   default_bootstrap = false unless user requested otherwise, exact 40-hex commit & no ref for third_party)
6. Run shub catalog --json on production catalog.toml + verify existing bootstrap defaults unchanged
```

If remote publication is **not yet authorized**, stop cleanly after Step 2 and present the validated catalog snippet in your report for later registration.

## 6. Hard Non-Interference & Zero-Secrets Invariants

- **Never bypass `skill-hub` or `rules-manager`**: Do not hand-edit `~/.gemini/config/*`, `~/.claude.json`, `~/.claude/CLAUDE.md`, `~/.claude/skills/*`, `~/.codex/*`, `~/.agents/skills/*`, `~/.skill-hub/*`, or `~/.rules-manager/*`.
- **Never read or print credentials**: Do not inspect `~/.claude.json` or print secret environment variable values.
- **Separate execution gates**: Source edit, catalog registration, git push, live host installation (`shub install`), rule activation (`rulesctl.py apply`), and scheduled jobs each require explicit user authorization.
