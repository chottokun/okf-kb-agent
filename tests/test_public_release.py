"""Public-release safety checks for the tracked repository."""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_guard():
    spec = importlib.util.spec_from_file_location(
        "check_public_repo", ROOT / "scripts" / "check_public_repo.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PublicReleaseTests(unittest.TestCase):
    def test_tracked_tree_passes_public_guard(self):
        result = subprocess.run(
            [sys.executable, "scripts/check_public_repo.py"],
            cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(
            result.returncode, 0,
            msg=f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")

    def test_guard_catches_planted_hygiene_violations(self):
        guard = _load_guard()
        # Construct planted strings dynamically so this test file stays clean.
        tilde_path = "~" + "/okf" + "-kb"
        abs_path = "/ho" + "me/alice/project"
        kb_name = "okf" + "-growth"
        actor = "human:" + "chottokun"
        op_req = "All notes must mirror to Google " + "Drive."
        planted = "\n".join([tilde_path, abs_path, kb_name, actor, op_req])
        findings = guard.scan_text("docs/planted.md", planted)
        joined = "\n".join(findings)
        self.assertIn("home-relative path", joined)
        self.assertIn("internal absolute path", joined)
        self.assertIn("specific local KB name", joined)
        self.assertIn("personal actor handle", joined)
        self.assertIn("operational-form requirement wording", joined)

    def test_guard_honors_allow_marker_and_changelog_skip(self):
        guard = _load_guard()
        line = "Example: " + "~" + "/my-kb  <!-- public-guard: allow -->"
        self.assertEqual(guard.scan_text("docs/example.md", line), [])
        raw_kb = "okf" + "-growth"
        self.assertEqual(guard.scan_text("CHANGELOG.md", raw_kb), [])

    def test_guard_supports_extra_forbidden_terms(self):
        guard = _load_guard()
        extra = (("forbidden local term", re.compile("my-private-host", re.I)),)
        findings = guard.scan_text(
            "docs/note.md", "Deployed on MY-PRIVATE-HOST.", extra_terms=extra)
        self.assertEqual(len(findings), 1)
        self.assertIn("forbidden local term", findings[0])

    def test_examples_do_not_claim_epo_source(self):
        for path in (ROOT / "examples" / "wiki").rglob("*.md"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("source: EPO OPS", text, msg=str(path))

    def test_guard_rejects_dot_okf_paths(self):
        guard = _load_guard()
        for rel in (".okf/index.sqlite3", ".okf/index.sqlite3-wal", "kb/.okf/cache.db"):
            self.assertTrue(
                any(pattern.search(rel) for pattern in guard.FORBIDDEN_PATHS),
                msg=rel,
            )


if __name__ == "__main__":
    unittest.main()
