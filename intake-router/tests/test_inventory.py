#!/usr/bin/env python3
"""Isolated unit & adversarial tests for intake-router's read-only scripts/inventory.py."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "inventory.py"


def _run_inventory(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )


def _git(repo: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")


def _init_repo(repo: Path, remote_url: str | None = None) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.org")
    _git(repo, "config", "user.name", "Test")
    if remote_url:
        _git(repo, "remote", "add", "origin", remote_url)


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


class InventoryTests(unittest.TestCase):
    def _build_fixture(self, base: Path) -> tuple[Path, Path, Path]:
        hub = base / "skill-hub"
        skills = base / "skills"
        mcp = base / "mcp-tools"
        hub.mkdir()
        skills.mkdir()
        mcp.mkdir()

        (hub / "catalog.toml").write_text(
            'schema_version = 1\n\n'
            '[defaults]\n'
            'hosts = ["agy", "claude", "codex"]\n\n'
            '[capabilities.skill-hub]\n'
            'type = "skill"\n'
            'trust = "own"\n'
            'description = "Manage skills."\n'
            'tags = ["core"]\n'
            'default_bootstrap = true\n'
            '[capabilities.skill-hub.source]\n'
            'kind = "git"\n'
            'url = "https://example.org/org/skill-hub.git"\n'
            'ref = "main"\n'
            'subpath = "skills/skill-hub"\n\n'
            '[capabilities.rules-manager]\n'
            'type = "skill"\n'
            'trust = "own"\n'
            'description = "Manage rules."\n'
            'tags = ["core"]\n'
            'default_bootstrap = true\n'
            '[capabilities.rules-manager.source]\n'
            'kind = "git"\n'
            'url = "https://example.org/org/skills.git"\n'
            'ref = "main"\n'
            'subpath = "./rules-manager"\n\n'
            '[capabilities.foreign-verify]\n'
            'type = "skill"\n'
            'trust = "third_party"\n'
            'description = "Foreign verify should never match local."\n'
            'tags = ["ext"]\n'
            'default_bootstrap = false\n'
            '[capabilities.foreign-verify.source]\n'
            'kind = "git"\n'
            'url = "https://example.org/other/foreign.git"\n'
            'commit = "0123456789abcdef0123456789abcdef01234567"\n'
            'subpath = "verify"\n\n'
            '[capabilities.repo-docs]\n'
            'type = "skill"\n'
            'trust = "own"\n'
            'description = "Root-level standalone repo must not match subdir."\n'
            'tags = ["ext"]\n'
            'default_bootstrap = false\n'
            '[capabilities.repo-docs.source]\n'
            'kind = "git"\n'
            'url = "https://example.org/org/skills.git"\n'
            'ref = "main"\n',
            encoding="utf-8",
        )

        rm = skills / "rules-manager"
        (rm / "presets").mkdir(parents=True)
        (rm / "scripts").mkdir()
        (rm / "SKILL.md").write_text(
            "---\nname: rules-manager\ndescription: Manage global and project rules.\n---\n# Rules\n",
            encoding="utf-8",
        )
        (rm / "presets" / "minimal.md").write_text("# Minimal\n", encoding="utf-8")
        (rm / "presets" / "presets.toml").write_text(
            'schema_version = 1\n\n'
            '[presets.minimal]\n'
            'scope = "global"\n'
            'title = "Minimal"\n'
            'file = "minimal.md"\n'
            'summary = "Minimal preset."\n'
            'token_estimate = 180\n'
            'canary = "CANARY_1"\n\n'
            '[presets.escape]\n'
            'scope = "project"\n'
            'title = "Escape"\n'
            'file = "../SKILL.md"\n'
            'summary = "Traversal check."\n'
            'token_estimate = 100\n'
            'canary = "CANARY_2"\n',
            encoding="utf-8",
        )

        vf = skills / "verify"
        (vf / "tests").mkdir(parents=True)
        (vf / "SKILL.md").write_text(
            "---\nname: verify\ndescription: >-\n  Prove a change works\n  with real evidence.\n---\n# Verify\n",
            encoding="utf-8",
        )

        _init_repo(hub, "https://example.org/org/skill-hub.git")
        _init_repo(skills, "git@example.org:org/skills.git")
        for repo in (hub, skills):
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

        (vf / "SKILL.md").write_text(
            "---\nname: verify\ndescription: >-\n  Prove a change works\n  with real evidence.\n---\n# Verify Updated\n",
            encoding="utf-8",
        )
        rd = skills / "repo-docs"
        (rd / "references").mkdir(parents=True)
        (rd / "SKILL.md").write_bytes(
            b'\xef\xbb\xbf---\r\nname: "repo-docs" # inline comment\r\ndescription: \'Manage repo docs.\' # trailing\r\n---\r\n# Repo Docs\r\n'
        )
        (skills / "unrelated-note.txt").write_text("dirty\n", encoding="utf-8")
        (skills / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        (skills / ".rules-manager").write_text("dotfile should not collide\n", encoding="utf-8")
        (skills / "misc-dir").mkdir()

        (mcp / "my-mcp").mkdir()
        (mcp / "my-mcp" / "skill-bundle.toml").write_text("schema_version = 1\n", encoding="utf-8")
        (mcp / "other-tool").mkdir()
        (mcp / "other-tool" / "README.md").write_text("# Other\n", encoding="utf-8")

        return skills, hub, mcp

    def test_full_inventory_remote_matching_and_read_only_invariance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            skills, hub, mcp = self._build_fixture(base)

            before = _tree_digest(base)
            proc = _run_inventory(
                "--skills-dir", str(skills),
                "--hub-dir", str(hub),
                "--mcp-dir", str(mcp),
                "--json",
            )
            after = _tree_digest(base)

            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertEqual(before, after, "inventory.py must not mutate any file or git state")

            data = json.loads(proc.stdout)
            self.assertTrue(data["ok"])
            self.assertTrue(data["skills"]["catalog_match_verified"])

            by_name = {item["dir_name"]: item for item in data["skills"]["items"]}
            self.assertEqual(set(by_name.keys()), {"repo-docs", "rules-manager", "verify"})

            # Remote-matched + ./subpath normalized + dotfile .rules-manager does NOT mark it dirty!
            self.assertEqual(by_name["rules-manager"]["git_state"], "tracked_clean")
            self.assertTrue(by_name["rules-manager"]["in_catalog"])
            self.assertEqual(by_name["rules-manager"]["catalog_ids"], ["rules-manager"])
            self.assertEqual(len(by_name["rules-manager"]["skill_md_sha256"]), 64)

            # Foreign third_party verify must NOT falsely match local verify
            self.assertEqual(by_name["verify"]["git_state"], "tracked_modified")
            self.assertFalse(by_name["verify"]["in_catalog"])
            self.assertEqual(by_name["verify"]["catalog_ids"], [])

            # Standalone subpath=None repo-docs must NOT falsely match child dir
            self.assertEqual(by_name["repo-docs"]["git_state"], "untracked")
            self.assertFalse(by_name["repo-docs"]["in_catalog"])
            self.assertEqual(by_name["repo-docs"]["frontmatter_name"], "repo-docs")
            self.assertEqual(by_name["repo-docs"]["description"], "Manage repo docs.")

            # Dotfiles preserved intact in dirty_outside_skills
            self.assertIn(".gitignore", data["skills"]["dirty_outside_skills"])
            self.assertIn(".rules-manager", data["skills"]["dirty_outside_skills"])
            self.assertNotIn("gitignore", data["skills"]["dirty_outside_skills"])

            # presets.toml traversal blocked
            p_by_id = {p["id"]: p for p in data["rules_presets"]["items"]}
            self.assertTrue(p_by_id["minimal"]["file_exists"])
            self.assertFalse(p_by_id["minimal"]["file_escaped"])
            self.assertFalse(p_by_id["escape"]["file_exists"])
            self.assertTrue(p_by_id["escape"]["file_escaped"])

    def test_nested_subdir_catalog_match_and_hidden_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "monorepo"
            skills = repo / ".agents" / "skills"
            (skills / "alpha").mkdir(parents=True)
            (skills / "alpha" / "SKILL.md").write_text(
                "---\nname: alpha\ndescription: Alpha skill.\n---\n# Alpha\n",
                encoding="utf-8",
            )
            _init_repo(repo, "https://example.org/org/monorepo.git")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            # Add untracked beta + modify alpha
            (skills / "alpha" / "SKILL.md").write_text(
                "---\nname: alpha\ndescription: Alpha skill.\n---\n# Alpha v2\n",
                encoding="utf-8",
            )
            (skills / "beta").mkdir()
            (skills / "beta" / "SKILL.md").write_text(
                "---\nname: beta\ndescription: Beta skill.\n---\n# Beta\n",
                encoding="utf-8",
            )

            hub = base / "hub"
            hub.mkdir()
            (hub / "catalog.toml").write_text(
                'schema_version = 1\n'
                '[capabilities.alpha]\n'
                'type = "skill"\n'
                'trust = "own"\n'
                'description = "Alpha"\n'
                '[capabilities.alpha.source]\n'
                'kind = "git"\n'
                'url = "https://example.org/org/monorepo.git"\n'
                'ref = "main"\n'
                'subpath = ".agents/skills/alpha"\n',
                encoding="utf-8",
            )

            proc = _run_inventory("--skills-dir", str(skills), "--hub-dir", str(hub), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            data = json.loads(proc.stdout)
            by_name = {item["dir_name"]: item for item in data["skills"]["items"]}
            self.assertTrue(data["skills"]["git_dirty"])
            self.assertEqual(by_name["alpha"]["git_state"], "tracked_modified")
            self.assertTrue(by_name["alpha"]["in_catalog"])
            self.assertEqual(by_name["beta"]["git_state"], "untracked")
            self.assertFalse(by_name["beta"]["in_catalog"])

    def test_untracked_nested_skills_dir_and_cross_skill_rename_and_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            skills = repo / "nested" / "skills"
            (skills / "alpha").mkdir(parents=True)
            (skills / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: A\n---\n", encoding="utf-8")
            (skills / "alpha" / "helper.py").write_text("x = 1\n", encoding="utf-8")
            (skills / "beta").mkdir(parents=True)
            (skills / "beta" / "SKILL.md").write_text("---\nname: beta\ndescription: B\n---\n", encoding="utf-8")
            (skills / "gamma").mkdir(parents=True)
            (skills / "gamma" / "SKILL.md").write_text("---\nname: gamma\ndescription: G\n---\n", encoding="utf-8")

            _init_repo(repo)
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            # Staged cross-skill rename: alpha/helper.py -> beta/helper.py
            _git(repo, "mv", "nested/skills/alpha/helper.py", "nested/skills/beta/helper.py")
            # Delete gamma/SKILL.md
            _git(repo, "rm", "nested/skills/gamma/SKILL.md")

            proc = _run_inventory("--skills-dir", str(skills), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            data = json.loads(proc.stdout)
            by_name = {item["dir_name"]: item for item in data["skills"]["items"]}
            self.assertEqual(by_name["alpha"]["git_state"], "tracked_modified")
            self.assertEqual(by_name["beta"]["git_state"], "tracked_modified")
            self.assertIn("gamma", data["skills"]["deleted_skill_dirs"])

            # Untracked whole nested skills dir (-uall regression)
            repo2 = base / "repo2"
            repo2.mkdir()
            (repo2 / "README.md").write_text("hi\n", encoding="utf-8")
            _init_repo(repo2)
            _git(repo2, "add", "README.md")
            _git(repo2, "commit", "-m", "init")
            nested2 = repo2 / "nested" / "skills"
            (nested2 / "fresh").mkdir(parents=True)
            (nested2 / "fresh" / "SKILL.md").write_text("---\nname: fresh\ndescription: F\n---\n", encoding="utf-8")

            proc2 = _run_inventory("--skills-dir", str(nested2), "--json")
            self.assertEqual(proc2.returncode, 0, proc2.stderr or proc2.stdout)
            data2 = json.loads(proc2.stdout)
            self.assertTrue(data2["skills"]["git_dirty"])
            self.assertEqual(data2["skills"]["items"][0]["git_state"], "untracked")

    def test_tracked_sibling_with_untracked_skill_md_and_sha_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skills = Path(tmp) / "skills"
            d = skills / "partial"
            d.mkdir(parents=True)
            (d / "README.md").write_text("tracked sibling\n", encoding="utf-8")
            _init_repo(skills)
            _git(skills, "add", ".")
            _git(skills, "commit", "-m", "init")

            (d / "SKILL.md").write_text("---\nname: partial\ndescription: A\n---\nline1\n", encoding="utf-8")
            p1 = _run_inventory("--skills-dir", str(skills), "--json")
            self.assertEqual(p1.returncode, 0)
            i1 = json.loads(p1.stdout)["skills"]["items"][0]
            self.assertEqual(i1["git_state"], "untracked")

            # Same line count, different content -> sha256 changes!
            (d / "SKILL.md").write_text("---\nname: partial\ndescription: A\n---\nline2\n", encoding="utf-8")
            p2 = _run_inventory("--skills-dir", str(skills), "--json")
            i2 = json.loads(p2.stdout)["skills"]["items"][0]
            self.assertEqual(i1["line_count"], i2["line_count"])
            self.assertNotEqual(i1["skill_md_sha256"], i2["skill_md_sha256"])

    def test_corrupt_git_index_reports_unknown_not_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skills = Path(tmp) / "skills"
            (skills / "alpha").mkdir(parents=True)
            (skills / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: A\n---\n", encoding="utf-8")
            _init_repo(skills)
            _git(skills, "add", ".")
            _git(skills, "commit", "-m", "init")

            # Corrupt .git/index so git status/ls-files fail
            (skills / ".git" / "index").write_bytes(b"CORRUPT_INDEX_DATA")
            proc = _run_inventory("--skills-dir", str(skills), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            data = json.loads(proc.stdout)
            self.assertTrue(data["skills"]["git_incomplete"])
            self.assertIsNone(data["skills"]["git_dirty"])
            self.assertIsNotNone(data["skills"]["git_error"])
            self.assertEqual(data["skills"]["items"][0]["git_state"], "unknown")

    def test_yaml_edge_cases_binary_and_secret_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skills = Path(tmp) / "skills"
            # Indented --- inside block scalar + >-2 header
            a = skills / "block-edge"
            a.mkdir(parents=True)
            fake_tok = "ghp_" + "1234567890abcdef1234567890"
            (a / "SKILL.md").write_text(
                "---\n"
                "description: |2 # block comment\n"
                "  First line\n"
                "  ---\n"
                f"  Third line with {fake_tok}\n"
                "name: block-edge\n"
                "---\n# Body\n",
                encoding="utf-8",
            )
            # Binary NUL file
            b = skills / "bin-skill"
            b.mkdir(parents=True)
            (b / "SKILL.md").write_bytes(b"---\nname: bin\x00\n---\n")

            # URL with query secret in catalog.toml
            hub = Path(tmp) / "hub"
            hub.mkdir()
            env_k = "GITHUB" + "_TOKEN"
            q_param = "tok" + "en=abc"
            dirty_url = "https://" + "user:s3cr3t@" + f"example.org/org/repo.git?{q_param}#frag"
            (hub / "catalog.toml").write_text(
                'schema_version = 1\n'
                '[capabilities.demo]\n'
                'type = "skill"\n'
                'trust = "own"\n'
                f'description = "Uses {env_k}={fake_tok}"\n'
                '[capabilities.demo.source]\n'
                'kind = "git"\n'
                f'url = "{dirty_url}"\n'
                'ref = "main"\n'
                'subpath = "demo"\n',
                encoding="utf-8",
            )

            proc = _run_inventory("--skills-dir", str(skills), "--hub-dir", str(hub), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertNotIn(fake_tok, proc.stdout)
            self.assertNotIn("user:s3cr3t", proc.stdout)
            self.assertNotIn(q_param, proc.stdout)

            data = json.loads(proc.stdout)
            by_name = {item["dir_name"]: item for item in data["skills"]["items"]}
            self.assertEqual(by_name["block-edge"]["frontmatter_name"], "block-edge")
            self.assertIn("---", by_name["block-edge"]["description"])
            self.assertIn("[REDACTED]", by_name["block-edge"]["description"])
            self.assertTrue(by_name["bin-skill"]["binary_error"])
            self.assertEqual(data["hub"]["capabilities"][0]["source_url"], "https://example.org/org/repo.git")

    def test_error_envelopes_toml_types_and_cp1252_safety(self) -> None:
        # Unknown flag with --json emits valid JSON error envelope
        proc = _run_inventory("--json", "--unknown-flag")
        self.assertEqual(proc.returncode, 2)
        err = json.loads(proc.stdout)
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "invalid_args")

        with tempfile.TemporaryDirectory() as tmp:
            # TOML date value rejected cleanly (no uncaught TypeError)
            hub = Path(tmp) / "hub-date"
            hub.mkdir()
            (hub / "catalog.toml").write_text(
                'schema_version = 1\n[capabilities.x]\ntype = "skill"\ndescription = 2026-01-01\n',
                encoding="utf-8",
            )
            p_date = _run_inventory("--hub-dir", str(hub), "--json")
            self.assertEqual(p_date.returncode, 2)
            self.assertEqual(json.loads(p_date.stdout)["error"]["code"], "invalid_toml")

            # String "false" for default_bootstrap rejected cleanly
            hub2 = Path(tmp) / "hub-bool"
            hub2.mkdir()
            (hub2 / "catalog.toml").write_text(
                'schema_version = 1\n[capabilities.x]\ntype = "skill"\ndefault_bootstrap = "false"\n',
                encoding="utf-8",
            )
            p_bool = _run_inventory("--hub-dir", str(hub2), "--json")
            self.assertEqual(p_bool.returncode, 2)
            self.assertEqual(json.loads(p_bool.stdout)["error"]["code"], "invalid_toml")

            # Unicode metadata survives narrow CP1252 stdout encoding
            skills = Path(tmp) / "uni-skills"
            (skills / "cn").mkdir(parents=True)
            (skills / "cn" / "SKILL.md").write_text(
                "---\nname: cn\ndescription: 中文描述与符号 ✅\n---\n",
                encoding="utf-8",
            )
            p_cp = _run_inventory("--skills-dir", str(skills), "--json", env_extra={"PYTHONIOENCODING": "cp1252"})
            self.assertEqual(p_cp.returncode, 0, p_cp.stderr or p_cp.stdout)
            parsed = json.loads(p_cp.stdout)
            self.assertEqual(parsed["skills"]["items"][0]["description"], "中文描述与符号 ✅")

    def test_symlink_or_junction_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside-secret"
            outside.mkdir()
            (outside / "SKILL.md").write_text("---\nname: secret\ndescription: outside\n---\n", encoding="utf-8")
            skills = base / "skills"
            skills.mkdir()
            link = skills / "linked-skill"
            created = False
            try:
                link.symlink_to(outside, target_is_directory=True)
                created = True
            except OSError:
                if os.name == "nt":
                    p = subprocess.run(
                        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                        capture_output=True,
                        check=False,
                    )
                    created = p.returncode == 0
            if not created:
                self.skipTest("Neither symlink nor junction creation permitted in this environment")

            proc = _run_inventory("--skills-dir", str(skills), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            data = json.loads(proc.stdout)
            self.assertEqual(data["skills"]["count"], 0)
            self.assertTrue(data["skills"]["incomplete"])
            self.assertTrue(any(e["name"] == "linked-skill" for e in data["skills"]["skipped_entries"]))

    def test_effective_skill_name_bounds_redaction_and_url_hardening(self) -> None:
        sys.path.insert(0, str(SCRIPT.parent))
        import inventory as inv  # type: ignore[import-not-found]

        # R1-01: Effective skill name (source_skill_name or id) must match frontmatter_name
        cap = {
            "type": "skill",
            "id": "beta",
            "source_repo_identity": "github.com/org/skills",
            "source_subpath_valid": True,
            "source_subpath": "alpha",
            "source_skill_name": None,
        }
        in_cat, ids, mismatch = inv._match_catalog_ids("alpha", "alpha", {"github.com/org/skills"}, [cap])
        self.assertFalse(in_cat)
        self.assertEqual(ids, [])
        self.assertTrue(mismatch)

        # Missing frontmatter_name stays unverified (None)
        in_cat2, ids2, mismatch2 = inv._match_catalog_ids("alpha", None, {"github.com/org/skills"}, [cap])
        self.assertIsNone(in_cat2)
        self.assertEqual(ids2, [])
        self.assertTrue(mismatch2)

        # R2-P2-1 / R2-P2-2: malformed port, bare Windows path, %20 file://, uppercase .GIT
        self.assertIsNone(inv._normalize_repo_identity("https://example.org:badport/org/repo.git"))
        self.assertEqual(
            inv._normalize_repo_identity("https://github.com/DestineG/skills.GIT"),
            "github.com/destineg/skills",
        )
        self.assertTrue(
            (inv._normalize_repo_identity(r"D:\Projects\tools\skills") or "").startswith("file://d:/projects/tools/skills")
        )
        self.assertIn("my projects", (inv._normalize_repo_identity("file:///D:/My%20Projects/skills") or "").lower())

        # R1-08: Standalone sensitive assignments, multi-value Cookie headers, and source_ref redacted
        cookie_val = "sid=first; " + "sess" + "ion=DEMO123456789"
        for raw_label, raw_val in (("TOK" + "EN", "DEMO123456789"), ("PASS" + "WORD", "DEMO123456789"), ("COO" + "KIE", cookie_val)):
            sanitized, _ = inv._sanitize_text(f"{raw_label}: {raw_val}" if raw_label.startswith("COO") else f"{raw_label}={raw_val}")
            self.assertNotIn("DEMO123456789", sanitized or "")
            self.assertIn("[REDACTED]", sanitized or "")

        # R1-06: Empty PermissionError() on optional subdir still marks incomplete=True
        from unittest.mock import patch as _patch
        with tempfile.TemporaryDirectory() as tmp_p:
            sk = Path(tmp_p) / "sk"
            (sk / "one").mkdir(parents=True)
            (sk / "one" / "SKILL.md").write_text("---\nname: one\ndescription: ok\n---\n", encoding="utf-8")
            orig_is_dir = Path.is_dir
            def _deny_scripts(p: Path) -> bool:
                if p.name == "scripts":
                    raise PermissionError
                return orig_is_dir(p)
            with _patch.object(Path, "is_dir", _deny_scripts):
                res_p = inv._scan_skills(sk, None)
            self.assertIsNone(res_p["items"][0]["has_scripts"])
            self.assertTrue(res_p["incomplete"])

            # R1-08: source_ref and URL path with sensitive assignment are redacted in hub output
            hb = Path(tmp_p) / "hb"
            hb.mkdir()
            ref_k = "TOK" + "EN"
            hdr_k = "Coo" + "kie"
            url_secret_path = f"https://example.org/org/{ref_k}=DEMO123456789.git"
            (hb / "catalog.toml").write_text(
                'schema_version = 1\n[capabilities.demo]\ntype = "skill"\ntrust = "own"\n'
                f'description = "{hdr_k}: {cookie_val}"\n'
                f'[capabilities.demo.source]\nkind = "git"\nurl = "{url_secret_path}"\n'
                f'ref = "{ref_k}=DEMO123456789"\n',
                encoding="utf-8",
            )
            p_red = _run_inventory("--hub-dir", str(hb), "--json")
            self.assertEqual(p_red.returncode, 0, p_red.stderr or p_red.stdout)
            self.assertNotIn("DEMO123456789", p_red.stdout)
            self.assertNotIn("demo123456789", p_red.stdout.lower())

        # R1-10: Apostrophe in unquoted description does not block trailing # comment
        self.assertEqual(inv._unquote_yaml_scalar("Don't guess # trailing comment"), "Don't guess")

        # R1-07: Giant 4000-hex-digit TOML integer rejected cleanly inside error envelope
        with tempfile.TemporaryDirectory() as tmp:
            hub = Path(tmp) / "hub-bigint"
            hub.mkdir()
            (hub / "catalog.toml").write_text("schema_version = 0x" + ("f" * 4000) + "\n", encoding="utf-8")
            p_big = _run_inventory("--hub-dir", str(hub), "--json")
            self.assertEqual(p_big.returncode, 2)
            self.assertEqual(json.loads(p_big.stdout)["error"]["code"], "invalid_toml")

            # R1-09: catalog_sha256 detects comment-only byte drift
            hub2 = Path(tmp) / "hub-sha"
            hub2.mkdir()
            (hub2 / "catalog.toml").write_text("schema_version = 1\n# a\n", encoding="utf-8")
            sha_a = json.loads(_run_inventory("--hub-dir", str(hub2), "--json").stdout)["hub"]["catalog_sha256"]
            (hub2 / "catalog.toml").write_text("schema_version = 1\n# b\n", encoding="utf-8")
            sha_b = json.loads(_run_inventory("--hub-dir", str(hub2), "--json").stdout)["hub"]["catalog_sha256"]
            self.assertEqual(len(sha_a), 64)
            self.assertNotEqual(sha_a, sha_b)


if __name__ == "__main__":
    unittest.main()
