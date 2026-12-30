#!/usr/bin/env python3
"""Standalone unittest suite for rules-manager (pure Python 3.11+ stdlib).

Note: All synthetic secret test strings are constructed dynamically so this file
contains zero literal credential patterns on disk (R5-W03).
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

SKILL_ROOT = Path(__file__).resolve().parent.parent
RULESCTL = SKILL_ROOT / "scripts" / "rulesctl.py"


def load_rulesctl_module() -> Any:
    spec = importlib.util.spec_from_file_location("rulesctl_mod", RULESCTL)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["rulesctl_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


def run_cli(
    *args: str, cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(RULESCTL), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def run_json(*args: str, cwd: Path | None = None) -> tuple[int, dict[str, Any]]:
    proc = run_cli(*args, "--json", cwd=cwd)
    data = json.loads(proc.stdout)
    return proc.returncode, data


class RulesManagerStaticTests(unittest.TestCase):
    def test_all_files_utf8_no_bom_lf_skipping_git(self) -> None:
        files = [
            p
            for p in SKILL_ROOT.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and ".git" not in p.parts
        ]
        self.assertGreaterEqual(len(files), 8)
        for path in files:
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM in {path}")
            self.assertNotIn(b"\r", raw, f"CRLF/CR in {path}")
            raw.decode("utf-8")

    def test_skill_frontmatter_presets_secret_clean_and_skill_dir_invocation(self) -> None:
        skill_md = SKILL_ROOT / "SKILL.md"
        text = skill_md.read_text(encoding="utf-8")
        lines = text.split("\n")
        self.assertEqual(lines[0], "---")
        end_idx = lines.index("---", 1)
        meta: dict[str, str] = {}
        for line in lines[1:end_idx]:
            if ":" in line:
                k, raw_v = line.split(":", 1)
                v = raw_v.strip()
                is_quoted = (
                    (v.startswith('"') and v.endswith('"'))
                    or (v.startswith("'") and v.endswith("'"))
                )
                if not is_quoted:
                    self.assertNotIn(": ", v, f"Unquoted ': ' in YAML scalar: {line!r}")
                meta[k.strip()] = v[1:-1] if is_quoted else v
        self.assertEqual(meta.get("name"), "rules-manager")
        desc = meta.get("description", "")
        self.assertTrue(desc)
        self.assertLessEqual(len(desc), 250)
        self.assertIn("<skill_dir>/scripts/rulesctl.py", text)
        self.assertNotIn("python3 scripts/rulesctl.py", text)

        mod = load_rulesctl_module()
        presets = mod.load_presets()
        for preset in presets.values():
            block = mod.render_managed_block(preset)
            mod.lint_secrets(block, Path(preset.file))


class RulesCtlLifecycleTests(unittest.TestCase):
    def test_list_show_and_redacted_cli_errors(self) -> None:
        """R5-W05: Untrusted CLI values MUST NOT be reflected verbatim in JSON errors."""
        with tempfile.TemporaryDirectory() as other_cwd:
            rc, data = run_json("list", cwd=Path(other_cwd))
            self.assertEqual(rc, 0)
            self.assertTrue(data["ok"])
            ids = {item["id"]: item for item in data["results"]}
            for name in (
                "minimal-safe",
                "strict-engineering",
                "research-ml",
                "project-minimal",
                "project-strict",
            ):
                self.assertIn(name, ids)

            # Untrusted secret-shaped CLI args MUST NOT appear in JSON error output.
            untrusted = "UNTRUSTED_" + "VALUE_999"
            for bad_cmd in (
                ("show", untrusted),
                ("apply", untrusted, "--host", "agy"),
                ("status", "--host", untrusted),
                ("list", "--scope", untrusted),
                ("apply", "minimal-safe", "--host", "agy", f"--{untrusted}"),
            ):
                with self.subTest(bad_cmd=bad_cmd):
                    rc_bad, err_data = run_json(*bad_cmd, cwd=Path(other_cwd))
                    self.assertEqual(rc_bad, 2)
                    self.assertFalse(err_data["ok"])
                    joined = " ".join(err_data["errors"])
                    self.assertNotIn(untrusted, joined)

    def test_apply_switch_and_remove_newly_created_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()

            rc_dry, dry_data = run_json(
                "apply",
                "minimal-safe",
                "--host",
                "agy,claude,codex",
                "--user-home",
                str(home),
                "--dry-run",
            )
            self.assertEqual(rc_dry, 0)
            self.assertFalse((home / ".gemini" / "config" / "AGENTS.md").exists())
            self.assertFalse((home / ".rules-manager").exists())
            self.assertTrue(all(r["action"] == "dry-run:applied" for r in dry_data["results"]))

            rc, apply_data = run_json(
                "apply", "minimal-safe", "--host", "agy,claude,codex", "--user-home", str(home)
            )
            self.assertEqual(rc, 0)
            self.assertTrue(all(r["action"] == "applied" for r in apply_data["results"]))

            rc_sw, sw_data = run_json(
                "apply", "research-ml", "--host", "agy,claude,codex", "--user-home", str(home)
            )
            self.assertEqual(rc_sw, 0)
            self.assertTrue(all(r["action"] == "switched" for r in sw_data["results"]))

            rc_rm, rm_data = run_json(
                "remove", "--host", "agy,claude,codex", "--user-home", str(home)
            )
            self.assertEqual(rc_rm, 0)
            self.assertTrue(all(r["action"] == "deleted_new_file" for r in rm_data["results"]))
            self.assertFalse((home / ".gemini" / "config" / "AGENTS.md").exists())

    def test_byte_exact_external_content_bare_cr_and_crlf_footer_switch(self) -> None:
        """DEF-33, R2-W01, R3-W02 & R4-W08: Byte-exact preservation across bare CR, CRLF footer, and blank lines."""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            agy_file = home / ".gemini" / "config" / "AGENTS.md"
            agy_file.parent.mkdir(parents=True)

            # Bare CR b"x\r"
            agy_file.write_bytes(b"x\r")
            self.assertEqual(
                run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home))[0], 0
            )
            self.assertEqual(
                run_json("apply", "research-ml", "--host", "agy", "--user-home", str(home))[0], 0
            )
            self.assertEqual(run_json("remove", "--host", "agy", "--user-home", str(home))[0], 0)
            self.assertEqual(agy_file.read_bytes(), b"x\r")

            # CRLF footer after end marker preserved on switch
            agy_file.write_bytes(b"")
            self.assertEqual(
                run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home))[0], 0
            )
            agy_file.write_bytes(agy_file.read_bytes().replace(b"\n", b"\r\n") + b"Footer\r\n")
            self.assertEqual(
                run_json("apply", "research-ml", "--host", "agy", "--user-home", str(home))[0], 0
            )
            self.assertIn(b"<!-- rules-manager:end -->\r\nFooter\r\n", agy_file.read_bytes())
            self.assertEqual(run_json("remove", "--host", "agy", "--user-home", str(home))[0], 0)
            self.assertEqual(agy_file.read_bytes(), b"Footer\r\n")

            # Note\n\n before begin preserved
            agy_file.write_bytes(b"Header\n")
            self.assertEqual(
                run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home))[0], 0
            )
            cur = agy_file.read_bytes().decode("utf-8")
            idx = cur.index("<!-- rules-manager:begin")
            agy_file.write_bytes((cur[:idx] + "Note\n\n" + cur[idx:]).encode("utf-8"))
            self.assertEqual(run_json("remove", "--host", "agy", "--user-home", str(home))[0], 0)
            self.assertEqual(agy_file.read_bytes(), b"Header\n\nNote\n\n")

    def test_rollback_protects_external_edits_and_preserves_backups_on_rollback_failure(self) -> None:
        """R4-W01, R4-W03 & R5-W01: Rollback verifies written bytes, refuses to overwrite external edits, and preserves backups on failure."""
        mod = load_rulesctl_module()
        with tempfile.TemporaryDirectory() as tmp:
            # Case 1: Clean rollback deletes backups and restores target #1 when target #2 fails.
            home1 = Path(tmp) / "home1"
            agy1 = home1 / ".gemini" / "config" / "AGENTS.md"
            claude1 = home1 / ".claude" / "CLAUDE.md"
            agy1.parent.mkdir(parents=True)
            claude1.parent.mkdir(parents=True)
            agy1.write_bytes(b"# Original AGY\n")
            claude1.write_bytes(b"# Original Claude\n")

            orig_create_backup = mod.LedgerStore.create_backup

            def race_second_clean(
                self_store: Any, target: Path, reason: str, data: dict[str, Any], **kw: Any
            ) -> str | None:
                res = orig_create_backup(self_store, target, reason, data, **kw)
                if target == claude1:
                    claude1.write_bytes(b"# Concurrent Claude Edit\n")
                return res

            buf1 = io.StringIO()
            with mock.patch.object(mod.LedgerStore, "create_backup", race_second_clean):
                with contextlib.redirect_stdout(buf1):
                    rc1 = mod.main(
                        ["apply", "minimal-safe", "--host", "agy,claude", "--user-home", str(home1), "--json"]
                    )
            self.assertEqual(rc1, mod.EXIT_CONFLICT)
            self.assertEqual(agy1.read_bytes(), b"# Original AGY\n")
            self.assertEqual(claude1.read_bytes(), b"# Concurrent Claude Edit\n")
            baks1 = list((home1 / ".rules-manager" / "backups").glob("*.bak"))
            self.assertEqual(baks1, [])

            # Case 2 (R5-W01): Target #1 is modified EXTERNALLY after our write and before target #2 fails ->
            # rollback MUST NOT overwrite external edit on target #1, MUST keep recovery backup, and MUST report rollback error!
            home2 = Path(tmp) / "home2"
            agy2 = home2 / ".gemini" / "config" / "AGENTS.md"
            claude2 = home2 / ".claude" / "CLAUDE.md"
            agy2.parent.mkdir(parents=True)
            claude2.parent.mkdir(parents=True)
            agy2.write_bytes(b"# Original AGY 2\n")
            claude2.write_bytes(b"# Original Claude 2\n")

            def race_both_targets(
                self_store: Any, target: Path, reason: str, data: dict[str, Any], **kw: Any
            ) -> str | None:
                res = orig_create_backup(self_store, target, reason, data, **kw)
                if target == claude2:
                    # External editor edits AGY *after* AGY was written, AND Claude concurrently changes!
                    agy2.write_bytes(b"# External Edit On AGY After Commit\n")
                    claude2.write_bytes(b"# Concurrent Claude Edit 2\n")
                return res

            buf2 = io.StringIO()
            with mock.patch.object(mod.LedgerStore, "create_backup", race_both_targets):
                with contextlib.redirect_stdout(buf2):
                    rc2 = mod.main(
                        ["apply", "minimal-safe", "--host", "agy,claude", "--user-home", str(home2), "--json"]
                    )
            self.assertNotEqual(rc2, 0)
            env2 = json.loads(buf2.getvalue())
            self.assertFalse(env2["ok"])
            # AGY's external edit MUST NOT have been clobbered by rollback!
            self.assertEqual(agy2.read_bytes(), b"# External Edit On AGY After Commit\n")
            # Recovery backup MUST be preserved on disk and reported in errors!
            kept_baks = list((home2 / ".rules-manager" / "backups").glob("*.bak"))
            self.assertGreaterEqual(len(kept_baks), 1)
            self.assertTrue(any("Rollback skipped" in e for e in env2["errors"]))
            self.assertTrue(any("Recovery backups preserved" in e for e in env2["errors"]))

    def test_ancestor_directory_junction_rejected_before_any_write(self) -> None:
        """R5-W02: Symlink or Windows NTFS junction on ancestor dir (.gemini/config or .rules-manager) exits 3 with ZERO writes."""
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside_dir"
            outside.mkdir()

            def _make_dir_link(target: Path, link: Path) -> bool:
                if os.name == "nt":
                    import _winapi

                    _winapi.CreateJunction(str(target), str(link))
                    return True
                os.symlink(target, link, target_is_directory=True)
                return True

            # 1. Target ancestor ~/.gemini/config is a junction/symlink -> exit 3, ZERO writes to outside_dir!
            home1 = Path(tmp) / "home_junc_target"
            (home1 / ".gemini").mkdir(parents=True)
            _make_dir_link(outside, home1 / ".gemini" / "config")
            rc1, d1 = run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home1))
            self.assertEqual(rc1, 3)
            self.assertFalse(d1["ok"])
            self.assertEqual(list(outside.iterdir()), [])

            # 2. ~/.rules-manager itself is a junction/symlink -> exit 3, ZERO writes!
            home2 = Path(tmp) / "home_junc_store"
            home2.mkdir()
            _make_dir_link(outside, home2 / ".rules-manager")
            rc2, d2 = run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home2))
            self.assertEqual(rc2, 3)
            self.assertFalse(d2["ok"])
            self.assertEqual(list(outside.iterdir()), [])
            self.assertFalse((home2 / ".gemini" / "config" / "AGENTS.md").exists())

            # 3. ~/.rules-manager/backups is a junction/symlink -> exit 3, ZERO writes!
            home3 = Path(tmp) / "home_junc_bak"
            (home3 / ".rules-manager").mkdir(parents=True)
            _make_dir_link(outside, home3 / ".rules-manager" / "backups")
            rc3, d3 = run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home3))
            self.assertEqual(rc3, 3)
            self.assertFalse(d3["ok"])
            self.assertEqual(list(outside.iterdir()), [])

            # 4 (R6-W01): --project <junction> AND --user-home <junction> rejected BEFORE .resolve() -> exit 3, ZERO writes!
            home4 = Path(tmp) / "home_real"
            home4.mkdir()
            proj_junc = Path(tmp) / "proj_junc"
            _make_dir_link(outside, proj_junc)
            rc4, d4 = run_json(
                "apply", "project-minimal", "--project", str(proj_junc), "--user-home", str(home4)
            )
            self.assertEqual(rc4, 3)
            self.assertFalse(d4["ok"])
            self.assertEqual(list(outside.iterdir()), [])

            home_junc = Path(tmp) / "user_home_junc"
            _make_dir_link(outside, home_junc)
            rc5, d5 = run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home_junc))
            self.assertEqual(rc5, 3)
            self.assertFalse(d5["ok"])
            self.assertEqual(list(outside.iterdir()), [])

    def test_hardlink_and_non_recursive_os_replace_failure_guard(self) -> None:
        """R4-W02 & R5-W07: Hard-links rejected (exit 3); real_replace mock intercepts target once without recursion."""
        mod = load_rulesctl_module()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home_hl"
            agy = home / ".gemini" / "config" / "AGENTS.md"
            other = Path(tmp) / "other_hl.md"
            agy.parent.mkdir(parents=True)
            agy.write_bytes(b"# Shared\n")
            os.link(agy, other)
            rc_hl, _ = run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home))
            self.assertEqual(rc_hl, 3)
            self.assertEqual(other.read_bytes(), b"# Shared\n")

            # R5-W07: Capture real_replace BEFORE patching so backups delegate cleanly and target is intercepted once!
            home2 = Path(tmp) / "home_replace_fail"
            agy2 = home2 / ".gemini" / "config" / "AGENTS.md"
            agy2.parent.mkdir(parents=True)
            agy2.write_bytes(b"# Intact Original Content\n")

            real_replace = os.replace
            intercepted: list[Path] = []

            def failing_replace(src: Any, dst: Any) -> None:
                if Path(dst).resolve() == agy2.resolve():
                    intercepted.append(Path(dst))
                    raise OSError("Simulated replace failure")
                real_replace(src, dst)

            buf = io.StringIO()
            with mock.patch.object(mod.os, "replace", failing_replace):
                with contextlib.redirect_stdout(buf):
                    rc_fail = mod.main(
                        ["apply", "minimal-safe", "--host", "agy", "--user-home", str(home2), "--json"]
                    )
            self.assertEqual(rc_fail, 1)
            self.assertEqual(len(intercepted), 1)
            self.assertEqual(agy2.read_bytes(), b"# Intact Original Content\n")
            # Orphan backup from failed apply must have been cleaned up!
            baks = list((home2 / ".rules-manager" / "backups").glob("*.bak"))
            self.assertEqual(baks, [])

    def test_comprehensive_secret_lint_and_zero_false_positives(self) -> None:
        """R4-W06 & R5-W03: Catch JSON, inline Markdown, *_PASS/*_PWD/*_AUTH/*_KEY, prefixes, JWTs, high-entropy; allow English prose."""
        # Dynamically construct synthetic secret vectors so test_rulesctl.py has zero literal tokens on disk.
        gh_tok = "gh" + "p_" + "1234567890ABCDEF1234567890"
        jwt_tok = (
            "e" + "yJ" + "hbGciOiJIUzI1NiJ9."
            + "e" + "yJ" + "zdWIiOiIxMjM0In0."
            + "sig123456"
        )
        high_ent = "".join(f"{c}{i % 10}" for i, c in enumerate("AbCdEfGhIjKlMnOpQrSt"))
        secret_payloads = [
            f"# Rules\n{gh_tok}\n".encode("utf-8"),
            ("# Rules\n" + "API_" + "KEY=" + "supersecretvalue9876\n").encode("utf-8"),
            ("# Rules\n" + "DB_" + "PASS=" + "hunter2prod\n").encode("utf-8"),
            ("# Rules\n" + "APP_" + "PWD=" + "mysecretpwd99\n").encode("utf-8"),
            ('# Rules\n{"' + "pass" + 'word": "' + 'secret123"}\n').encode("utf-8"),
            ('# Rules\n{"' + "au" + 'th":"' + 'FAKE_DEMO_123"}\n').encode("utf-8"),
            ('# Rules\n{"' + "ke" + 'y":"' + 'demo_val_123"}\n').encode("utf-8"),
            ("# Rules\nUse `" + "api_" + "key = my_secret_val` here\n").encode("utf-8"),
            ("# Rules\n" + "pass" + "word: hunter2value\n").encode("utf-8"),
            (f"# Rules\nAuthorization: {'Be' + 'arer'} {jwt_tok}\n").encode("utf-8"),
            f"# Rules\n{high_ent}\n".encode("utf-8"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for idx, payload in enumerate(secret_payloads):
                with self.subTest(secret_idx=idx):
                    home = Path(tmp) / f"sec_{idx}"
                    agy = home / ".gemini" / "config" / "AGENTS.md"
                    agy.parent.mkdir(parents=True)
                    agy.write_bytes(payload)
                    rc, data = run_json(
                        "apply", "minimal-safe", "--host", "agy", "--user-home", str(home)
                    )
                    self.assertEqual(rc, 5, f"Failed to catch secret idx={idx}: {data}")
                    self.assertFalse(data["ok"])
                    self.assertEqual(agy.read_bytes(), payload)
                    self.assertFalse((home / ".rules-manager" / "backups").exists())

            # Benign English prose and placeholders MUST PASS!
            home_ok = Path(tmp) / "sec_prose_ok"
            agy_ok = home_ok / ".gemini" / "config" / "AGENTS.md"
            agy_ok.parent.mkdir(parents=True)
            benign = (
                "# Team Rules\n"
                "Never commit credentials, " + "be" + "arer tokens, or private keys.\n"
                "Protect secrets: never print API keys.\n"
                "token_budget = 4000\n"
                "API_" + "KEY=${API_KEY}\n"
            ).encode("utf-8")
            agy_ok.write_bytes(benign)
            rc_ok, d_ok = run_json(
                "apply", "minimal-safe", "--host", "agy", "--user-home", str(home_ok)
            )
            self.assertEqual(rc_ok, 0, d_ok)

    def test_restore_f5_05_f5_15_and_f5_16(self) -> None:
        """R5-W04: Strict baseline validation (F5-05), untouched remove backup after external EOL edits (F5-15), contradictory snapshot exits 4 (F5-16)."""
        with tempfile.TemporaryDirectory() as tmp:
            # 1 (F5-15): User externally removes insertion newline AND final newline before `remove` -> `restore` MUST exit 0!
            home1 = Path(tmp) / "home_f515"
            agy1 = home1 / ".gemini" / "config" / "AGENTS.md"
            agy1.parent.mkdir(parents=True)
            agy1.write_bytes(b"# User\n")
            self.assertEqual(
                run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home1))[0], 0
            )
            # Remove blank insertion newline before begin AND trailing newline after end marker.
            txt = agy1.read_bytes().decode("utf-8")
            txt = txt.replace("# User\n\n<!--", "# User\n<!--").rstrip("\n")
            agy1.write_bytes(txt.encode("utf-8"))
            rc_rm, rm_data = run_json("remove", "--host", "agy", "--user-home", str(home1))
            self.assertEqual(rc_rm, 0)
            rc_res, res_data = run_json("restore", "--host", "agy", "--user-home", str(home1))
            self.assertEqual(rc_res, 0, res_data)
            self.assertEqual(agy1.read_bytes(), txt.encode("utf-8"))

            # 2 (F5-05 & F5-16): Tampered/missing baseline_snapshot, tampered orig_prefix_sha256,
            # tampered insert_suffix_eols, AND contradictory existed_before=False/existed_empty=True ALL exit 4 with ZERO writes!
            bak_path = rm_data["results"][0]["backup_path"]
            ledger_f = home1 / ".rules-manager" / "ledger.json"
            clean_ledger = json.loads(ledger_f.read_text(encoding="utf-8"))
            agy1.write_bytes(b"# Sentinel Before Tampered Restore\n")

            def mutate(mutator: Any) -> dict[str, Any]:
                cloned = json.loads(json.dumps(clean_ledger))
                for entries in cloned["backup_history"].values():
                    for e in entries:
                        if e["backup_path"] == bak_path:
                            mutator(e)
                return cloned

            bad_mutations = [
                # Missing baseline_snapshot on managed backup (F5-05)
                lambda e: e.update({"baseline_snapshot": None}),
                # Tampered orig_prefix_sha256 (F5-05)
                lambda e: e["baseline_snapshot"].update({"orig_prefix_sha256": "0" * 64}),
                # Tampered orig_prefix_lf_sha256 (F5-05)
                lambda e: e["baseline_snapshot"].update({"orig_prefix_lf_sha256": "1" * 64}),
                # Tampered insert_suffix_eols / insert_suffix_sep (F5-05)
                lambda e: e["baseline_snapshot"].update({"insert_suffix_eols": 0, "insert_suffix_sep": ""}),
                # Contradictory existed_before=False + existed_empty=True MUST exit 4, NOT 1! (F5-16)
                lambda e: e["baseline_snapshot"].update({"existed_before": False, "existed_empty": True}),
            ]
            for idx, mut in enumerate(bad_mutations):
                with self.subTest(bad_restore_case=idx):
                    ledger_f.write_text(json.dumps(mutate(mut), indent=2) + "\n", encoding="utf-8")
                    rc, data = run_json(
                        "restore", "--host", "agy", "--backup", bak_path, "--user-home", str(home1)
                    )
                    self.assertEqual(rc, 4, f"case={idx} expected 4, got {rc}: {data}")
                    self.assertFalse(data["ok"])
                    self.assertEqual(agy1.read_bytes(), b"# Sentinel Before Tampered Restore\n")

    def test_tamper_zero_byte_lock_empty_paths_and_runtime_recursion_boundary(self) -> None:
        """R4-W05, R4-W07 & R4-W09."""
        with tempfile.TemporaryDirectory() as tmp:
            # 0-byte rules.lock stays 0 bytes on tampered preflight
            home = Path(tmp) / "home"
            lock_f = home / ".rules-manager" / "rules.lock"
            lock_f.parent.mkdir(parents=True)
            lock_f.write_bytes(b"")
            agy = home / ".gemini" / "config" / "AGENTS.md"
            agy.parent.mkdir(parents=True)
            agy.write_bytes(b"<!-- rules-manager:broken -->\n")
            rc_t, _ = run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home))
            self.assertEqual(rc_t, 4)
            self.assertEqual(lock_f.read_bytes(), b"")

            # Empty path flags exit 2
            for bad_args in (
                ("status", "--user-home", ""),
                ("status", "--project", "   "),
                ("restore", "--host", "agy", "--backup", "", "--user-home", tmp),
            ):
                rc_e, d_e = run_json(*bad_args)
                self.assertEqual(rc_e, 2)
                self.assertFalse(d_e["ok"])

            # Deeply nested JSON -> RecursionError caught in JSON envelope
            home_r = Path(tmp) / "home_rec"
            led_r = home_r / ".rules-manager" / "ledger.json"
            led_r.parent.mkdir(parents=True)
            led_r.write_text(("[" * 2000) + ("]" * 2000), encoding="utf-8")
            rc_r, d_r = run_json("status", "--user-home", str(home_r))
            self.assertEqual(rc_r, 1)
            self.assertFalse(d_r["ok"])

    def test_round7_regressions_self_backups_precedence_redaction_and_json_help(self) -> None:
        """R6-W03, R6-W04 (Case A & B), R6-W05, R6-W06 & R6-W09."""
        with tempfile.TemporaryDirectory() as tmp:
            # 1 (R6-W03): High-entropy >=32-char component inside --project path is redacted in JSON errors!
            hi_dir_name = "".join(f"{c}{i % 10}" for i, c in enumerate("AbCdEfGhIjKlMnOpQrSt"))
            hi_proj = Path(tmp) / hi_dir_name
            hi_proj.mkdir()
            home_red = Path(tmp) / "home_red"
            home_red.mkdir()
            rc_red, d_red = run_json("restore", "--project", str(hi_proj), "--user-home", str(home_red))
            self.assertEqual(rc_red, 1)
            self.assertFalse(d_red["ok"])
            joined_err = " ".join(d_red["errors"])
            self.assertNotIn(hi_dir_name, joined_err)
            self.assertIn("[REDACTED]", joined_err)

            # 2 (R6-W04 Case A): Home A applies -> Home B switches (untracked managed file) -> Home B restores (MUST exit 0!).
            home_a = Path(tmp) / "homeA"
            home_b = Path(tmp) / "homeB"
            proj = Path(tmp) / "shared_proj"
            home_a.mkdir()
            home_b.mkdir()
            proj.mkdir()
            self.assertEqual(
                run_json("apply", "project-minimal", "--project", str(proj), "--user-home", str(home_a))[0],
                0,
            )
            self.assertEqual(
                run_json("apply", "project-strict", "--project", str(proj), "--user-home", str(home_b))[0],
                0,
            )
            rc_res_a, res_a = run_json("restore", "--project", str(proj), "--user-home", str(home_b))
            self.assertEqual(rc_res_a, 0, res_a)
            self.assertIn("RULES_CANARY_PROJECT_MINIMAL_V1", (proj / "AGENTS.md").read_text(encoding="utf-8"))

            # 3 (R6-W04 Case B): Pre-restore safety backup of an UNMANAGED file can itself be restored cleanly (exit 0!).
            home_b2 = Path(tmp) / "homeB2"
            home_b2.mkdir()
            agy_b2 = home_b2 / ".gemini" / "config" / "AGENTS.md"
            self.assertEqual(
                run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home_b2))[0], 0
            )
            self.assertEqual(run_json("remove", "--host", "agy", "--user-home", str(home_b2))[0], 0)
            # Write unmanaged content, restore managed backup (creates pre-restore safety backup), then restore that safety backup!
            agy_b2.write_bytes(b"# Unmanaged User Draft\n")
            rc_r1, d_r1 = run_json("restore", "--host", "agy", "--user-home", str(home_b2))
            self.assertEqual(rc_r1, 0, d_r1)
            safety_bak = d_r1["results"][0]["pre_restore_backup"]
            self.assertIsNotNone(safety_bak)
            rc_r2, d_r2 = run_json(
                "restore", "--host", "agy", "--backup", safety_bak, "--user-home", str(home_b2)
            )
            self.assertEqual(rc_r2, 0, d_r2)
            self.assertEqual(agy_b2.read_bytes(), b"# Unmanaged User Draft\n")

            # 4 (R6-W06): Backup file SHA-256 mismatch on disk MUST return exit 4 (tampered), NOT exit 1!
            bak_file = Path(d_r1["results"][0]["backup_path"])
            bak_file.write_bytes(bak_file.read_bytes() + b"\n<!-- corrupted -->\n")
            rc_sha_bad, d_sha_bad = run_json(
                "restore", "--host", "agy", "--backup", str(bak_file), "--user-home", str(home_b2)
            )
            self.assertEqual(rc_sha_bad, 4, d_sha_bad)
            self.assertFalse(d_sha_bad["ok"])

            # 5 (R6-W05): Multi-target preflight with BOTH tampered (4) and secret-lint (5) returns exit 4 in BOTH orders!
            home_p = Path(tmp) / "home_prec"
            agy_p = home_p / ".gemini" / "config" / "AGENTS.md"
            claude_p = home_p / ".claude" / "CLAUDE.md"
            agy_p.parent.mkdir(parents=True)
            claude_p.parent.mkdir(parents=True)
            agy_p.write_bytes(b"<!-- rules-manager:broken -->\n")
            claude_p.write_bytes(("# Rules\n" + "API_" + "KEY=supersecretvalue9876\n").encode("utf-8"))
            for order in ("agy,claude", "claude,agy"):
                rc_p, d_p = run_json(
                    "apply", "minimal-safe", "--host", order, "--user-home", str(home_p)
                )
                self.assertEqual(rc_p, 4, f"order={order}: {d_p}")
                self.assertFalse(d_p["ok"])
                self.assertGreaterEqual(len(d_p["errors"]), 2)

            # 6 (R6-W09 & R7-W08): --json + help flags (--help, -h, -hh) emit JSON envelope (exit 0);
            # invalid subcommand + --json --help still exits 2!
            for help_cmd in (
                ("--json", "--help"),
                ("list", "--json", "--help"),
                ("list", "--json", "-hh"),
                ("apply", "--json", "-h"),
            ):
                proc_h = run_cli(*help_cmd)
                self.assertEqual(proc_h.returncode, 0, proc_h.stderr)
                env_h = json.loads(proc_h.stdout)
                self.assertEqual(env_h["schema_version"], 1)
                self.assertTrue(env_h["ok"])
                self.assertIn("help", env_h["results"])
                self.assertTrue(env_h["results"]["help"].strip())
                self.assertEqual(env_h["errors"], [])

            for bad_help_cmd in (
                ("bogus", "--json", "--help"),
                ("list", "--scope", "bogus", "--json", "-h"),
            ):
                proc_bad_h = run_cli(*bad_help_cmd)
                self.assertEqual(proc_bad_h.returncode, 2, bad_help_cmd)
                env_bh = json.loads(proc_bad_h.stdout)
                self.assertFalse(env_bh["ok"])

    def test_round8_regressions_cross_home_remove_validation_secrets_redaction_and_guards(
        self,
    ) -> None:
        """R7-W01..R7-W07."""
        with tempfile.TemporaryDirectory() as tmp:
            # 1 (R7-W01): Home A applies minimal -> Home B applies strict -> Home A removes -> Home A restores (MUST exit 0!).
            home_a = Path(tmp) / "homeA"
            home_b = Path(tmp) / "homeB"
            proj = Path(tmp) / "shared_proj"
            home_a.mkdir()
            home_b.mkdir()
            proj.mkdir()
            self.assertEqual(
                run_json("apply", "project-minimal", "--project", str(proj), "--user-home", str(home_a))[0],
                0,
            )
            self.assertEqual(
                run_json("apply", "project-strict", "--project", str(proj), "--user-home", str(home_b))[0],
                0,
            )
            rc_rm_a, d_rm_a = run_json("remove", "--project", str(proj), "--user-home", str(home_a))
            self.assertEqual(rc_rm_a, 0, d_rm_a)
            rc_res_a, d_res_a = run_json("restore", "--project", str(proj), "--user-home", str(home_a))
            self.assertEqual(rc_res_a, 0, d_res_a)
            self.assertIn("RULES_CANARY_PROJECT_STRICT_V1", (proj / "AGENTS.md").read_text(encoding="utf-8"))

            # 2 (R7-W02): Tampered active ledger baseline (insert_suffix_eols=3) MUST reject `remove` with exit 4 and ZERO writes!
            home_t = Path(tmp) / "home_tampered_active"
            home_t.mkdir()
            agy_t = home_t / ".gemini" / "config" / "AGENTS.md"
            self.assertEqual(
                run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home_t))[0], 0
            )
            # Add extra user blank lines + footer after block
            agy_t.write_bytes(agy_t.read_bytes() + b"\n\n# Keep My Blank Lines\n")
            before_rm_bytes = agy_t.read_bytes()
            led_t = home_t / ".rules-manager" / "ledger.json"
            led_obj = json.loads(led_t.read_text(encoding="utf-8"))
            for rec in led_obj["targets"].values():
                rec["insert_suffix_eols"] = 3
                rec["insert_suffix_sep"] = "\n\n\n"
            led_t.write_text(json.dumps(led_obj, indent=2) + "\n", encoding="utf-8")
            rc_t_rm, d_t_rm = run_json("remove", "--host", "agy", "--user-home", str(home_t))
            self.assertEqual(rc_t_rm, 4, d_t_rm)
            self.assertFalse(d_t_rm["ok"])
            self.assertEqual(agy_t.read_bytes(), before_rm_bytes)

            # 3 (R7-W03): Alphabetic auth-header credential, URL query secrets, and slash-containing Base64 high-entropy secrets all exit 5!
            auth_word = "Be" + "arer"
            b64_slash = (
                "Ab12Cd34Ef" + "/" + "Gh56Ij78Kl90Mn1" + "/" + "Op23Qr45St67Uv89" + "=="
            )
            b64_slash_nopad = (
                "".join(f"{c}{i % 10}" for i, c in enumerate("aBcDeFgHiJkLmNo"))
                + "/"
                + "X9y8Z7w6"
            )
            r7_secrets = [
                f"# Rules\nAuthorization: {auth_word} abcdefghijklmnop\n".encode("utf-8"),
                f"# Rules\n{auth_word} MySecretToken\n".encode("utf-8"),
                ("# Rules\nhttps://example.org/api?" + "tok" + "en=demo123\n").encode("utf-8"),
                ("# Rules\nhttps://example.org/api?x=1&" + "api_" + "key=abc123\n").encode("utf-8"),
                ("# Rules\nhttps://example.org/api?" + "pass" + "word=val999\n").encode("utf-8"),
                f"# Rules\n{b64_slash}\n".encode("utf-8"),
                f"# Rules\n{b64_slash_nopad}\n".encode("utf-8"),
            ]
            for idx, payload in enumerate(r7_secrets):
                with self.subTest(r7_case=idx):
                    h_s = Path(tmp) / f"r7sec_{idx}"
                    f_s = h_s / ".gemini" / "config" / "AGENTS.md"
                    f_s.parent.mkdir(parents=True)
                    f_s.write_bytes(payload)
                    rc_s, d_s = run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(h_s))
                    self.assertEqual(rc_s, 5, f"r7_secret={idx}: {d_s}")
                    self.assertFalse((h_s / ".rules-manager" / "backups").exists())

            # Benign URL placeholder (<TOKEN>) and normal English prose / file paths MUST still pass!
            h_ok = Path(tmp) / "r7_benign"
            f_ok = h_ok / ".gemini" / "config" / "AGENTS.md"
            f_ok.parent.mkdir(parents=True)
            f_ok.write_bytes(
                (
                    "# Benign\n"
                    "See https://example.org/docs/guide/getting-started?"
                    + "tok"
                    + "en=<TOKEN>\n"
                    "Use "
                    + auth_word
                    + " <TOKEN> headers when calling authenticated APIs.\n"
                ).encode("utf-8")
            )
            rc_ok_r7, d_ok_r7 = run_json(
                "apply", "minimal-safe", "--host", "agy", "--user-home", str(h_ok)
            )
            self.assertEqual(rc_ok_r7, 0, d_ok_r7)

            # 4 (R7-W04): Redact secret-shaped fields inside results[] of status --json and apply --dry-run --json!
            hi_seg = "".join(f"{c}{i % 10}" for i, c in enumerate("AbCdEfGhIjKlMnOpQrSt"))
            hi_proj = Path(tmp) / hi_seg
            hi_proj.mkdir()
            h_res = Path(tmp) / "home_results_redact"
            h_res.mkdir()
            sk_fake_id = "s" + "k-tampered123456"
            (hi_proj / "AGENTS.md").write_bytes(
                f"<!-- rules-manager:begin id={sk_fake_id} sha={'0' * 64} -->\nbody\n<!-- rules-manager:end -->\n".encode(
                    "utf-8"
                )
            )
            rc_st_red, d_st_red = run_json(
                "status", "--project", str(hi_proj), "--user-home", str(h_res)
            )
            self.assertEqual(rc_st_red, 4)
            raw_json_st = json.dumps(d_st_red)
            self.assertNotIn(hi_seg, raw_json_st)
            self.assertNotIn(sk_fake_id, raw_json_st)
            self.assertIn("[REDACTED]", raw_json_st)

            hi_proj2 = Path(tmp) / (hi_seg + "2")
            hi_proj2.mkdir()
            rc_dr_red, d_dr_red = run_json(
                "apply", "project-minimal", "--project", str(hi_proj2), "--user-home", str(h_res), "--dry-run"
            )
            self.assertEqual(rc_dr_red, 0)
            self.assertNotIn(hi_seg, json.dumps(d_dr_red))
            self.assertIn("[REDACTED]", json.dumps(d_dr_red))

            # 5 (R7-W05): Default Path.home() pointing to a junction/symlink (when --user-home omitted) exits 3 with ZERO writes!
            outside_home = Path(tmp) / "outside_default_home"
            outside_home.mkdir()
            junc_home = Path(tmp) / "default_home_junc"
            if os.name == "nt":
                import _winapi

                _winapi.CreateJunction(str(outside_home), str(junc_home))
            else:
                os.symlink(outside_home, junc_home, target_is_directory=True)
            junc_env = os.environ.copy()
            junc_env["USERPROFILE"] = str(junc_home)
            junc_env["HOME"] = str(junc_home)
            p_def = run_cli("apply", "minimal-safe", "--host", "agy", "--json", env=junc_env)
            self.assertEqual(p_def.returncode, 3, p_def.stdout + p_def.stderr)
            self.assertEqual(list(outside_home.iterdir()), [])

            # 6 (R7-W06 & R7-W07): Missing `size` in backup entry exits 4; hard-linked backup file exits 3 (incl. --dry-run)!
            home_b = Path(tmp) / "home_bak_checks"
            home_b.mkdir()
            self.assertEqual(
                run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home_b))[0], 0
            )
            rc_brm, d_brm = run_json("remove", "--host", "agy", "--user-home", str(home_b))
            self.assertEqual(rc_brm, 0)
            bak_p = Path(d_brm["results"][0]["backup_path"])

            # R7-W07: Hard-linked backup file MUST fail closed with exit 3 even in --dry-run (both implicit & explicit --backup)!
            bak_hl = Path(tmp) / "bak_hardlink.bak"
            os.link(bak_p, bak_hl)
            try:
                rc_hl_dry, _ = run_json(
                    "restore", "--host", "agy", "--user-home", str(home_b), "--dry-run"
                )
                self.assertEqual(rc_hl_dry, 3)
                rc_hl_exp, _ = run_json(
                    "restore",
                    "--host",
                    "agy",
                    "--backup",
                    str(bak_p),
                    "--user-home",
                    str(home_b),
                    "--dry-run",
                )
                self.assertEqual(rc_hl_exp, 3)
                rc_hl_real, _ = run_json("restore", "--host", "agy", "--user-home", str(home_b))
                self.assertEqual(rc_hl_real, 3)
            finally:
                bak_hl.unlink()

            # R7-W07: Explicit --backup passing through a junction/symlink MUST fail closed with exit 3!
            junc_bak_dir = Path(tmp) / "bak_dir_junc"
            if os.name == "nt":
                import _winapi

                _winapi.CreateJunction(str(bak_p.parent), str(junc_bak_dir))
            else:
                os.symlink(bak_p.parent, junc_bak_dir, target_is_directory=True)
            rc_junc_bak, _ = run_json(
                "restore",
                "--host",
                "agy",
                "--backup",
                str(junc_bak_dir / bak_p.name),
                "--user-home",
                str(home_b),
                "--dry-run",
            )
            self.assertEqual(rc_junc_bak, 3)

            # R7-W06: Missing `size` field in backup entry MUST fail closed with exit 4!
            led_b = home_b / ".rules-manager" / "ledger.json"
            led_b_obj = json.loads(led_b.read_text(encoding="utf-8"))
            for entries in led_b_obj["backup_history"].values():
                for e in entries:
                    e.pop("size", None)
            led_b.write_text(json.dumps(led_b_obj, indent=2) + "\n", encoding="utf-8")
            rc_nosz, d_nosz = run_json("restore", "--host", "agy", "--user-home", str(home_b))
            self.assertEqual(rc_nosz, 4, d_nosz)
            self.assertFalse(d_nosz["ok"])

    def test_round9_d14_cross_home_stale_remove_idempotency_and_restore_active_baseline_guard(
        self,
    ) -> None:
        """R8-W01 (F8-01), R8-W02 (F8-02 / D-14) & R8-W03 (F8-03)."""
        with tempfile.TemporaryDirectory() as tmp:
            # 1 (R8-W01 / F8-01 Case A): b"x" -> Home A apply minimal -> Home B remove ->
            # user writes b"x\n" -> Home B apply strict -> Home A remove MUST NOT strip user's \n!
            home_a1 = Path(tmp) / "homeA1"
            home_b1 = Path(tmp) / "homeB1"
            proj1 = Path(tmp) / "proj_f801_x"
            home_a1.mkdir()
            home_b1.mkdir()
            proj1.mkdir()
            f1 = proj1 / "AGENTS.md"
            f1.write_bytes(b"x")
            self.assertEqual(
                run_json("apply", "project-minimal", "--project", str(proj1), "--user-home", str(home_a1))[0],
                0,
            )
            self.assertEqual(
                run_json("remove", "--project", str(proj1), "--user-home", str(home_b1))[0], 0
            )
            f1.write_bytes(b"x\n")
            self.assertEqual(
                run_json("apply", "project-strict", "--project", str(proj1), "--user-home", str(home_b1))[0],
                0,
            )
            rc_rm1, d_rm1 = run_json("remove", "--project", str(proj1), "--user-home", str(home_a1))
            self.assertEqual(rc_rm1, 0, d_rm1)
            after_rm1 = f1.read_bytes()
            self.assertNotEqual(after_rm1, b"x")
            self.assertTrue(after_rm1.startswith(b"x\n"), repr(after_rm1))

            # 2 (R8-W01 / F8-01 Case B): absent -> Home A apply minimal -> Home B remove ->
            # user creates 0-byte file -> Home B apply strict -> Home A remove MUST NOT delete 0-byte file!
            home_a2 = Path(tmp) / "homeA2"
            home_b2 = Path(tmp) / "homeB2"
            proj2 = Path(tmp) / "proj_f801_zero"
            home_a2.mkdir()
            home_b2.mkdir()
            proj2.mkdir()
            f2 = proj2 / "AGENTS.md"
            self.assertEqual(
                run_json("apply", "project-minimal", "--project", str(proj2), "--user-home", str(home_a2))[0],
                0,
            )
            self.assertEqual(
                run_json("remove", "--project", str(proj2), "--user-home", str(home_b2))[0], 0
            )
            f2.write_bytes(b"")
            self.assertEqual(
                run_json("apply", "project-strict", "--project", str(proj2), "--user-home", str(home_b2))[0],
                0,
            )
            # Dry-run must also predict cleared_to_empty (NOT deleted_new_file)
            rc_dry2, d_dry2 = run_json(
                "remove", "--project", str(proj2), "--user-home", str(home_a2), "--dry-run"
            )
            self.assertEqual(rc_dry2, 0, d_dry2)
            self.assertEqual(d_dry2["results"][0]["action"], "dry-run:cleared_to_empty")
            rc_rm2, d_rm2 = run_json("remove", "--project", str(proj2), "--user-home", str(home_a2))
            self.assertEqual(rc_rm2, 0, d_rm2)
            self.assertEqual(d_rm2["results"][0]["action"], "cleared_to_empty")
            self.assertTrue(f2.exists())
            self.assertEqual(f2.read_bytes(), b"")

            # 3 (R8-W02 / D-14): Cross-home remove -> restore -> remove is 100% consistent/idempotent
            # AND same-home switch -> remove -> restore -> remove preserves exact original baselines!
            for tag, init_bytes in (
                ("absent", None),
                ("external", b"external"),
                ("crlf_ws", b"\t \r\n"),
            ):
                with self.subTest(d14_cross_home=tag):
                    ha = Path(tmp) / f"ha_{tag}"
                    hb = Path(tmp) / f"hb_{tag}"
                    pr = Path(tmp) / f"pr_cross_{tag}"
                    ha.mkdir()
                    hb.mkdir()
                    pr.mkdir()
                    pf = pr / "AGENTS.md"
                    if init_bytes is not None:
                        pf.write_bytes(init_bytes)
                    self.assertEqual(
                        run_json("apply", "project-minimal", "--project", str(pr), "--user-home", str(ha))[0],
                        0,
                    )
                    self.assertEqual(
                        run_json("apply", "project-strict", "--project", str(pr), "--user-home", str(hb))[0],
                        0,
                    )
                    rc_r1, d_r1 = run_json("remove", "--project", str(pr), "--user-home", str(ha))
                    self.assertEqual(rc_r1, 0, d_r1)
                    exists_after_1 = pf.exists()
                    bytes_after_1 = pf.read_bytes() if exists_after_1 else None
                    rc_res, d_res = run_json("restore", "--project", str(pr), "--user-home", str(ha))
                    self.assertEqual(rc_res, 0, d_res)
                    rc_r2, d_r2 = run_json("remove", "--project", str(pr), "--user-home", str(ha))
                    self.assertEqual(rc_r2, 0, d_r2)
                    self.assertEqual(pf.exists(), exists_after_1)
                    self.assertEqual(pf.read_bytes() if pf.exists() else None, bytes_after_1)
                    self.assertEqual(d_r2["results"][0]["action"], d_r1["results"][0]["action"])

                with self.subTest(d14_same_home=tag):
                    hs = Path(tmp) / f"hs_{tag}"
                    prs = Path(tmp) / f"pr_same_{tag}"
                    hs.mkdir()
                    prs.mkdir()
                    pfs = prs / "AGENTS.md"
                    if init_bytes is not None:
                        pfs.write_bytes(init_bytes)
                    self.assertEqual(
                        run_json("apply", "project-minimal", "--project", str(prs), "--user-home", str(hs))[0],
                        0,
                    )
                    self.assertEqual(
                        run_json("apply", "project-strict", "--project", str(prs), "--user-home", str(hs))[0],
                        0,
                    )
                    self.assertEqual(
                        run_json("remove", "--project", str(prs), "--user-home", str(hs))[0], 0
                    )
                    if init_bytes is None:
                        self.assertFalse(pfs.exists())
                    else:
                        self.assertEqual(pfs.read_bytes(), init_bytes)
                    self.assertEqual(
                        run_json("restore", "--project", str(prs), "--user-home", str(hs))[0], 0
                    )
                    self.assertEqual(
                        run_json("remove", "--project", str(prs), "--user-home", str(hs))[0], 0
                    )
                    if init_bytes is None:
                        self.assertFalse(pfs.exists())
                    else:
                        self.assertEqual(pfs.read_bytes(), init_bytes)

            # 4 (R8-W03 / F8-03): Tampered active ledger targets[key] MUST fail closed with exit 4
            # in BOTH `restore --dry-run` AND `restore` with ZERO writes and ZERO new backups!
            home_f803 = Path(tmp) / "home_f803"
            home_f803.mkdir()
            agy_f803 = home_f803 / ".gemini" / "config" / "AGENTS.md"
            self.assertEqual(
                run_json("apply", "minimal-safe", "--host", "agy", "--user-home", str(home_f803))[0], 0
            )
            self.assertEqual(
                run_json("apply", "research-ml", "--host", "agy", "--user-home", str(home_f803))[0], 0
            )
            before_bytes = agy_f803.read_bytes()
            bak_dir = home_f803 / ".rules-manager" / "backups"
            baks_before = sorted(p.name for p in bak_dir.glob("*.bak"))
            led_f803 = home_f803 / ".rules-manager" / "ledger.json"
            led_obj = json.loads(led_f803.read_text(encoding="utf-8"))
            for rec in led_obj["targets"].values():
                rec["insert_suffix_eols"] = 3
            led_f803.write_text(json.dumps(led_obj, indent=2) + "\n", encoding="utf-8")

            rc_res_dry, d_res_dry = run_json(
                "restore", "--host", "agy", "--user-home", str(home_f803), "--dry-run"
            )
            self.assertEqual(rc_res_dry, 4, d_res_dry)
            self.assertFalse(d_res_dry["ok"])
            self.assertEqual(agy_f803.read_bytes(), before_bytes)
            self.assertEqual(sorted(p.name for p in bak_dir.glob("*.bak")), baks_before)

            rc_res_real, d_res_real = run_json(
                "restore", "--host", "agy", "--user-home", str(home_f803)
            )
            self.assertEqual(rc_res_real, 4, d_res_real)
            self.assertFalse(d_res_real["ok"])
            self.assertEqual(agy_f803.read_bytes(), before_bytes)
            self.assertEqual(sorted(p.name for p in bak_dir.glob("*.bak")), baks_before)


if __name__ == "__main__":
    unittest.main()
