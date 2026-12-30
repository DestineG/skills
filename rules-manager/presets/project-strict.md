## Project Rules: Strict

Preset Canary: `RULES_CANARY_PROJECT_STRICT_V1`

### 1. Contract & Schema Discipline
- Treat frozen specs, schemas, CLI contracts, and public interfaces as authoritative; update documentation and tests alongside any contract change.
- Reject unknown or malformed configuration keys explicitly rather than ignoring them silently.

### 2. Code Quality & Architecture
- Keep modules cohesive with clear ownership boundaries and explicit error handling; avoid swallowing exceptions or masking partial failures.
- Ensure file mutations are atomic where feasible and safe on both POSIX and Windows filesystems.

### 3. Verification Gate
- Run unit and integration suites cleanly before handoff; test boundary conditions (empty files, missing dependencies, external conflicts, and rollback paths).
- Do not leave temporary scratch files, build artifacts, or stray processes in the repository working tree.

### 4. Security & Git Hygiene
- Never embed credentials, access tokens, or private keys in code, fixtures, logs, or configs.
- Do not run destructive git commands (`reset --hard`, `push --force`, `clean -fd`) unless explicitly instructed by the user.
