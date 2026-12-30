"""Sandbox tests for verify/scripts/evidence.py.

Run: python -m unittest discover -s <repo>/verify/tests -v
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("evidence", SKILL_DIR / "scripts" / "evidence.py")
evidence = importlib.util.module_from_spec(_spec)
sys.modules["evidence"] = evidence
_spec.loader.exec_module(evidence)

PY = sys.executable
HAS_GIT = shutil.which("git") is not None


def toml_list(*items: str) -> str:
    return "[" + ", ".join(json.dumps(i) for i in items) + "]"


def py_cmd(code: str) -> str:
    """TOML array literal running `python -c code`."""
    return toml_list(PY, "-c", code)


class Repo:
    def __init__(self, git: bool = False):
        self.root = Path(tempfile.mkdtemp(prefix="verify-test-"))
        self.git = git
        if git:
            self.run_git("init", "-q")
            (self.root / "src").mkdir()
            (self.root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            self.run_git("add", ".")
            self.run_git("commit", "-q", "-m", "init")

    def run_git(self, *args: str) -> str:
        r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main",
                            *args], cwd=self.root, capture_output=True, text=True, check=True)
        return r.stdout.strip()

    def write_config(self, body: str) -> None:
        d = self.root / ".agents"
        d.mkdir(exist_ok=True)
        (d / "verify.toml").write_text(body, encoding="utf-8")

    def evidence(self, *args: str) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = evidence.main(["--repo", str(self.root), *args])
        return rc, buf.getvalue()

    def evidence_json(self, *args: str) -> tuple[int, dict]:
        rc, out = self.evidence("--json", *args)
        return rc, json.loads(out)

    def cleanup(self) -> None:
        def _force(func, path, _exc):
            os.chmod(path, stat.S_IWRITE)
            func(path)
        shutil.rmtree(self.root, onerror=_force)


def config(*checks: str, extra: str = "") -> str:
    return "version = 1\n" + extra + "\n" + "\n".join(checks)


def check(name: str, cmd: str, **kw) -> str:
    lines = ["[[checks]]", f'name = "{name}"', f"cmd = {cmd}"]
    for k, v in kw.items():
        lines.append(f"{k} = {json.dumps(v) if isinstance(v, str) else str(v).lower() if isinstance(v, bool) else v}")
    return "\n".join(lines) + "\n"


class EvidenceTests(unittest.TestCase):
    def make(self, git: bool = False) -> Repo:
        r = Repo(git)
        self.addCleanup(r.cleanup)
        return r

    def test_pass_writes_evidence_file_with_full_schema(self):
        r = self.make()
        r.write_config(config(check("hello", py_cmd("print('hello evidence')"))))
        rc, doc = r.evidence_json()
        self.assertEqual(rc, 0)
        self.assertEqual(doc["schema"], "agent-env/verify-evidence@1")
        self.assertEqual(doc["summary"]["verdict"], "PASS")
        c = doc["checks"][0]
        for key in ("name", "cmd", "cwd", "required", "timeout_sec", "max_duration_ms", "exit_code",
                    "duration_ms", "timed_out", "budget_exceeded", "start_error", "stdout_tail",
                    "stderr_tail", "status"):
            self.assertIn(key, c)
        self.assertEqual(c["exit_code"], 0)
        self.assertEqual(c["status"], "PASS")
        self.assertIn("hello evidence", c["stdout_tail"])
        path = Path(doc["evidence_file"])
        self.assertTrue(path.is_file())
        self.assertEqual(path.parent, (r.root / ".agents" / "evidence").resolve())
        self.assertEqual(json.loads(path.read_text("utf-8")), doc)

    def test_required_failure_exits_1(self):
        r = self.make()
        r.write_config(config(check("ok", py_cmd("pass")),
                              check("boom", py_cmd("import sys; print('bad'); sys.exit(3)"))))
        rc, doc = r.evidence_json()
        self.assertEqual(rc, 1)
        boom = [c for c in doc["checks"] if c["name"] == "boom"][0]
        self.assertEqual(boom["exit_code"], 3)
        self.assertEqual(boom["status"], "FAIL")
        self.assertEqual(doc["summary"]["required_failed"], ["boom"])
        self.assertEqual(doc["summary"]["verdict"], "FAIL")

    def test_optional_failure_does_not_fail_verdict(self):
        r = self.make()
        r.write_config(config(check("opt", py_cmd("import sys; sys.exit(1)"), required=False)))
        rc, doc = r.evidence_json()
        self.assertEqual(rc, 0)
        self.assertEqual(doc["checks"][0]["status"], "FAIL")
        self.assertEqual(doc["summary"]["verdict"], "PASS")

    def test_timeout_is_killed_and_fails(self):
        r = self.make()
        r.write_config(config(check("slow", py_cmd("import time; time.sleep(30)"), timeout_sec=1)))
        t0 = time.time()
        rc, doc = r.evidence_json()
        self.assertLess(time.time() - t0, 20)
        self.assertEqual(rc, 1)
        c = doc["checks"][0]
        self.assertTrue(c["timed_out"])
        self.assertIsNone(c["exit_code"])
        self.assertEqual(c["status"], "TIMEOUT")

    def test_max_duration_budget_exceeded_fails(self):
        r = self.make()
        r.write_config(config(check("budget", py_cmd("import time; time.sleep(0.5)"), max_duration_ms=50)))
        rc, doc = r.evidence_json()
        self.assertEqual(rc, 1)
        c = doc["checks"][0]
        self.assertEqual(c["exit_code"], 0)
        self.assertTrue(c["budget_exceeded"])
        self.assertEqual(c["status"], "FAIL")

    def test_tail_is_limited_and_secrets_redacted(self):
        r = self.make()
        sample_key = "API" + "_KEY" + "=" + "abc123secret"
        sample_pwd = "pass" + "word" + ": " + "hunter2"
        code = f"print({sample_key!r}); [print(i) for i in range(100)]; print({sample_pwd!r})"
        r.write_config(config(check("noisy", py_cmd(code)), extra="[evidence]\nmax_tail_lines = 5\n"))
        rc, doc = r.evidence_json()
        tail = doc["checks"][0]["stdout_tail"].split("\n")
        self.assertEqual(len(tail), 5)
        self.assertEqual(tail[-1], "pass" + "word: ***")
        r.write_config(config(check("k", py_cmd(f"print({sample_key!r})"))))
        rc, doc = r.evidence_json()
        self.assertNotIn("abc123secret", doc["checks"][0]["stdout_tail"])
        self.assertIn("API" + "_KEY=***", doc["checks"][0]["stdout_tail"])

    def test_cmd_without_config(self):
        r = self.make()
        rc, doc = r.evidence_json("--cmd", f'smoke="{PY}" -c "print(42)"')
        self.assertEqual(rc, 0, doc)
        self.assertEqual(doc["config"], ["--cmd"])
        self.assertIn("42", doc["checks"][0]["stdout_tail"])

    def test_cmd_overrides_same_name_from_config(self):
        r = self.make()
        r.write_config(config(check("t", py_cmd("import sys; sys.exit(1)"))))
        rc, doc = r.evidence_json("--cmd", f't="{PY}" -c "pass"')
        self.assertEqual(rc, 0)
        self.assertEqual(len(doc["checks"]), 1)

    def test_no_config_no_cmd_is_usage_error(self):
        r = self.make()
        rc, out = r.evidence()
        self.assertEqual(rc, 2)
        self.assertIn("AGENTS.md", out)

    def test_invalid_toml_and_schema_are_usage_errors(self):
        r = self.make()
        r.write_config("version = 1\n[[checks]\n")
        self.assertEqual(r.evidence()[0], 2)
        r.write_config("version = 1\n[[checks]]\ncmd = ['x']\n")          # missing name
        rc, out = r.evidence()
        self.assertEqual(rc, 2)
        self.assertIn("name", out)
        r.write_config("version = 2\n[[checks]]\nname='a'\ncmd=['x']\n")
        self.assertEqual(r.evidence()[0], 2)
        r.write_config(config(check("a", py_cmd("pass")), check("a", py_cmd("pass"))))
        self.assertEqual(r.evidence()[0], 2)

    def test_missing_executable_is_recorded_not_crash(self):
        r = self.make()
        r.write_config(config(check("ghost", toml_list("definitely-not-a-real-binary-xyz"))))
        rc, doc = r.evidence_json()
        self.assertEqual(rc, 1)
        self.assertIsNotNone(doc["checks"][0]["start_error"])
        self.assertEqual(doc["checks"][0]["status"], "ERROR")

    def test_cwd_relative_to_repo(self):
        r = self.make()
        (r.root / "sub").mkdir()
        r.write_config(config(check("where", py_cmd("import os; print(os.getcwd())"), cwd="sub")))
        rc, doc = r.evidence_json()
        self.assertEqual(rc, 0)
        self.assertTrue(doc["checks"][0]["stdout_tail"].strip().endswith("sub"))

    def test_shell_string_command(self):
        r = self.make()
        r.write_config(config(check("sh", json.dumps("echo shell-ok"), shell=True)))
        rc, doc = r.evidence_json()
        self.assertEqual(rc, 0, doc)
        self.assertIn("shell-ok", doc["checks"][0]["stdout_tail"])

    def test_non_git_repo_degrades_gracefully(self):
        r = self.make()
        r.write_config(config(check("a", py_cmd("pass"))))
        rc, doc = r.evidence_json()
        self.assertEqual(rc, 0)
        self.assertFalse(doc["git"]["is_repo"])
        self.assertIsNone(doc["evidence_dir_ignored"])
        self.assertTrue(Path(doc["evidence_file"]).name.endswith("-nogit.json"))

    def test_human_output_mentions_verdict_and_file(self):
        r = self.make()
        r.write_config(config(check("a", py_cmd("pass"))))
        rc, out = r.evidence()
        self.assertEqual(rc, 0)
        self.assertIn("verdict: PASS", out)
        self.assertIn(".agents", out)

    @unittest.skipUnless(os.name == "nt", "Windows PATHEXT behaviour")
    def test_windows_cmd_shim_string_command_resolves_via_pathext(self):
        r = self.make()
        bindir = r.root / "bin"
        bindir.mkdir()
        (bindir / "fakecmd.cmd").write_bytes(b"@echo off\r\necho shim-%1\r\n")
        old = os.environ["PATH"]
        os.environ["PATH"] = str(bindir) + os.pathsep + old
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        rc, doc = r.evidence_json("--cmd", "bat=fakecmd hello")
        self.assertEqual(rc, 0, doc)
        self.assertIn("shim-hello", doc["checks"][0]["stdout_tail"])
        self.assertEqual(evidence.resolve_win_cmdline('"C:\\x y\\p.exe" -a'), '"C:\\x y\\p.exe" -a')

    def test_bool_values_rejected_like_check_py(self):
        r = self.make()
        r.write_config("version = true\n[[checks]]\nname='a'\ncmd=['x']\n")
        self.assertEqual(r.evidence()[0], 2)
        r.write_config(config(check("a", py_cmd("pass")), extra="[evidence]\nmax_tail_lines = true\n"))
        self.assertEqual(r.evidence()[0], 2)
        r.write_config(config(check("a", toml_list("  ", "x"))))
        self.assertEqual(r.evidence()[0], 2)

    def test_cwd_outside_repo_or_missing_is_usage_error(self):
        r = self.make()
        r.write_config(config(check("a", py_cmd("pass"), cwd="..")))
        self.assertEqual(r.evidence()[0], 2)
        r.write_config(config(check("a", py_cmd("pass"), cwd="nope")))
        self.assertEqual(r.evidence()[0], 2)
        self.assertFalse((r.root / ".agents" / "evidence").exists())   # nothing ran, nothing written

    def test_docs_check_after_verify_defaults_true(self):
        r = self.make()
        r.write_config(config(check("a", py_cmd("pass"))))
        self.assertTrue(r.evidence_json()[1]["docs_check_after_verify"])
        r.write_config(config(check("a", py_cmd("pass")), extra="[docs]\ncheck_after_verify = false\n"))
        self.assertFalse(r.evidence_json()[1]["docs_check_after_verify"])

    def test_is_test_path_patterns(self):
        for p in ("tests/test_a.py", "pkg/test_b.py", "a_test.py", "web/x.test.ts", "web/x.spec.js",
                  "src/__tests__/y.js", "go/z_test.go", "conftest.py"):
            self.assertTrue(evidence.is_test_path(p), p)
        for p in ("src/app.py", "docs/guide.md", "latest.py", "contest.py"):
            self.assertFalse(evidence.is_test_path(p), p)


@unittest.skipUnless(HAS_GIT, "git not available")
class GitEvidenceTests(unittest.TestCase):
    def make(self) -> Repo:
        r = Repo(git=True)
        self.addCleanup(r.cleanup)
        return r

    def test_changed_test_files_detected(self):
        r = self.make()
        (r.root / "tests").mkdir()
        (r.root / "tests" / "test_x.py").write_text("def test(): pass\n", encoding="utf-8")
        (r.root / "web").mkdir()
        (r.root / "web" / "foo.test.js").write_text("//\n", encoding="utf-8")
        (r.root / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
        r.write_config(config(check("a", py_cmd("pass"))))
        rc, doc = r.evidence_json()
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(doc["changed_test_files"]), ["tests/test_x.py", "web/foo.test.js"])
        self.assertIn("src/app.py", doc["changed_files"])
        self.assertTrue(doc["git"]["dirty"])
        self.assertTrue(any("test files changed" in w for w in doc["warnings"]))
        self.assertEqual(len(doc["git"]["head"]), 40)
        self.assertIn(doc["git"]["head"][:12], Path(doc["evidence_file"]).name)

    def test_non_ascii_and_renamed_test_files_not_escaped(self):
        r = self.make()
        (r.root / "tests").mkdir()
        (r.root / "tests" / "test_中文.py").write_text("x\n", encoding="utf-8")
        (r.root / "src" / "with space_test.py").write_text("x\n", encoding="utf-8")
        r.run_git("add", ".")
        r.run_git("commit", "-q", "-m", "t")
        r.run_git("mv", "tests/test_中文.py", "tests/test_改名.py")
        (r.root / "src" / "with space_test.py").write_text("y\n", encoding="utf-8")
        r.write_config(config(check("a", py_cmd("pass"))))
        rc, doc = r.evidence_json()
        self.assertEqual(sorted(doc["changed_test_files"]), ["src/with space_test.py", "tests/test_改名.py"])

    def test_gitignore_warning_when_evidence_not_ignored(self):
        r = self.make()
        r.write_config(config(check("a", py_cmd("pass"))))
        rc, doc = r.evidence_json()
        self.assertIs(doc["evidence_dir_ignored"], False)
        self.assertTrue(any("NOT git-ignored" in w for w in doc["warnings"]))
        self.assertFalse((r.root / ".gitignore").exists())       # never modified automatically

    def test_no_warning_when_evidence_ignored(self):
        r = self.make()
        (r.root / ".gitignore").write_text(".agents/evidence/\n", encoding="utf-8")
        r.write_config(config(check("a", py_cmd("pass"))))
        rc, doc = r.evidence_json()
        self.assertIs(doc["evidence_dir_ignored"], True)
        self.assertFalse(any("git-ignored" in w for w in doc["warnings"]))


class SourceHygieneTests(unittest.TestCase):
    def test_utf8_no_bom_lf(self):
        for rel in ("SKILL.md", "scripts/evidence.py", "references/adversarial.md", "tests/test_evidence.py"):
            raw = (SKILL_DIR / rel).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), rel)
            self.assertNotIn(b"\r\n", raw, rel)
            raw.decode("utf-8")

    def test_description_budget(self):
        text = (SKILL_DIR / "SKILL.md").read_text("utf-8")
        line = [ln for ln in text.split("\n") if ln.startswith("description:")][0]
        self.assertLessEqual(len(line[len("description:"):].strip()), 250)

    def test_stdlib_only(self):
        src = (SKILL_DIR / "scripts" / "evidence.py").read_text("utf-8")
        for bad in ("import yaml", "import requests", "import toml\n", "from yaml"):
            self.assertNotIn(bad, src)


if __name__ == "__main__":
    unittest.main()
