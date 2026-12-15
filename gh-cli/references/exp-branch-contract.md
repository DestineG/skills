# Experiment Branch Contract (`exp/*`)

Authoritative git and GitHub (`gh`) contract for automated benchmark, evaluation, and training runs (such as `colab-ml-runner`).

## 1. Branch & Working Tree Rules

1. **Isolated Experiment Branch (`exp/*`)**:
   - All automated experiment runs MUST execute on a branch matching `exp/*` (recommended format: `exp/<task>-<yyyymmdd>`).
   - Create one cleanly before running:
     ```powershell
     git switch -c exp/<task>-<yyyymmdd>
     ```
   - Non-`exp/*` branches (`main`, `master`, `dev`, `release/*`, or any upstream PR branch) MUST be rejected by automated runners unless an explicit branch-creation flag (e.g., `--create-branch`) switches to `exp/*` first.

2. **Clean Working Tree (Default) & Dirty Patch Capture**:
   - Check working tree state:
     ```powershell
     git status --porcelain
     ```
   - By default, output MUST be empty. Uncommitted changes abort preflight.
   - If the user explicitly opts in via `--allow-dirty`:
     - Capture the diff against `HEAD` into a patch file (e.g., `dirty.patch`),
     - Compute its SHA-256 (`patch_sha256`), and
     - Record `dirty: true` and `patch_sha256` in run metadata (`run_state.json` and `manifest.json`).

3. **Commit Pinning & Code Snapshot**:
   - Resolve the exact commit SHA:
     ```powershell
     git rev-parse HEAD
     ```
   - Create an immutable local archive for upload to Google Drive:
     ```powershell
     git archive --format=tar HEAD -o code.tar
     ```
   - Compress (e.g., `zstd`) and record the archive SHA-256 alongside `runs/<task>-<commit12>/code/code-<commit12>.tar.zst`.

## 2. Default No-Push Policy (Decision D2)

