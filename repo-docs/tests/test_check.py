from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
CHECK_SCRIPT = SKILL_DIR / "scripts" / "check.py"

sys.path.insert(0, os.fspath(CHECK_SCRIPT.parent))
import check as chk  # noqa: E402


def write_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))


def run_git(repo: Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    r = subprocess.run(
        ["git", "-C", os.fspath(repo), *args],
        capture_output=True, text=True, encoding="utf-8", check=True, env=env,
    )
    return r.stdout.strip()


def run_cli(*args: str) -> tuple[int, str, str]:
    r = subprocess.run(
        [sys.executable, "-B", os.fspath(CHECK_SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8",
    )
    return r.returncode, r.stdout, r.stderr


VALID_VERIFY_TOML = """\
version = 1

[evidence]
dir = ".agents/evidence"
max_tail_lines = 40

[docs]
check_after_verify = true

[[checks]]
name = "unit-tests"
cmd = ["python3", "-m", "unittest", "discover", "-s", "tests"]
timeout_sec = 60
required = true
max_duration_ms = 30000
"""


def make_healthy_repo(root: Path, init_git: bool = True) -> str | None:
    write_lf(root / "pyproject.toml", '[project]\nname = "demo"\n')
    write_lf(root / "src" / "app.py", "def main():\n    return 0\n")
    write_lf(root / "tests" / "test_app.py", "def test_ok():\n    assert True\n")
    write_lf(root / ".agents" / "verify.toml", VALID_VERIFY_TOML)
    write_lf(root / "CLAUDE.md", "@AGENTS.md\n")

    sha = "deadbeef"
    if init_git:
        run_git(root, "init")
        run_git(root, "add", ".")
        run_git(root, "commit", "-m", "initial")
        sha = run_git(root, "rev-parse", "--short", "HEAD")

    write_lf(
        root / "AGENTS.md",
        f"""\
---
verified_at: {sha}
anchors:
  - pyproject.toml
  - src/**/*.py
---

# AGENTS.md

- Test command: `uv run pytest -q` or `python3 -m unittest`
- Entrypoint: `src/app.py` and [Design](docs/DESIGN.md)
- Evidence output: `.agents/evidence/` (gitignored)
- External ref: https://example.com/docs and `https://github.com/DestineG/skills`
- Non-paths: `WARN/FAIL`, `application/json`, `/api/v1/health`, `api/v1/users`, `client/server`, `web/mobile`, `frontend/backend`, `test/prod`, `CLI/脚本`, `docs/*.md`, `<repo>/src/x.py`, `DestineG/skills`
- Section link: [Commands](#agentsmd)

```bash
python3 scripts/not_a_real_file_inside_code_fence.py
```
""",
    )
    write_lf(
        root / "docs" / "DESIGN.md",
        f"""\
---
verified_at: "{sha}"
anchors: ["src/**/*.py"]
---

# DESIGN.md

Core module lives in `src/app.py` and tests in [test_app.py](../tests/test_app.py).
See also `pyproject.toml` and `.agents/verify.toml`.
""",
    )
    if init_git:
        run_git(root, "add", ".")
        run_git(root, "commit", "-m", "add docs")
        # Update verified_at to final commit so diff is 0
        sha2 = run_git(root, "rev-parse", "--short", "HEAD")
        for doc in (root / "AGENTS.md", root / "docs" / "DESIGN.md"):
            write_lf(doc, doc.read_text(encoding="utf-8").replace(sha, sha2))
        run_git(root, "add", "AGENTS.md", "docs/DESIGN.md")
        run_git(root, "commit", "-m", "pin verified_at")
        return run_git(root, "rev-parse", "--short", "HEAD")
    return None


class TestRepoDocsCheck(unittest.TestCase):
    def test_healthy_git_repo_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo"
            repo.mkdir()
            make_healthy_repo(repo, init_git=True)
            rc, out, err = run_cli("--repo", os.fspath(repo), "--json")
            self.assertEqual(rc, 0, f"stderr={err}\nout={out}")
            data = json.loads(out)
            self.assertEqual(data["summary"]["FAIL"], 0)
            self.assertEqual(data["summary"]["WARN"], 0)
            self.assertTrue(data["is_git"])

    def test_anchor_drift_warn_and_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo"
            repo.mkdir()
            make_healthy_repo(repo, init_git=True)
            # Modify 2 anchored files (< threshold 5 => WARN, rc=0)
            write_lf(repo / "src" / "a.py", "x = 1\n")
            write_lf(repo / "src" / "sub" / "b.py", "y = 2\n")
            # Modify unrelated file (should NOT count toward src/**/*.py anchor)
            write_lf(repo / "README.md", "# demo\n")
            run_git(repo, "add", ".")
            run_git(repo, "commit", "-m", "add 2 src files")

            rc, out, _ = run_cli("--repo", os.fspath(repo), "--drift-threshold", "5", "--json")
            self.assertEqual(rc, 0, out)
            data = json.loads(out)
            drift_warns = [c for c in data["checks"] if c["check"] == "drift" and c["level"] == "WARN"]
            self.assertTrue(len(drift_warns) >= 1, out)

            # With threshold 2 => FAIL (rc=1)
            rc2, out2, _ = run_cli("--repo", os.fspath(repo), "--drift-threshold", "2", "--json")
            self.assertEqual(rc2, 1, out2)
            data2 = json.loads(out2)
            drift_fails = [c for c in data2["checks"] if c["check"] == "drift" and c["level"] == "FAIL"]
            self.assertTrue(len(drift_fails) >= 1, out2)

    def test_broken_links_detected_without_false_positives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo"
            repo.mkdir()
            make_healthy_repo(repo, init_git=True)
            # Delete referenced file and add a broken markdown link
            (repo / "src" / "app.py").unlink()
            agents = repo / "AGENTS.md"
            write_lf(agents, agents.read_text(encoding="utf-8") + "\n- Broken: [NoSuch](docs/NOPE.md)\n")

            rc, out, _ = run_cli("--repo", os.fspath(repo), "--json")
            self.assertEqual(rc, 1, out)
            data = json.loads(out)
            link_fails = [c["message"] for c in data["checks"] if c["check"] == "links" and c["level"] == "FAIL"]
            self.assertTrue(any("src/app.py" in m for m in link_fails), link_fails)
            self.assertTrue(any("docs/NOPE.md" in m for m in link_fails), link_fails)
            # Must NOT flag normal commands, URLs, globs, MIME types, or fenced code paths
            self.assertFalse(any("not_a_real_file_inside_code_fence" in m for m in link_fails), link_fails)
            self.assertFalse(any("evidence" in m for m in link_fails), link_fails)
            self.assertFalse(any("WARN/FAIL" in m for m in link_fails), link_fails)
            self.assertFalse(any("example.com" in m for m in link_fails), link_fails)

    def test_line_budget_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo"
            repo.mkdir()
            make_healthy_repo(repo, init_git=False)
            # Exceed AGENTS.md 60-line budget (61 lines)
            write_lf(repo / "AGENTS.md", "\n".join(f"line {i}" for i in range(1, 62)) + "\n")
            # Exceed docs/DESIGN.md 120-line budget (121 lines)
            write_lf(repo / "docs" / "DESIGN.md", "\n".join(f"line {i}" for i in range(1, 122)) + "\n")

            rc, out, _ = run_cli("--repo", os.fspath(repo), "--json")
            self.assertEqual(rc, 1, out)
            data = json.loads(out)
            budget_fails = {c["target"] for c in data["checks"] if c["check"] == "line_budget" and c["level"] == "FAIL"}
            self.assertIn("AGENTS.md", budget_fails)
            self.assertIn("docs/DESIGN.md", budget_fails)

    def test_bad_verify_toml_rejected(self) -> None:
        bad_cases = [
            "not = [valid toml",
            "version = 2\n[[checks]]\nname = 't'\ncmd = ['true']\n",
            "version = 1\n",
            "version = 1\n[[checks]]\nname = 't'\n",
            "version = 1\n[[checks]]\ncmd = ['true']\n",
            "version = 1\n[[checks]]\nname = 't'\ncmd = ['true']\nmax_duration_ms = true\n",
            "version = 1\n[[checks]]\nname = 't'\ncmd = ['true']\nshell = 'yes'\n",
            "version = 1\n[[checks]]\nname = 't'\ncmd = ['true']\ncwd = 'no_such_dir'\n",
        ]
        for idx, content in enumerate(bad_cases):
            with self.subTest(case=idx):
                with tempfile.TemporaryDirectory() as td:
                    repo = Path(td) / "demo"
                    repo.mkdir()
                    make_healthy_repo(repo, init_git=False)
                    write_lf(repo / ".agents" / "verify.toml", content)
                    rc, out, _ = run_cli("--repo", os.fspath(repo), "--json")
                    self.assertEqual(rc, 1, f"case {idx} should fail: {out}")
                    data = json.loads(out)
                    self.assertTrue(
                        any(c["check"] == "verify_toml" and c["level"] == "FAIL" for c in data["checks"]),
                        out,
                    )

    def test_claude_md_bloat_warn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo"
            repo.mkdir()
            make_healthy_repo(repo, init_git=False)
            write_lf(repo / "CLAUDE.md", "\n".join(f"- duplicated rule {i}" for i in range(1, 36)) + "\n")
            rc, out, _ = run_cli("--repo", os.fspath(repo), "--json")
            self.assertEqual(rc, 0, out)
            data = json.loads(out)
            self.assertTrue(
                any(c["check"] == "claude_md" and c["level"] == "WARN" for c in data["checks"]),
                out,
            )

    def test_non_git_dir_graceful_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "nogit"
            repo.mkdir()
            make_healthy_repo(repo, init_git=False)
            rc, out, _ = run_cli("--repo", os.fspath(repo), "--json")
            self.assertEqual(rc, 0, out)
            data = json.loads(out)
            self.assertFalse(data["is_git"])
            self.assertEqual(data["summary"]["FAIL"], 0)
            self.assertTrue(any(c["check"] == "git" and c["level"] == "INFO" for c in data["checks"]), out)

    def test_invalid_repo_and_args_return_2(self) -> None:
        rc, _, _ = run_cli("--repo", os.fspath(Path(tempfile.gettempdir()) / "nonexistent_repo_docs_xyz_999"))
        self.assertEqual(rc, 2)
        rc2, _, _ = run_cli("--drift-threshold", "0")
        self.assertEqual(rc2, 2)

    def test_glob_match_globstar_semantics(self) -> None:
        self.assertTrue(chk.glob_match("src/app.py", "src/**/*.py"))
        self.assertTrue(chk.glob_match("src/a/b/app.py", "src/**/*.py"))
        self.assertTrue(chk.glob_match("src/a/b/app.py", "src/**"))
        self.assertFalse(chk.glob_match("other/app.py", "src/**/*.py"))
        self.assertTrue(chk.glob_match("SKILL.md", "**/SKILL.md"))
        self.assertTrue(chk.glob_match("foo/bar/SKILL.md", "**/SKILL.md"))
        self.assertTrue(chk.glob_match(".agents/verify.toml", ".agents/*.toml"))
        self.assertFalse(chk.glob_match("agents/verify.toml", ".agents/*.toml"))

    def test_empty_git_repo_and_unicode_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1) Empty git repo (0 commits) degrades gracefully
            empty_repo = Path(td) / "empty_git"
            empty_repo.mkdir()
            make_healthy_repo(empty_repo, init_git=False)
            run_git(empty_repo, "init")
            rc, out, _ = run_cli("--repo", os.fspath(empty_repo), "--json")
            self.assertEqual(rc, 0, out)
            data = json.loads(out)
            self.assertTrue(data["is_git"])
            self.assertIsNone(data["head"])
            self.assertEqual(data["summary"]["FAIL"], 0)

            # 2) Unicode filename anchor drift + custom evidence.dir ignored in links
            uni_repo = Path(td) / "uni"
            uni_repo.mkdir()
            make_healthy_repo(uni_repo, init_git=True)
            write_lf(
                uni_repo / ".agents" / "verify.toml",
                VALID_VERIFY_TOML.replace('.agents/evidence', '.agents/custom-ev'),
            )
            write_lf(uni_repo / "docs" / "说明.md", "# 说明\n")
            write_lf(
                uni_repo / "AGENTS.md",
                (uni_repo / "AGENTS.md").read_text(encoding="utf-8")
                + "- Unicode doc: `docs/说明.md` and custom dir `.agents/custom-ev/`\n",
            )
            write_lf(uni_repo / "src" / "模块.py", "x = 1\n")
            run_git(uni_repo, "add", ".")
            run_git(uni_repo, "commit", "-m", "add unicode module")

            rc2, out2, _ = run_cli("--repo", os.fspath(uni_repo), "--drift-threshold", "1", "--json")
            self.assertEqual(rc2, 1, out2)
            d2 = json.loads(out2)
            # Drift caught Unicode src/模块.py; links did NOT fail on docs/说明.md or .agents/custom-ev/
            self.assertTrue(
                any(c["check"] == "drift" and c["level"] == "FAIL" and "src/模块.py" in c["message"]
                    for c in d2["checks"]),
                out2,
            )
            self.assertFalse(
                any(c["check"] == "links" and c["level"] == "FAIL" for c in d2["checks"]),
                out2,
            )

    def test_frontmatter_errors_and_non_list_anchors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "fm"
            repo.mkdir()
            make_healthy_repo(repo, init_git=False)
            write_lf(repo / "AGENTS.md", "---\nverified_at: abc\n# missing close\n")
            rc, out, _ = run_cli("--repo", os.fspath(repo), "--json")
            self.assertEqual(rc, 1, out)
            d = json.loads(out)
            self.assertTrue(any(c["check"] == "frontmatter" and c["level"] == "FAIL" for c in d["checks"]))

            write_lf(repo / "AGENTS.md", "---\nverified_at: abc\nanchors: src/**\n---\n# OK\n")
            rc2, out2, _ = run_cli("--repo", os.fspath(repo), "--json")
            self.assertEqual(rc2, 0, out2)
            d2 = json.loads(out2)
            self.assertTrue(any(c["check"] == "frontmatter" and c["level"] == "WARN" for c in d2["checks"]))

    def test_skill_package_hygiene_and_template_schema(self) -> None:
        # All files in repo-docs must be UTF-8 without BOM and LF only
        for p in SKILL_DIR.rglob("*"):
            if p.is_dir() or "__pycache__" in p.parts:
                continue
            raw = p.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {p}")
            self.assertNotIn(b"\r", raw, f"CR found in {p}")
            raw.decode("utf-8")

        # SKILL.md frontmatter description <= 250 chars
        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        fm, _, err = chk.parse_frontmatter(skill_text)
        self.assertIsNone(err)
        self.assertIsNotNone(fm)
        assert fm is not None
        self.assertEqual(fm.get("name"), "repo-docs")
        desc = str(fm.get("description", ""))
        self.assertTrue(10 <= len(desc) <= 250, f"description length={len(desc)}")

        # verify.toml.tmpl must pass schema validation in a repo
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "tmpl_test"
            repo.mkdir()
            write_lf(repo / ".agents" / "verify.toml", (SKILL_DIR / "templates" / "verify.toml.tmpl").read_text("utf-8"))
            results: list[chk.CheckResult] = []
            chk.check_verify_toml(repo, results)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].level, "OK", results)


if __name__ == "__main__":
    unittest.main()
