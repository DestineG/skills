"""G2, D2, R5 & static checks: git/exp-branch guardrails, path isolation, secret redaction."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from colab_ml_runner.adapters.git import GitAdapter
from colab_ml_runner.errors import ExitCode, RunnerError
from colab_ml_runner.guards import (
    redact_env,
    redact_text_secrets,
    validate_drive_path,
    validate_exp_branch,
    validate_vm_path,
)

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "colab_ml_runner"


def _mk_runner(responses: dict[tuple[str, ...], tuple[int, str | bytes, str]]) -> tuple[list[list[str]], Any]:
    calls: list[list[str]] = []

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append(list(argv))
        key = tuple(argv)
        if key not in responses:
            raise AssertionError(f"Unexpected command: {argv}")
        rc, out, err = responses[key]
        if isinstance(out, bytes):
            return subprocess.CompletedProcess(argv, rc, stdout=out, stderr=err.encode("utf-8"))
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr=err)

    return calls, _run


def test_rejects_non_exp_branch(tmp_path: Path) -> None:
    calls, runner = _mk_runner({("git", "rev-parse", "--abbrev-ref", "HEAD"): (0, "main\n", "")})
    git = GitAdapter(tmp_path, runner=runner)
    with pytest.raises(RunnerError) as exc:
        git.preflight_check(task="bench", allow_dirty=False, create_branch=False)
    assert exc.value.exit_code == ExitCode.GUARDRAIL
    assert not any("pr" in c for c in calls)


def test_dirty_tree_rejected_unless_allow_dirty_generates_patch_and_sha(tmp_path: Path) -> None:
    base_responses = {
        ("git", "rev-parse", "--abbrev-ref", "HEAD"): (0, "exp/bench-20261205\n", ""),
        ("git", "status", "--porcelain"): (0, " M train.py\n", ""),
        ("git", "diff", "HEAD"): (0, "diff --git a/train.py b/train.py\n+print('hi')\n", ""),
        ("git", "rev-parse", "HEAD"): (0, "abcdef1234567890abcdef1234567890abcdef12\n", ""),
    }
    _, runner1 = _mk_runner(base_responses)
    git1 = GitAdapter(tmp_path, runner=runner1)
    with pytest.raises(RunnerError) as exc:
        git1.preflight_check(task="bench", allow_dirty=False)
    assert exc.value.exit_code == ExitCode.GUARDRAIL

    calls2, runner2 = _mk_runner(base_responses)
    git2 = GitAdapter(tmp_path, runner=runner2)
    info = git2.preflight_check(task="bench", allow_dirty=True, patch_dir=tmp_path / "patches")
    assert info.dirty is True
    assert info.patch_path is not None and info.patch_path.is_file()
    assert info.patch_sha256 is not None and len(info.patch_sha256) == 64
    assert not any(c[:2] == ["gh", "pr"] for c in calls2)


def test_push_only_exp_branch_with_owner_check(tmp_path: Path) -> None:
    # 1. Non-exp branch rejected before calling gh/git
    calls_bad, runner_bad = _mk_runner({})
    git_bad = GitAdapter(tmp_path, runner=runner_bad)
    with pytest.raises(RunnerError) as exc:
        git_bad.push_exp_branch("main")
    assert exc.value.exit_code == ExitCode.GUARDRAIL
    assert calls_bad == []

    # 2. Mismatched owner rejected
    _, runner_other = _mk_runner(
        {
            ("gh", "repo", "view", "--json", "nameWithOwner,isFork,owner"): (
                0,
                json.dumps({"nameWithOwner": "otherorg/repo", "isFork": False, "owner": {"login": "otherorg"}}),
                "",
            ),
            ("gh", "api", "user", "--jq", ".login"): (0, "alice\n", ""),
        }
    )
    git_other = GitAdapter(tmp_path, runner=runner_other)
    with pytest.raises(RunnerError) as exc2:
        git_other.push_exp_branch("exp/test-20261205")
    assert exc2.value.exit_code == ExitCode.GUARDRAIL

    # 3. Matching owner succeeds and NEVER calls `gh pr`
    calls_ok, runner_ok = _mk_runner(
        {
            ("gh", "repo", "view", "--json", "nameWithOwner,isFork,owner"): (
                0,
                json.dumps({"nameWithOwner": "alice/repo", "isFork": True, "owner": {"login": "alice"}}),
                "",
            ),
            ("gh", "api", "user", "--jq", ".login"): (0, "alice\n", ""),
            ("git", "push", "-u", "origin", "exp/test-20261205"): (0, "", ""),
        }
    )
    git_ok = GitAdapter(tmp_path, runner=runner_ok)
    res = git_ok.push_exp_branch("exp/test-20261205")
    assert res["pushed_branch"] == "exp/test-20261205"
    assert not any(c[:2] == ["gh", "pr"] for c in calls_ok)


def test_path_and_secret_guardrails() -> None:
    with pytest.raises(RunnerError):
        validate_vm_path("/content/drive/MyDrive/x")
    with pytest.raises(RunnerError):
        validate_vm_path("/content/mlr/../secret")
    with pytest.raises(RunnerError):
        validate_drive_path("random_dir/foo")
    with pytest.raises(RunnerError):
        validate_drive_path("outputs/../evil")
    validate_drive_path("outputs/task-H100-1234567890ab")
    validate_exp_branch("exp/ok-1")

    redacted = redact_env({"HF_TOKEN": "hf_abc", "API_KEY": "k1", "MY_PASSWORD": "p", "MY_SECRET": "s", "NORMAL": "v"})
    assert redacted == {"HF_TOKEN": "***", "API_KEY": "***", "MY_PASSWORD": "***", "MY_SECRET": "***", "NORMAL": "v"}
    assert "hf_abc" not in redact_text_secrets("HF_TOKEN=hf_abc python run.py", {"HF_TOKEN": "hf_abc"})


def test_static_rules_no_drivemount_no_gh_pr_no_cross_skill_imports() -> None:
    import ast

    for py_file in SRC_ROOT.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert "drivemount" not in text, f"Forbidden drivemount in {py_file}"
        assert "gh pr create" not in text, f"Forbidden gh pr create in {py_file}"
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("colab_operator", "colab_drive_bridge")), f"Forbidden import in {py_file}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(("colab_operator", "colab_drive_bridge")), f"Forbidden import in {py_file}"