- **Default: NO `git push`.** Automated runs MUST NOT push `exp/*` branches to any remote by default. Reproducibility is guaranteed by the Drive code snapshot (`code-<commit12>.tar.zst` + `.sha256`), `plan.toml`, and `manifest.json`.
- **Opt-In Push (`--push-branch`)**: Allowed ONLY when explicitly requested by the user AND all of the following checks pass:
  1. Current branch matches `exp/*`.
  2. Authenticated GitHub user matches the target repository owner (personal repo or user's own fork).
  3. Push target is `origin` (never `upstream`):
     ```powershell
     git push -u origin exp/<task>-<yyyymmdd>
     ```
  4. If force-updating an `exp/*` branch is ever necessary, ONLY `--force-with-lease` is permitted (never raw `--force`).

### Owner Verification (Read-Only `gh` Check)

Before executing an opt-in push, verify repo ownership using PowerShell 5.1 safe JSON parsing:

```powershell
$env:GH_PROMPT_DISABLED = '1'
$env:GIT_TERMINAL_PROMPT = '0'
$env:NO_COLOR = '1'

gh auth status
if ($LASTEXITCODE -ne 0) { throw "gh is not authenticated" }

$rawLogin = gh api user --jq .login
if ($LASTEXITCODE -ne 0 -or -not $rawLogin) { throw "Failed to query gh user" }
$login = "$rawLogin".Trim()

cmd /c "gh repo view --json nameWithOwner,isFork,owner > ""$env:TEMP\gh_repo.json"""
if ($LASTEXITCODE -ne 0) { throw "Failed to inspect repo" }

$repo = Get-Content -Raw -Encoding UTF8 "$env:TEMP\gh_repo.json" | ConvertFrom-Json
if ($repo.owner.login -ne $login) {
    throw "GUARDRAIL: Refusing to push to $($repo.nameWithOwner) (owner '$($repo.owner.login)' != '$login')"
}
```

> Note: `gh` is used strictly read-only in automated pipelines (`gh auth status`, `gh repo view --json`, `gh api user`).

## 3. Forbidden Commands in Automated Runs

Automated benchmark, training, and orchestration scripts MUST NEVER execute any of the following:

| Category | Forbidden Commands / Patterns | Reason |
|---|---|---|
| Pull Requests | `gh pr create`, `gh pr edit`, `gh pr comment`, `gh pr review`, `gh pr merge`, `gh pr close` | External side effects; risk of polluting upstream PRs |
| Upstream / Protected Pushes | `git push upstream ...`, pushing to any non-`exp/*` branch (`main`, `master`, upstream PR branch) | Risk of mutating shared or upstream history |
| Force Push | `git push --force` / `-f` on any non-`exp/*` branch (and raw `--force` even on `exp/*`; use `--force-with-lease` only) | Destructive history rewrite |
| Public / Destructive Repo Ops | `gh repo create --public`, `gh repo delete`, `gh release create`, `gh release delete` | Irreversible or publicly visible mutations |
| Third-Party Interactions | `gh issue create`, `gh issue comment`, `gh issue close` on third-party repos | Unsolicited external noise |
| Interactive Flows | `gh auth login`, interactive pagers, credential prompts | Hangs unattended background jobs |

## 4. Non-Interactive Environment Variables

Set these in the subprocess environment for all automated `gh` and `git` calls on Windows PowerShell 5.1:

```powershell
$env:GH_PROMPT_DISABLED = '1'     # Fail fast instead of prompting interactively
$env:GIT_TERMINAL_PROMPT = '0'    # Prevent git credential/username prompts
$env:NO_COLOR = '1'               # Clean machine-parseable output
```

> Note: Do **not** set `GH_PAGER='cat'` on Windows (`cat` is only a PowerShell alias, not a native executable `gh.exe` can launch). `gh` automatically disables paging when stdout is not a TTY; if an explicit override is needed, set `$env:GH_PAGER = ''`.

When operating behind a local HTTP/HTTPS proxy:

```powershell
$env:HTTPS_PROXY = 'http://127.0.0.1:<port>'
$env:HTTP_PROXY  = 'http://127.0.0.1:<port>'
$env:NO_PROXY    = 'localhost,127.0.0.1,::1'
```

Determine login status strictly via exit code (`gh auth status`; `$LASTEXITCODE -eq 0`), never by parsing localized or colorized prose.

## 5. Windows PowerShell 5.1 Safe Patterns

Windows PowerShell 5.1 strips or mangles nested quotes when passing arguments to native binaries (`gh.exe`, `git.exe`) and does not support `&&` / `||` command chaining.

1. **No `&&` / `||`**: Separate commands with `;` or newlines and explicitly check `$LASTEXITCODE`.
2. **Preserve raw UTF-8 bytes when redirecting JSON (avoid PS 5.1 `>` transcoding & complex inline `--jq`)**:
   PowerShell 5.1 `>` decodes `gh.exe` stdout through the console code page and writes UTF-16LE, which corrupts non-ASCII characters (e.g., Chinese PR titles) and breaks Python `open(..., encoding='utf-8')`. Use `cmd /c "gh ... > file.json"` to write raw UTF-8 bytes directly, then parse with `Get-Content -Raw -Encoding UTF8 | ConvertFrom-Json` or Python:
   ```powershell
   # Inspect a PR safely
   cmd /c "gh pr view 123 --json number,title,headRefName,baseRefName,state > ""$env:TEMP\pr_123.json"""
   if ($LASTEXITCODE -ne 0) { throw "gh pr view failed" }
   $pr = Get-Content -Raw -Encoding UTF8 "$env:TEMP\pr_123.json" | ConvertFrom-Json

   # Compare commits/branches safely
   cmd /c "gh api repos/{owner}/{repo}/compare/$($pr.baseRefName)...$($pr.headRefName) > ""$env:TEMP\compare.json"""
   if ($LASTEXITCODE -ne 0) { throw "gh api compare failed" }
   $cmp = Get-Content -Raw -Encoding UTF8 "$env:TEMP\compare.json" | ConvertFrom-Json
   $cmp.files | Select-Object filename, status, additions, deletions
   ```
3. **Python subprocess / raw UTF-8 file parsing (recommended for automation & non-ASCII text)**:
   ```powershell
   # Option A: invoke gh directly from Python (no shell redirection or quote-stripping issues)
   python -c "import json, subprocess; r = subprocess.run(['gh', 'api', 'repos/{owner}/{repo}/compare/main...HEAD'], capture_output=True, text=True, encoding='utf-8', check=True); d = json.loads(r.stdout); print(d['status'], len(d['files']))"

   # Option B: read raw UTF-8 file captured via cmd /c
   cmd /c "gh api repos/{owner}/{repo}/compare/main...HEAD > ""$env:TEMP\compare.json"""
   if ($LASTEXITCODE -eq 0) {
       python -c "import json, sys; d = json.load(open(sys.argv[1], encoding='utf-8')); print(d['status'], len(d['files']))" "$env:TEMP\compare.json"
   }
   ```
4. **Multi-line text**: Always use `--body-file <path>` instead of inline `--body "..."`.
