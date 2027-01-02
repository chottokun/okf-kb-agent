"""Tests for needs_reaudit propagation, correction integration, candidate guardrail, and maint-report filtering."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from okf_kb_agent.wiki.candidate import CandidateChecker
from okf_kb_agent.wiki.cli import main as cli_main
from okf_kb_agent.wiki.correction import apply_correction, assess_correction_impact
from okf_kb_agent.wiki.frontmatter import parse_frontmatter
from okf_kb_agent.wiki.maintenance import collect_unfiltered_candidates
from okf_kb_agent.wiki.sqlite_backend import SQLiteSearchBackend
from okf_kb_agent.wiki.stamp import clear_needs_reaudit, propagate_needs_reaudit


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class ReauditAndGuardrailIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        _write(self.root, "index.md", "---\nokf_version: '0.3'\n---\n# Index\n")

    def test_propagate_and_clear_needs_reaudit_and_body_immutability(self):
        _write(
            self.root,
            "concepts/parent.md",
            "---\ntype: Concept\ntitle: Parent\n---\n# Parent\n\nBase spec.\n",
        )
        child_body = "# Child\n\nSee [Parent](parent.md).\nLine stays identical.\n"
        _write(
            self.root,
            "concepts/child.md",
            f"---\ntype: Concept\ntitle: Child\n---\n{child_body}",
        )
        grand_body = "# Grand\n\nFrontmatter relation only.\n"
        _write(
            self.root,
            "concepts/grandchild.md",
            (
                "---\ntype: Concept\ntitle: Grand\n"
                "relations:\n"
                "  - rel: derives_from\n"
                "    target: concepts/child.md\n"
                f"---\n{grand_body}"
            ),
        )

        # 1-hop propagation flags child only
        res1 = propagate_needs_reaudit(
            self.root, ["concepts/parent.md"], reason="spec-update", at="2027-01-02", hops=1
        )
        self.assertEqual(res1["flagged"], ["concepts/child.md"])
        child_meta, got_child_body = parse_frontmatter(
            (self.root / "concepts/child.md").read_text(encoding="utf-8")
        )
        self.assertEqual(got_child_body, child_body)
        self.assertEqual(
            child_meta["x-okfkb-needs-reaudit"],
            [{"parent": "concepts/parent.md", "reason": "spec-update", "at": "2027-01-02"}],
        )

        # Idempotent rerun
        res_dup = propagate_needs_reaudit(
            self.root, ["concepts/parent.md"], reason="spec-update", at="2027-01-02", hops=1
        )
        self.assertEqual(res_dup["flagged"], [])
        self.assertEqual(res_dup["unchanged"], ["concepts/child.md"])

        # 2-hop propagation flags grandchild via frontmatter relations[]
        res2 = propagate_needs_reaudit(
            self.root, ["concepts/parent.md"], reason="spec-update", at="2027-01-02", hops=2
        )
        self.assertEqual(res2["flagged"], ["concepts/grandchild.md"])
        grand_meta, got_grand_body = parse_frontmatter(
            (self.root / "concepts/grandchild.md").read_text(encoding="utf-8")
        )
        self.assertEqual(got_grand_body, grand_body)
        self.assertEqual(grand_meta["x-okfkb-needs-reaudit"][0]["parent"], "concepts/child.md")

        # Clear filtered by parent
        clr = clear_needs_reaudit(self.root, ["concepts/child.md"], parent="concepts/parent.md")
        self.assertEqual(clr["changed"], ["concepts/child.md"])
        child_meta_after, _ = parse_frontmatter(
            (self.root / "concepts/child.md").read_text(encoding="utf-8")
        )
        self.assertNotIn("x-okfkb-needs-reaudit", child_meta_after)

        # CLI smoke for propagate-reaudit / clear-reaudit
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main([
                "propagate-reaudit", str(self.root), "concepts/parent.md",
                "--reason", "cli-test", "--at", "2027-01-02", "--json",
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["flagged"], ["concepts/child.md"])

        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main(["clear-reaudit", str(self.root), "concepts/child.md", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["changed"], ["concepts/child.md"])

    def test_correction_high_impact_and_propagate_reaudit(self):
        old_doc = (
            "---\ntype: Concept\ntitle: Alloy\n"
            "x-okfkb-domain:\n  chemical_symbols: [Fe, Si, B]\n"
            "---\n# Alloy\n\nSaturation is 1.2 T.\n"
        )
        new_doc = (
            "---\ntype: Concept\ntitle: Alloy\n"
            "x-okfkb-domain:\n  chemical_symbols: [Fe, Si, B, Nb]\n"
            "---\n# Alloy\n\nSaturation is 1.2 T.\n"
        )
        high_impact, reasons = assess_correction_impact(
            [("concepts/alloy.md", old_doc, new_doc, "--- a\n+++ b\n")]
        )
        self.assertTrue(high_impact)
        self.assertTrue(any("x-okfkb-domain" in r for r in reasons))

        _write(self.root, "concepts/alloy.md", old_doc)
        _write(
            self.root,
            "concepts/app.md",
            "---\ntype: Concept\ntitle: App\n---\n# App\n\nUses [Alloy](alloy.md).\n",
        )
        result = apply_correction(
            self.root,
            [{"note": "concepts/alloy.md", "old": "Saturation is 1.2 T.", "new": "Saturation is 1.3 T."}],
            reason="measurement-update",
            propagate_reaudit=True,
        )
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["reaudit_flagged"], ["concepts/app.md"])
        app_meta, _ = parse_frontmatter(
            (self.root / "concepts/app.md").read_text(encoding="utf-8")
        )
        self.assertEqual(
            app_meta["x-okfkb-needs-reaudit"][0]["reason"],
            "correction:measurement-update",
        )

    def test_candidate_checker_surfaces_guardrail_checks_without_forbidden_keys(self):
        _write(
            self.root,
            "concepts/fe-si-b-nb-cu.md",
            (
                "---\ntype: Concept\ntitle: Fe-Si-B-Nb-Cu\n"
                "tags: [fe-si-b-nb-cu, soft-magnet]\n"
                "x-okfkb-domain:\n"
                "  chemical_symbols: [Fe, Si, B, Nb, Cu]\n"
                "---\n# Fe-Si-B-Nb-Cu\n"
            ),
        )
        (self.root / "synonyms.json").write_text(
            json.dumps({
                "manual_groups": [["fe-si-b-nb-cu", "fe-si-b-p-cu"]],
                "generated_groups": [],
            }),
            encoding="utf-8",
        )
        # Inactive without okfkb-domain.yaml
        checker_off = CandidateChecker(self.root)
        res_off = checker_off.check_candidates(["fe-si-b-p-cu"])
        self.assertEqual(res_off.candidates[0].relations.guardrail_checks, [])
        self.assertNotIn("guardrail_checks", json.dumps(res_off.to_dict()))

        # Active with okfkb-domain.yaml preset
        _write(
            self.root,
            "okfkb-domain.yaml",
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    preset: chemical-composition\n"
            ),
        )
        checker = CandidateChecker(self.root)
        res = checker.check_candidates(["fe-si-b-p-cu"])
        dumped = json.dumps(res.to_dict())
        self.assertNotIn('"status"', dumped)
        self.assertNotIn('"severity"', dumped)
        self.assertNotIn('"hard_collision"', dumped)
        checks = res.candidates[0].relations.guardrail_checks
        self.assertTrue(any(c["decision"] == "SPLIT_SIBLING" for c in checks))

    def test_maint_report_suppresses_distinct_alloy_stub_merges(self):
        _write(
            self.root,
            "concepts/overview.md",
            (
                "---\ntype: Concept\ntitle: Overview\n"
                "relations:\n"
                "  - rel: compares\n"
                "    target: concepts/fe-si-b-nb-cu.md\n"
                "  - rel: compares\n"
                "    target: concepts/fe-si-b-p-cu.md\n"
                "  - rel: mentions\n"
                "    target: concepts/amorphous-ribbon.md\n"
                "  - rel: mentions\n"
                "    target: concepts/amorphous-ribbons.md\n"
                "---\n# Overview\n"
            ),
        )
        db_path = self.root / ".okf" / "index.sqlite3"
        backend = SQLiteSearchBackend(self.root, db_path=db_path, auto_sync=False)
        backend.sync()

        # Without okfkb-domain.yaml, distinct alloy stubs are NOT suppressed
        raw_off = collect_unfiltered_candidates(self.root, db_path=db_path, auto_sync=False)
        stub_merges_off = [
            key for key, item in raw_off.items()
            if item["candidate_kind"] == "stub_merge"
        ]
        self.assertTrue(
            any("fe-si-b-nb-cu" in k and "fe-si-b-p-cu" in k for k in stub_merges_off)
        )

        # With okfkb-domain.yaml enabling chemical_composition + preset
        _write(
            self.root,
            "okfkb-domain.yaml",
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    preset: chemical-composition\n"
            ),
        )
        raw = collect_unfiltered_candidates(self.root, db_path=db_path, auto_sync=False)
        stub_merges = [
            key for key, item in raw.items()
            if item["candidate_kind"] == "stub_merge"
        ]
        # Distinct alloy stems are suppressed
        self.assertFalse(any("fe-si-b-nb-cu" in k and "fe-si-b-p-cu" in k for k in stub_merges))
        # Normal lexical duplicate stub pair is preserved
        self.assertTrue(any("amorphous-ribbon" in k for k in stub_merges))


if __name__ == "__main__":
    unittest.main()
