"""Git & read-only GitHub adapter enforcing the Experiment Branch Contract (G2, D2)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Sequence

from colab_ml_runner.adapters.common import build_clean_env
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import redact_and_truncate_tail, redact_argv, validate_exp_branch
from colab_ml_runner.observability import STDERR_TAIL_MAX_BYTES, get_current_observer, infer_tool_and_op

if TYPE_CHECKING:
    from colab_ml_runner.observability import RunObserver


@dataclass(frozen=True)
class GitSnapshotInfo:
    sha: str
    short: str
    branch: str
    dirty: bool
    patch_path: Path | None
    patch_sha256: str | None


class GitAdapter:
    """Runs `git` directly and read-only `gh` ONLY for opt-in exp/* branch push owner checks.

    Hard rules (G2 / D2):
    - NEVER invokes `gh pr` (no create, no merge, no view).
    - NEVER pushes by default; opt-in push requires `exp/*` branch + verified owner/fork.
    - NEVER uses `--force` on non-`exp/*` branches.
    """

    def __init__(
        self,
        repo_dir: Path | str | None = None,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        observer: "RunObserver | None" = None,
    ) -> None:
        self.repo_dir = Path(repo_dir) if repo_dir is not None else Path.cwd()
        self._runner = runner
        self._observer = observer

    def _run(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float = 60.0,
        binary: bool = False,
    ) -> subprocess.CompletedProcess:
        env = build_clean_env({"GH_PROMPT_DISABLED": "1"})
        obs = self._observer if self._observer is not None else get_current_observer()
        tool, op = infer_tool_and_op(argv)
        t0 = time.monotonic()
        try:
            if binary:
                proc = self._runner(
                    list(argv),
                    cwd=str(self.repo_dir),
                    capture_output=True,
                    timeout=timeout_s,
                    env=env,
                    check=False,
                )
            else:
                proc = self._runner(
                    list(argv),
                    cwd=str(self.repo_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_s,
                    env=env,
                    check=False,
                )
        except FileNotFoundError as exc:
            dur_ms = (time.monotonic() - t0) * 1000.0
            if obs is not None:
                obs.record_subproc(
                    tool=tool,
                    op=op,
                    argv=argv,
                    dur_ms=dur_ms,
                    rc=None,
                    ok=False,
                    err_class=ErrorClass.UNKNOWN.value,
                    retryable=False,
                    stderr=str(exc),
                )
            raise RunnerError(
                ErrorClass.UNKNOWN,
                f"Executable not found: {argv[0]}",
                exit_code=ExitCode.UNKNOWN,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            dur_ms = (time.monotonic() - t0) * 1000.0
            raw_stderr = exc.stderr if exc.stderr is not None else exc.output
            stderr_tail = redact_and_truncate_tail(raw_stderr, max_bytes=STDERR_TAIL_MAX_BYTES)
            if obs is not None:
                obs.record_subproc(
                    tool=tool,
                    op=op,
                    argv=argv,
                    dur_ms=dur_ms,
                    rc=None,
                    ok=False,
                    err_class=ErrorClass.TRANSIENT.value,
                    retryable=True,
                    stderr=raw_stderr,
                    meta={"timeout_s": timeout_s, "timed_out": True},
                )
            red_head = " ".join(redact_argv(argv[:4]))
            raise RunnerError(
                ErrorClass.TRANSIENT,
                f"Command timed out after {timeout_s:.0f}s ({red_head})",
                exit_code=ExitCode.TRANSIENT,
                retryable=True,
                details={"timeout_s": timeout_s, "stderr_tail": stderr_tail} if stderr_tail else {"timeout_s": timeout_s},
            ) from exc

        dur_ms = (time.monotonic() - t0) * 1000.0
        if proc.returncode != 0:
            err_msg = (
                proc.stderr.decode("utf-8", errors="replace")
                if isinstance(proc.stderr, bytes)
                else (proc.stderr or proc.stdout or "")
            ).strip()
            if obs is not None:
                obs.record_subproc(
                    tool=tool,
                    op=op,
                    argv=argv,
                    dur_ms=dur_ms,
                    rc=proc.returncode,
                    ok=False,
                    err_class=ErrorClass.UNKNOWN.value,
                    retryable=False,
                    stderr=err_msg,
                )
            raise RunnerError(
                ErrorClass.UNKNOWN,
                f"Command failed ({' '.join(redact_argv(argv[:4]))}): {err_msg}",
                exit_code=ExitCode.UNKNOWN,
            )
        if obs is not None:
            obs.record_subproc(
                tool=tool,
                op=op,
                argv=argv,
                dur_ms=dur_ms,
                rc=0,
                ok=True,
                stderr=proc.stderr,
            )
        return proc

    def current_branch(self) -> str:
        proc = self._run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
        return proc.stdout.strip()

    def head_sha(self) -> str:
        proc = self._run(["git", "rev-parse", "HEAD"])
        return proc.stdout.strip()

    def is_dirty(self) -> bool:
        proc = self._run(["git", "status", "--porcelain"])
        return bool(proc.stdout.strip())

    def create_exp_branch(self, task: str) -> str:
        date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
        branch = f"exp/{task}-{date_tag}"
        validate_exp_branch(branch)
        self._run(["git", "switch", "-c", branch])
        return branch

    def capture_dirty_patch(self, out_path: Path) -> str:
        proc = self._run(["git", "diff", "HEAD"])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        content_bytes = proc.stdout.encode("utf-8")
        out_path.write_bytes(content_bytes)
        return hashlib.sha256(content_bytes).hexdigest()

    def preflight_check(
        self,
        *,
        task: str,
        allow_dirty: bool = False,
        create_branch: bool = False,
        patch_dir: Path | None = None,
        dry_run: bool = False,
    ) -> GitSnapshotInfo:
        """Enforce G2 exp-branch and clean-tree guardrails.

        When ``dry_run=True``, NEVER mutates git branches (skips ``git switch -c`` while still validating
        the candidate ``exp/*`` branch name) and writes any ``dirty.patch`` only into the caller-supplied
        ephemeral ``patch_dir``.
        """
        branch = self.current_branch()
        if not branch.startswith("exp/"):
            if create_branch:
                if dry_run:
                    date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
                    branch = f"exp/{task}-{date_tag}"
                    validate_exp_branch(branch)
                else:
                    branch = self.create_exp_branch(task)
            else:
                validate_exp_branch(branch)
        else:
            validate_exp_branch(branch)

        dirty = self.is_dirty()
        patch_path: Path | None = None
        patch_sha256: str | None = None

        if dirty:
            if not allow_dirty:
                raise RunnerError(
                    ErrorClass.GUARDRAIL,
                    "Working tree has uncommitted changes. Commit them or pass --allow-dirty.",
                    exit_code=ExitCode.GUARDRAIL,
                )
            target_dir = patch_dir or (self.repo_dir / ".mlr_tmp")
            patch_path = target_dir / "dirty.patch"
            patch_sha256 = self.capture_dirty_patch(patch_path)

        sha = self.head_sha()
        return GitSnapshotInfo(
            sha=sha,
            short=sha[:12],
            branch=branch,
            dirty=dirty,
            patch_path=patch_path,
            patch_sha256=patch_sha256,
        )

    def create_archive(self, dest_tar: Path) -> str:
        """Create a deterministic tar archive of HEAD via `git archive` and return its sha256."""
        dest_tar.parent.mkdir(parents=True, exist_ok=True)
        proc = self._run(["git", "archive", "--format=tar", "HEAD"], binary=True, timeout_s=120.0)
        raw_bytes = proc.stdout if isinstance(proc.stdout, bytes) else proc.stdout.encode("utf-8")
        dest_tar.write_bytes(raw_bytes)
        return hashlib.sha256(raw_bytes).hexdigest()

    def diff_name_only(self, base_sha: str, head_sha: str = "HEAD") -> list[str]:
        """Return sorted repo-relative POSIX paths modified between *base_sha* and *head_sha*."""
        proc = self._run(["git", "diff", "--name-only", f"{base_sha}..{head_sha}"], timeout_s=60.0)
        files = [line.strip().replace("\\", "/") for line in (proc.stdout or "").splitlines() if line.strip()]
        return sorted(set(files))

    def diff_commits(self, base_sha: str, head_sha: str = "HEAD") -> str:
        """Return unified git diff text between *base_sha* and *head_sha*."""
        proc = self._run(["git", "diff", f"{base_sha}..{head_sha}"], timeout_s=60.0)
        return proc.stdout or ""

    def is_ancestor(self, ancestor_sha: str, descendant_sha: str = "HEAD") -> bool:
        """Return True if *ancestor_sha* is an ancestor of *descendant_sha*."""
        try:
            self._run(["git", "merge-base", "--is-ancestor", ancestor_sha, descendant_sha], timeout_s=30.0)
            return True
        except RunnerError:
            return False

    def verify_repo_owner_for_push(self) -> dict[str, str]:
        """Read-only `gh` owner verification before allowing `git push -u origin exp/...`."""
        repo_proc = self._run(["gh", "repo", "view", "--json", "nameWithOwner,isFork,owner"])
        user_proc = self._run(["gh", "api", "user", "--jq", ".login"])
        repo_info = json.loads(repo_proc.stdout)
        login = user_proc.stdout.strip()
        owner_field = repo_info.get("owner") or {}
        owner_login = owner_field.get("login", "") if isinstance(owner_field, dict) else str(owner_field)

        if not login or owner_login.lower() != login.lower():
            raise RunnerError(
                ErrorClass.GUARDRAIL,
                f"Refusing to push: repository owner '{owner_login}' does not match authenticated user '{login}'.",
                exit_code=ExitCode.GUARDRAIL,
                details={"owner": owner_login, "login": login, "repo": repo_info.get("nameWithOwner")},
            )
        return {"owner": owner_login, "login": login, "repo": str(repo_info.get("nameWithOwner", ""))}

    def push_exp_branch(self, branch: str) -> dict[str, str]:
        """Opt-in push of an `exp/*` branch after verifying repo ownership (never touches non-exp)."""
        validate_exp_branch(branch)
        owner_info = self.verify_repo_owner_for_push()
        self._run(["git", "push", "-u", "origin", branch], timeout_s=120.0)
        return {"pushed_branch": branch, **owner_info}
