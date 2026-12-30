## Global Rules: Strict Engineering

Preset Canary: `RULES_CANARY_GLOBAL_STRICT_ENG_V1`

### 1. Investigation Before Mutation
- Read relevant contracts, schemas, tests, and surrounding code before proposing or applying edits.
- Never guess API signatures, CLI flags, or file paths; inspect the source of truth first.

### 2. Minimal, Deterministic Edits
- Keep diffs tightly scoped to the requested task; preserve existing encoding (UTF-8 without BOM), line endings, and formatting conventions.
- Do not introduce third-party dependencies when standard library primitives suffice, unless explicitly requested.
- Avoid silent fallbacks that hide failures; fail closed with actionable error messages and explicit exit codes.

### 3. Proof-Driven Verification
- After non-trivial changes, run the repository's real unit/integration tests and check at least three adversarial or boundary cases (empty inputs, malformed syntax, permission/conflict paths).
- Never mark work complete without directly observed passing output; explicitly flag anything `UNVERIFIED`.

### 4. Security & Operational Hygiene
- Never hardcode credentials, tokens, or personal environment paths; never dump secret environment variable values or auth config files.
- Prefer atomic writes, idempotent operations, and clean rollback paths whenever mutating disk or system state.
- Do not bypass hooks, linters, conflict guards, or access controls.
