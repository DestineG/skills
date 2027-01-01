#!/usr/bin/env python3
"""Unit and contract tests for intake-router's scripts/readiness.py (Option C)."""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT = SKILL_DIR / "scripts" / "readiness.py"
TEST_FILE = Path(__file__).resolve()
ONBOARDING_MD = SKILL_DIR / "references" / "onboarding.md"
HUB_DIR = SKILL_DIR.parent.parent / "skill-hub"
SKILLS_DIR = SKILL_DIR.parent

REQUIRED_JSON_KEYS = {
    "ok", "ready", "validator", "target", "skill_name", "tier", "tier_advisory",
    "tier_reason", "blockers", "warnings", "missing_files",
    "advisory_third_party_imports", "launcher_non_stdlib",
    "contaminated_entries", "catalog", "git", "sha256_baseline", "non_goals",
}
VALID_HASH = "a" * 64
VALID_LOCK = f"httpx==0.27.2 --hash=sha256:{VALID_HASH}\n"
VALID_RUNTIME = (
    'schema_version = 1\n'
    'kind = "python-uv"\n'
    'python = ">=3.11"\n'
    'lock = "requirements.lock"\n'
    'verify_imports = ["httpx"]\n'
    'timeout_sec = 120\n'
)


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _run_json(target: Path, *extra: str, hub: Path | None = HUB_DIR) -> tuple[int, dict]:
    args = [str(target)]
    if hub is not None:
        args.extend(["--hub-dir", str(hub)])
    args.extend(extra)
    args.append("--json")
    proc = _run(*args)
    return proc.returncode, json.loads(proc.stdout)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _make_skill_md(root: Path, name: str, desc: str = "Valid test skill description.") -> None:
    _write(root / "SKILL.md", f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n")


def _git(repo: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {args} failed: {proc.stderr or proc.stdout}")


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.org")
    _git(repo, "config", "user.name", "Test")


def _tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            h.update(f"L:{rel}\n".encode("utf-8"))
        elif p.is_dir():
            h.update(f"D:{rel}\n".encode("utf-8"))
        elif p.is_file():
            h.update(f"F:{rel}:".encode("utf-8"))
            h.update(p.read_bytes())
            h.update(b"\n")
    return h.hexdigest()


class BudgetAndHygieneTests(unittest.TestCase):
    def test_line_function_and_encoding_budgets(self) -> None:
        readiness_raw = SCRIPT.read_bytes()
        test_raw = TEST_FILE.read_bytes()
        onboarding_raw = ONBOARDING_MD.read_bytes()
        for label, raw in (("readiness.py", readiness_raw), ("test_readiness.py", test_raw), ("onboarding.md", onboarding_raw)):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{label} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{label} must use LF line endings")
        readiness_text = readiness_raw.decode("utf-8")
        readiness_lines = readiness_text.splitlines()
        test_lines = test_raw.decode("utf-8").splitlines()
        self.assertLessEqual(len(readiness_lines), 600, f"readiness.py has {len(readiness_lines)} lines (>600)")
        self.assertLessEqual(len(test_lines), 600, f"test_readiness.py has {len(test_lines)} lines (>600)")
        tree = ast.parse(readiness_text)
        func_lengths = [
            (node.name, (node.end_lineno or node.lineno) - node.lineno + 1)
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        self.assertTrue(func_lengths)
        max_name, max_lines = max(func_lengths, key=lambda x: x[1])
        self.assertLessEqual(max_lines, 80, f"{max_name} is {max_lines} lines (>80)")
        doc = ast.get_docstring(tree) or ""
        self.assertIn("Non-Goals:", doc)
        onboarding_text = onboarding_raw.decode("utf-8")
        self.assertNotIn("stdlib_fallback", onboarding_text)
        self.assertNotIn("conservative_fail_closed", onboarding_text)

    def test_intake_router_passes_skill_hub_checks(self) -> None:
        sys.path.insert(0, str(HUB_DIR / "src"))
        try:
            from skill_hub import builder, config
            config.check_skill(SKILL_DIR, "intake-router")
            builder.tree_check(SKILL_DIR, lint=True)
        finally:
            if sys.path[:1] == [str(HUB_DIR / "src")]:
                sys.path.pop(0)


class HardHubDependencyTests(unittest.TestCase):
    def test_missing_or_invalid_hub_dir_exits_2_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "demo-skill"
            target.mkdir()
            _make_skill_md(target, "demo-skill")

            rc, data = _run_json(target, hub=None)
            self.assertEqual(rc, 2)
            self.assertEqual(data["ok"], False)
            self.assertEqual(data["ready"], False)
            self.assertEqual(data["error"], "skill_hub_unavailable")

            empty_hub = Path(td) / "empty-hub"
            empty_hub.mkdir()
            rc2, data2 = _run_json(target, hub=empty_hub)
            self.assertEqual(rc2, 2)
            self.assertEqual(data2["error"], "skill_hub_unavailable")

            fake_tok = "ghp_" + "Z" * 24
            bad_hub = Path(td) / f"missing-{fake_tok}"
            proc = _run(str(target), "--hub-dir", str(bad_hub), "--json")
            self.assertEqual(proc.returncode, 2)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["error"], "skill_hub_unavailable")
            self.assertNotIn(fake_tok, proc.stdout + proc.stderr)

    def test_store_without_check_command_asks_for_an_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "demo-skill"
            _make_skill_md(target, "demo-skill")
            old = Path(td) / "old-hub"
            shutil.copytree(HUB_DIR / "src", old / "src")
            cli = old / "src" / "skill_hub" / "cli.py"
            cli.write_text(cli.read_text("utf-8").replace('sub("check")', 'sub("other")'), "utf-8")
            rc, data = _run_json(target, hub=old)
            self.assertEqual(rc, 2)
            self.assertEqual(data["error"], "skill_hub_unavailable")
            self.assertIn("update", data["detail"])

    def test_missing_target_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rc, data = _run_json(Path(td) / "nope")
            self.assertEqual(rc, 2)
            self.assertEqual(data["ok"], False)
            self.assertEqual(data["ready"], False)
            self.assertEqual(data["error"], "invalid_target")


class TieringAndContractTests(unittest.TestCase):
    def test_t0_doc_only_contract_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "doc-only"
            target.mkdir()
            _make_skill_md(target, "doc-only")
            _write(target / "references" / "guide.md", "# Guide\n")

            rc, data = _run_json(target)
            self.assertEqual(rc, 0)
            self.assertTrue(REQUIRED_JSON_KEYS.issubset(data.keys()))
            self.assertTrue(data["ok"])
            self.assertTrue(data["ready"])
            self.assertEqual(data["validator"], "skill_hub")
            self.assertEqual(data["tier"], "T0")
            self.assertTrue(data["tier_advisory"])
            self.assertEqual(data["blockers"], [])
            self.assertFalse(data["git"]["is_git_repo"])
            self.assertEqual(data["git"]["state"], "non_git")
            self.assertEqual(data["sha256_baseline"], {})
            self.assertGreaterEqual(len(data["non_goals"]), 5)

            md = _run(str(target), "--hub-dir", str(HUB_DIR))
            self.assertEqual(md.returncode, 0)
            self.assertIn("READY", md.stdout)
            self.assertIn("`T0`", md.stdout)

    def test_t1_advisory_imports_warn_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "thin-tool"
            target.mkdir()
            _make_skill_md(target, "thin-tool")
            _write(target / "scripts" / "helper.py", "def ok():\n    return 1\n")
            _write(
                target / "scripts" / "tool.py",
                "import json\nimport helper\nimport requests\nfrom yaml import safe_load\n",
            )
            _write(target / "tests" / "test_tool.py", "import pytest\n")

            rc, data = _run_json(target)
            self.assertEqual(rc, 0)
            self.assertEqual(data["tier"], "T1")
            self.assertTrue(data["ready"])
            self.assertEqual(data["advisory_third_party_imports"], ["requests", "yaml"])
            warn_codes = {w["code"] for w in data["warnings"]}
            self.assertIn("advisory_third_party_imports", warn_codes)

    def test_t2_valid_and_launcher_purity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "thick-skill"
            target.mkdir()
            _make_skill_md(target, "thick-skill")
            _write(target / "skill-runtime.toml", VALID_RUNTIME)
            _write(target / "requirements.lock", VALID_LOCK)
            _write(target / "scripts" / "run.py", "import json\nimport subprocess\nimport sys\n")
            _write(target / "scripts" / "worker.py", "import httpx\n")

            rc, data = _run_json(target)
            self.assertEqual(rc, 0)
            self.assertEqual(data["tier"], "T2")
            self.assertTrue(data["ready"])
            self.assertEqual(data["blockers"], [])
            self.assertEqual(data["launcher_non_stdlib"], [])
            self.assertEqual(data["advisory_third_party_imports"], ["httpx"])

            _write(target / "scripts" / "run.py", "import httpx\nimport sys\n")
            rc2, data2 = _run_json(target)
            self.assertEqual(rc2, 0)
            self.assertFalse(data2["ready"])
            self.assertEqual(data2["launcher_non_stdlib"], ["httpx"])
            self.assertIn("t2_launcher_not_pure_stdlib", {b["code"] for b in data2["blockers"]})

    def test_t2_missing_deliverables_uv_lock_pep723_and_bad_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "needs-t2"
            target.mkdir()
            _make_skill_md(target, "needs-t2")
            _write(target / "pyproject.toml", '[project]\nname = "needs-t2"\ndependencies = ["httpx>=0.27"]\n')
            _write(target / "uv.lock", "version = 1\n")

            rc, data = _run_json(target)
            self.assertEqual(rc, 0)
            self.assertEqual(data["tier"], "T2")
            self.assertFalse(data["ready"])
            self.assertEqual(set(data["missing_files"]), {"skill-runtime.toml", "requirements.lock", "scripts/run.py"})
            codes = {b["code"] for b in data["blockers"]}
            self.assertIn("missing_t2_file", codes)
            self.assertIn("uv_lock_present", codes)

            pep = Path(td) / "pep-skill"
            pep.mkdir()
            _make_skill_md(pep, "pep-skill")
            _write(pep / "scripts" / "cli.py", '# /// script\n# dependencies = ["httpx>=0.27"]\n# ///\nprint(1)\n')
            rc_p, data_p = _run_json(pep)
            self.assertEqual(rc_p, 0)
            self.assertEqual(data_p["tier"], "T2")

            req_txt = Path(td) / "req-skill"
            req_txt.mkdir()
            _make_skill_md(req_txt, "req-skill")
            _write(req_txt / "requirements.txt", "httpx>=0.27\n")
            rc_r, data_r = _run_json(req_txt)
            self.assertEqual(rc_r, 0)
            self.assertEqual(data_r["tier"], "T2")

            bad = Path(td) / "bad-lock"
            bad.mkdir()
            _make_skill_md(bad, "bad-lock")
            _write(bad / "skill-runtime.toml", VALID_RUNTIME)
            _write(bad / "requirements.lock", "httpx==0.27.2\n")
            _write(bad / "scripts" / "run.py", "import sys\n")
            rc_b, data_b = _run_json(bad)
            self.assertEqual(rc_b, 0)
            self.assertFalse(data_b["ready"])
            self.assertIn("runtime_lock_invalid", {b["code"] for b in data_b["blockers"]})

            _write(bad / "skill-runtime.toml", 'schema_version = 1\nkind = "wrong"\n')
            rc_m, data_m = _run_json(bad)
            self.assertEqual(rc_m, 0)
            self.assertIn("runtime_manifest_invalid", {b["code"] for b in data_m["blockers"]})

    def test_t3_bundle_manifest_and_catalog_trust(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "my-bundle"
            target.mkdir()
            _make_skill_md(target / "skills" / "sub-skill", "sub-skill")
            bundle_toml = (
                'schema_version = 1\nname = "my-bundle"\nversion = "1.0.0"\n'
                'description = "Bundle"\n\n'
                '[[skills]]\nname = "sub-skill"\npath = "skills/sub-skill"\n\n'
                '[[mcp_servers]]\nname = "srv"\ntransport = "http"\n'
                'url = "https://example.org/mcp"\n'
            )
            _write(target / "skill-bundle.toml", bundle_toml)

            rc, data = _run_json(target)
            self.assertEqual(rc, 0)
            self.assertEqual(data["tier"], "T3")
            self.assertTrue(data["ready"])
            self.assertEqual(data["missing_files"], [])

            bundle_with_build = bundle_toml + '\n[build]\nsteps = [["echo", "hi"]]\nartifacts = ["skills/sub-skill"]\n'
            _write(target / "skill-bundle.toml", bundle_with_build)
            rc_own, data_own = _run_json(target)
            self.assertEqual(rc_own, 0)
            self.assertTrue(data_own["ready"])

            tp_hub = root / "tp-hub"
            shutil.copytree(HUB_DIR / "src", tp_hub / "src")
            _write(
                tp_hub / "catalog.toml",
                'schema_version = 1\n[defaults]\nhosts = ["agy", "claude", "codex"]\n\n'
                '[capabilities.my-bundle]\ntype = "bundle"\ntrust = "third_party"\n'
                'description = "Third party bundle"\n[capabilities.my-bundle.source]\n'
                'kind = "git"\nurl = "https://example.org/ext/my-bundle.git"\n'
                f'commit = "{"0" * 40}"\nmanifest = "skill-bundle.toml"\n',
            )
            rc_tp, data_tp = _run_json(target, hub=tp_hub)
            self.assertEqual(rc_tp, 0)
            self.assertTrue(data_tp["catalog"]["registered"])
            self.assertEqual(data_tp["catalog"]["trust"], "third_party")
            self.assertFalse(data_tp["ready"])
            self.assertIn("bundle_manifest_invalid", {b["code"] for b in data_tp["blockers"]})

            _write(target / "skill-bundle.toml", "schema_version = 999\n")
            rc_bad, data_bad = _run_json(target)
            self.assertEqual(rc_bad, 0)
            self.assertFalse(data_bad["ready"])
            self.assertIn("bundle_manifest_invalid", {b["code"] for b in data_bad["blockers"]})


class SecurityContaminationAndGitTests(unittest.TestCase):
    def test_lint_redaction_crlf_bom_and_bad_skill_md(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "sec-skill"
            target.mkdir()
            _make_skill_md(target, "wrong-name")
            sample_val = "ghp_" + "AbCdEf0123456789XyZ012345"
            _write(target / "notes.txt", f"leak = {sample_val}\n")
            (target / "crlf.md").write_bytes(b"line1\r\nline2\r\n")
            (target / "bom.md").write_bytes(b"\xef\xbb\xbfhello\n")

            proc = _run(str(target), "--hub-dir", str(HUB_DIR), "--json")
            self.assertEqual(proc.returncode, 0)
            self.assertNotIn(sample_val, proc.stdout + proc.stderr)
            data = json.loads(proc.stdout)
            self.assertFalse(data["ready"])
            codes = {b["code"] for b in data["blockers"]}
            self.assertIn("skill_md_invalid", codes)
            self.assertIn("tree_check_failed", codes)
            self.assertIn("crlf.md", data["crlf_files"])
            self.assertIn("bom.md", data["bom_files"])

    def test_contaminated_entries_metadata_only_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "dirty-skill"
            target.mkdir()
            _make_skill_md(target, "dirty-skill")
            sample_a = "ghp_" + "Q" * 24
            sample_b = "sk-" + "R" * 24
            lhs_word = "tok" + "en"
            _write(target / ".env", f"A={sample_a}\n")
            _write(target / ".envrc", f"B={sample_b}\n")
            _write(target / "credentials" / "cred.txt", f"C={sample_a}\n")
            _write(target / ".venv" / "pyvenv.cfg", "home = /tmp\n")
            _write(target / ".venv" / "leak.py", f"{lhs_word} = '{sample_a}'\n")
            _write(target / "sessions" / "sess.txt", f"D={sample_b}\n")

            proc = _run(str(target), "--hub-dir", str(HUB_DIR), "--json")
            self.assertEqual(proc.returncode, 0)
            self.assertNotIn(sample_a, proc.stdout + proc.stderr)
            self.assertNotIn(sample_b, proc.stdout + proc.stderr)
            data = json.loads(proc.stdout)
            self.assertTrue(data["ready"])
            self.assertEqual(
                set(data["contaminated_entries"]),
                {".env", ".envrc", ".venv", "credentials", "sessions"},
            )

            outside = _write(root / "outside.txt", "outside\n")
            link = target / "escape.txt"
            try:
                os.symlink(outside, link)
            except OSError:
                return
            rc2, data2 = _run_json(target)
            self.assertEqual(rc2, 0)
            self.assertFalse(data2["ready"])
            self.assertIn("tree_check_failed", {b["code"] for b in data2["blockers"]})
            link.unlink()

            cred_link = target / "cred_link.txt"
            os.symlink(target / "credentials" / "cred.txt", cred_link)
            proc3 = _run(str(target), "--hub-dir", str(HUB_DIR), "--json")
            self.assertEqual(proc3.returncode, 0)
            self.assertNotIn(sample_a, proc3.stdout + proc3.stderr)
            data3 = json.loads(proc3.stdout)
            self.assertFalse(data3["ready"])
            self.assertIn("symlink_to_contaminated", {b["code"] for b in data3["blockers"]})

    def test_git_states_sha256_baseline_and_invariance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            skill = repo / "git-skill"
            skill.mkdir(parents=True)
            _init_repo(repo)
            _make_skill_md(skill, "git-skill")
            _git(repo, "add", "--", "git-skill/SKILL.md")
            _git(repo, "commit", "-m", "init")

            before = _tree_digest(repo)
            rc, data = _run_json(skill)
            after = _tree_digest(repo)
            self.assertEqual(rc, 0)
            self.assertEqual(before, after)
            self.assertTrue(data["git"]["is_git_repo"])
            self.assertEqual(data["git"]["state"], "clean")
            expected_sha = hashlib.sha256((skill / "SKILL.md").read_bytes()).hexdigest()
            self.assertEqual(data["sha256_baseline"], {"SKILL.md": expected_sha})

            _write(skill / "extra.md", "new\n")
            _, data_u = _run_json(skill)
            self.assertEqual(data_u["git"]["state"], "dirty")
            self.assertEqual(data_u["git"]["untracked_files"], ["extra.md"])

            brand_new = repo / "brand-new"
            _make_skill_md(brand_new, "brand-new")
            _, data_bn = _run_json(brand_new)
            self.assertEqual(data_bn["git"]["state"], "untracked")
            self.assertEqual(data_bn["git"]["untracked_files"], ["SKILL.md"])

            _write(skill / "SKILL.md", (skill / "SKILL.md").read_text("utf-8") + "edited\n")
            _, data_d = _run_json(skill)
            self.assertEqual(data_d["git"]["state"], "dirty")
            self.assertIn("SKILL.md", data_d["git"]["dirty_files"])

            sample_env = "ghp_" + "M" * 24
            _write(skill / ".env", f"K={sample_env}\n")
            _git(repo, "add", "-f", "--", "git-skill/.env")
            proc_e = _run(str(skill), "--hub-dir", str(HUB_DIR), "--json")
            self.assertNotIn(sample_env, proc_e.stdout + proc_e.stderr)
            data_e = json.loads(proc_e.stdout)
            self.assertIn("tracked_contaminated_file", {b["code"] for b in data_e["blockers"]})
            self.assertNotIn(".env", data_e["sha256_baseline"])

    def test_real_local_skills_and_catalog(self) -> None:
        if not HUB_DIR.is_dir():
            self.skipTest("skill-hub repo not present")
        rc, ir = _run_json(SKILL_DIR, "--skills-dir", str(SKILLS_DIR))
        self.assertEqual(rc, 0)
        self.assertEqual(ir["tier"], "T1")
        self.assertTrue(ir["ready"])
        self.assertEqual(ir["blockers"], [])
        self.assertEqual(ir["validator"], "skill_hub")
        self.assertTrue(ir["catalog"]["registered"])
        self.assertEqual(ir["catalog"]["trust"], "own")

        vs = SKILLS_DIR / "video-summarizer"
        if vs.is_dir():
            rc_v, vs_out = _run_json(vs, "--skills-dir", str(SKILLS_DIR))
            self.assertEqual(rc_v, 0)
            self.assertEqual(vs_out["tier"], "T2")
            self.assertTrue(vs_out["ready"])
            self.assertEqual(vs_out["validator"], "skill_hub")


if __name__ == "__main__":
    unittest.main()
