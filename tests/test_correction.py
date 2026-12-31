"""Tests for Phase 4 correction patch generation, validation, and atomic apply."""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from okf_kb_agent.wiki import correction as corr_mod
from okf_kb_agent.wiki.cli import main
from okf_kb_agent.wiki.correction import (
    apply_correction,
    assess_correction_impact,
    list_correction_records,
)
from okf_kb_agent.wiki.sqlite_backend import SQLiteSearchBackend


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _sha256_tree(root: Path, *, suffix: str = ".md") -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob(f"*{suffix}")):
        if ".okf" in path.parts or ".git" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _run_cli(*argv: str) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


def _init_git_repo(repo_dir: Path) -> bool:
    try:
        res = subprocess.run(
            ["git", "init", str(repo_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            return False
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", "user.name", "Test User"],
            capture_output=True,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"],
            capture_output=True,
            check=True,
        )
        return True
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return False


def _make_sample_wiki(root: Path) -> Path:
    _write(
        root,
        "index.md",
        "---\nokf_version: '0.3'\n---\n# Index\n- [Alpha](concepts/alpha.md)\n- [Beta](concepts/beta.md)\n",
    )
    lines = [
        "---",
        "type: Concept",
        "title: Alpha",
        "basis: sourced",
        "sources:",
        "  - id: src1",
        "    resource: https://example.com/src1",
        "    title: Example Source",
        "---",
        "# Alpha",
        "",
        "This note describes teh alloy casting process.",
        "It links to [Beta](beta.md) for thermal details.",
        "Line 5 padding for ratio check.",
        "Line 6 padding for ratio check.",
        "Line 7 padding for ratio check.",
        "Line 8 padding for ratio check.",
        "Line 9 padding for ratio check.",
        "Line 10 padding for ratio check.",
        "",
    ]
    _write(root, "concepts/alpha.md", "\n".join(lines))
    _write(
        root,
        "concepts/beta.md",
        "---\ntype: Concept\ntitle: Beta\nbasis: sourced\nsources:\n  - id: src2\n    resource: https://example.com/src2\n    title: Beta Source\n---\n# Beta\n\nSee [Alpha](alpha.md).\n",
    )
    return root


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_apply_in_non_git_kb_and_db_sync(self):
        wiki = _make_sample_wiki(self.base / "wiki_nongit")
        db_path = wiki / ".okf" / "index.sqlite3"
        backend = SQLiteSearchBackend(wiki, db_path=db_path, auto_sync=False)
        backend.sync()

        # Verify old typo is searchable before correction
        code_s1, out_s1, _ = _run_cli(
            "search", str(wiki), "teh", "--claims", "--db", str(db_path), "--json"
        )
        self.assertEqual(code_s1, 0)
        self.assertTrue(len(json.loads(out_s1)["hits"]) >= 1)

        # Dry-run first, then real apply — record_ids must be distinct
        code_dr, out_dr, _ = _run_cli(
            "correct", str(wiki), "concepts/alpha.md",
            "--old", "teh alloy", "--new", "the alloy",
            "--reason", "fix typo", "--dry-run", "--json",
        )
        self.assertEqual(code_dr, 0)
        res_dr = json.loads(out_dr)
        self.assertEqual(res_dr["status"], "dry_run_ok")
        self.assertFalse(res_dr["applied"])
        self.assertEqual(res_dr["checks"]["git_apply_check"], "skipped_non_git")
        self.assertEqual(res_dr["checks"]["patch_check"], "passed")
        self.assertEqual(res_dr["checks"]["frontmatter_check"], "passed")
        self.assertEqual(res_dr["checks"]["validate_check"], "passed")
        self.assertNotIn(str(wiki.resolve()), res_dr["commit"]["suggested_command"])

        code_ap, out_ap, _ = _run_cli(
            "correct", str(wiki), "concepts/alpha.md",
            "--old", "teh alloy", "--new", "the alloy",
            "--reason", "fix typo", "--json",
        )
        self.assertEqual(code_ap, 0)
        res_ap = json.loads(out_ap)
        self.assertEqual(res_ap["status"], "applied")
        self.assertTrue(res_ap["applied"])
        self.assertTrue(res_ap["db_rebuilt"])
        self.assertNotEqual(res_dr["record_id"], res_ap["record_id"])
        self.assertIn("the alloy", (wiki / "concepts/alpha.md").read_text(encoding="utf-8"))

        # Old typo should no longer appear in claims search or history
        code_s2, out_s2, _ = _run_cli(
            "search", str(wiki), "teh", "--claims", "--db", str(db_path), "--json"
        )
        self.assertEqual(code_s2, 0)
        self.assertEqual(json.loads(out_s2)["hits"], [])

        code_h, out_h, _ = _run_cli(
            "history", str(wiki), "concepts/alpha.md", "--db", str(db_path), "--json"
        )
        self.assertEqual(code_h, 0)
        self.assertNotIn("teh alloy", out_h)

        # --history lists both attempts
        code_ch, out_ch, _ = _run_cli(
            "correct", str(wiki), "--history", "--json"
        )
        self.assertEqual(code_ch, 0)
        hist = json.loads(out_ch)
        self.assertEqual(len(hist), 2)
        self.assertEqual({r["status"] for r in hist}, {"applied", "dry_run_ok"})

    def test_apply_in_git_repo_subdir_and_commit(self):
        repo = self.base / "repo"
        if not _init_git_repo(repo):
            self.skipTest("git is not available")
        wiki = _make_sample_wiki(repo / "kb")
        # Initial commit
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "initial"],
            check=True,
            capture_output=True,
        )

        # Test apply with --commit inside a subdirectory KB
        code, out, _ = _run_cli(
            "correct", str(wiki), "concepts/alpha.md",
            "--old", "teh alloy", "--new", "the alloy",
            "--reason", "fix typo in git", "--commit", "--json",
        )
        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertEqual(res["status"], "applied")
        self.assertEqual(res["checks"]["git_apply_check"], "passed")
        self.assertEqual(res["commit"]["status"], "committed")
        self.assertTrue(res["commit"]["sha"])

        # Pre-staged change should prevent auto-commit from swallowing it
        alpha = wiki / "concepts/alpha.md"
        alpha.write_text(
            alpha.read_text(encoding="utf-8") + "\nExtra staged line.\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "-C", str(repo), "add", "--", "kb/concepts/alpha.md"],
            check=True,
            capture_output=True,
        )
        res2 = apply_correction(
            wiki,
            [{"note": "concepts/alpha.md", "old": "Line 5 padding", "new": "Line 5 note"}],
            reason="fix with staged",
            commit=True,
        )
        self.assertEqual(res2["status"], "applied")
        self.assertEqual(res2["commit"]["status"], "failed")
        self.assertIsNone(res2["commit"]["sha"])

    def test_git_apply_check_on_untracked_file(self):
        repo = self.base / "repo_untracked"
        if not _init_git_repo(repo):
            self.skipTest("git is not available")
        wiki = _make_sample_wiki(repo)
        res = apply_correction(
            wiki,
            [{"note": "concepts/alpha.md", "old": "teh alloy", "new": "the alloy"}],
            reason="fix untracked file",
            dry_run=True,
        )
        self.assertEqual(res["status"], "dry_run_ok")
        self.assertEqual(res["checks"]["git_apply_check"], "passed")

    def test_failure_modes_leave_canonical_bytes_unchanged(self):
        wiki = _make_sample_wiki(self.base / "wiki_fail")
        before = _sha256_tree(wiki)

        # target_not_found
        r_missing = apply_correction(
            wiki,
            [{"note": "concepts/alpha.md", "old": "NO_SUCH_PHRASE", "new": "NEW"}],
            reason="missing target",
        )
        self.assertEqual(r_missing["status"], "target_not_found")
        self.assertFalse(r_missing["applied"])

        # ambiguous_target (matches multiple lines)
        r_amb = apply_correction(
            wiki,
            [{"note": "concepts/alpha.md", "old": "padding for ratio check", "new": "text"}],
            reason="ambiguous target",
        )
        self.assertEqual(r_amb["status"], "ambiguous_target")
        self.assertFalse(r_amb["applied"])

        # frontmatter_check failure
        r_fm = apply_correction(
            wiki,
            [{"note": "concepts/alpha.md", "old": "---\ntype: Concept", "new": "type: Concept"}],
            reason="break frontmatter",
            force_high_impact=True,
        )
        self.assertEqual(r_fm["status"], "validation_failed")
        self.assertEqual(r_fm["checks"]["frontmatter_check"], "failed")

        # validate_wiki failure (broken link)
        r_val = apply_correction(
            wiki,
            [{"note": "concepts/alpha.md", "old": "[Beta](beta.md)", "new": "[Missing](missing.md)"}],
            reason="break link",
            force_high_impact=True,
        )
        self.assertEqual(r_val["status"], "validation_failed")
        self.assertEqual(r_val["checks"]["validate_check"], "failed")
        self.assertTrue(r_val["checks"]["validation_errors"])

        after = _sha256_tree(wiki)
        self.assertEqual(before, after)

    def test_high_impact_five_conditions(self):
        wiki = _make_sample_wiki(self.base / "wiki_hi")
        before = _sha256_tree(wiki)

        # (1) multiple files
        r_multi = apply_correction(
            wiki,
            [
                {"note": "concepts/alpha.md", "old": "teh alloy", "new": "the alloy"},
                {"note": "concepts/beta.md", "old": "See [Alpha]", "new": "See also [Alpha]"},
            ],
            reason="multi file",
        )
        self.assertEqual(r_multi["status"], "needs_owner_review")
        self.assertTrue(r_multi["high_impact"])
        self.assertTrue(any("multiple_files" in x for x in r_multi["impact_reasons"]))

        # (2) > 10 changed lines (6 deleted + 6 added = 12)
        old_block = "\n".join(f"Line {i} padding for ratio check." for i in range(5, 11))
        new_block = "\n".join(f"Line {i} updated text." for i in range(5, 11))
        hi_lines, reasons_lines = assess_correction_impact([
            ("concepts/alpha.md", old_block, new_block, "\n".join(
                ["--- a/concepts/alpha.md", "+++ b/concepts/alpha.md", "@@ -1,6 +1,6 @@"]
                + [f"-Line {i}" for i in range(5, 11)]
                + [f"+Line {i}x" for i in range(5, 11)]
            ))
        ])
        self.assertTrue(hi_lines)
        self.assertTrue(any("diff_lines_exceeded" in x for x in reasons_lines))

        # (3) > 25% ratio on file with >= 10 lines
        old_10 = "\n".join(f"line {i}" for i in range(10))
        new_10 = "\n".join(f"LINE {i}" if i < 2 else f"line {i}" for i in range(10))
        hi_ratio, reasons_ratio = assess_correction_impact([
            ("a.md", old_10, new_10, "--- a/a.md\n+++ b/a.md\n-line 0\n-line 1\n+LINE 0\n+LINE 1\n")
        ])
        self.assertTrue(hi_ratio)
        self.assertTrue(any("change_ratio_exceeded" in x for x in reasons_ratio))

        # (4) frontmatter structural key change
        r_fm = apply_correction(
            wiki,
            [{"note": "concepts/alpha.md", "old": "basis: sourced", "new": "basis: inferred"}],
            reason="change basis",
        )
        self.assertEqual(r_fm["status"], "needs_owner_review")
        self.assertTrue(
            any("frontmatter_structural_key_changed" in x for x in r_fm["impact_reasons"])
        )

        # (5) relative link target change
        r_link = apply_correction(
            wiki,
            [{"note": "concepts/alpha.md", "old": "[Beta](beta.md)", "new": "[Alpha](alpha.md)"}],
            reason="change link target",
        )
        self.assertEqual(r_link["status"], "needs_owner_review")
        self.assertTrue(any("relative_link_changed" in x for x in r_link["impact_reasons"]))

        # All high-impact rejections kept canonical files unchanged
        self.assertEqual(before, _sha256_tree(wiki))

        # --force-high-impact applies it
        code_f, out_f, _ = _run_cli(
            "correct", str(wiki), "concepts/alpha.md",
            "--old", "basis: sourced", "--new", "basis: inferred",
            "--reason", "approved basis change", "--force-high-impact", "--json",
        )
        self.assertEqual(code_f, 0)
        res_f = json.loads(out_f)
        self.assertEqual(res_f["status"], "applied")
        self.assertTrue(res_f["high_impact"])

    def test_rollback_on_write_failure(self):
        wiki = _make_sample_wiki(self.base / "wiki_rb")
        before = _sha256_tree(wiki)
        real_write = corr_mod._atomic_write_bytes
        calls = {"count": 0}

        def flaky_write(target: Path, data: bytes) -> None:
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("simulated disk full")
            real_write(target, data)

        with mock.patch.object(corr_mod, "_atomic_write_bytes", side_effect=flaky_write):
            res = apply_correction(
                wiki,
                [
                    {"note": "concepts/alpha.md", "old": "teh alloy", "new": "the alloy"},
                    {"note": "concepts/beta.md", "old": "See [Alpha]", "new": "See also [Alpha]"},
                ],
                reason="rollback test",
                force_high_impact=True,
            )

        self.assertEqual(res["status"], "apply_failed_rolled_back")
        self.assertFalse(res["applied"])
        self.assertEqual(before, _sha256_tree(wiki))

    def test_history_does_not_create_maint_db(self):
        wiki = _make_sample_wiki(self.base / "wiki_hist")
        maint_db = wiki / ".okf" / "maintenance.sqlite3"
        self.assertFalse(maint_db.exists())
        records = list_correction_records(wiki)
        self.assertEqual(records, [])
        self.assertFalse(maint_db.exists())

    def test_spec_file_and_path_escape(self):
        wiki = _make_sample_wiki(self.base / "wiki_spec")
        spec_file = self.base / "spec.json"
        spec_file.write_text(
            json.dumps({
                "edits": [
                    {"note": "concepts/alpha.md", "old": "teh alloy", "new": "the alloy"}
                ]
            }),
            encoding="utf-8",
        )
        code, out, _ = _run_cli(
            "correct", str(wiki), "--spec", str(spec_file),
            "--reason", "via spec", "--json",
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "applied")

        code_esc, _, err_esc = _run_cli(
            "correct", str(wiki), "../escape.md",
            "--old", "a", "--new", "b", "--reason", "escape",
        )
        self.assertEqual(code_esc, 2)
        self.assertIn("escapes", err_esc)


if __name__ == "__main__":
    unittest.main()
