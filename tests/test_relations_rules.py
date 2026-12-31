"""Unit tests for relation rule loading, inheritance, and R1-R5 diagnostics (U4)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from okf_kb_agent.wiki.relations_rules import (
    RELATIONS_FILENAME,
    load_relation_rules,
)
from okf_kb_agent.wiki.validate import validate_relations_file, validate_wiki


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class RelationRulesTests(unittest.TestCase):
    def test_missing_rules_file_falls_back_flat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rs = load_relation_rules(tmp)
            self.assertFalse(rs.present)
            self.assertEqual(rs.canonicalize("depends_on"), "depends_on")
            self.assertIsNone(rs.effective("depends_on"))
            self.assertEqual(rs.diagnostics, [])
            self.assertEqual(validate_relations_file(tmp), [])

    def test_single_parent_inheritance_and_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / RELATIONS_FILENAME,
                (
                    "version: 1\n"
                    "relations:\n"
                    "  depends_on:\n"
                    "    inverse: required_by\n"
                    "    transitive: true\n"
                    "    symmetric: false\n"
                    "    aliases:\n"
                    "      - relies_on\n"
                    "  required_by:\n"
                    "    inverse: depends_on\n"
                    "  strictly_depends_on:\n"
                    "    parent: depends_on\n"
                    "    transitive: false\n"
                    "  softly_depends_on:\n"
                    "    parent: depends_on\n"
                    "  contrasts_with:\n"
                    "    symmetric: true\n"
                ),
            )
            rs = load_relation_rules(root)
            self.assertTrue(rs.present)
            self.assertEqual(rs.errors(), [])
            self.assertEqual(rs.canonicalize("relies_on"), "depends_on")
            self.assertTrue(rs.effective("depends_on").transitive)
            self.assertFalse(rs.effective("strictly_depends_on").transitive)
            self.assertEqual(rs.effective("strictly_depends_on").inverse, "required_by")
            self.assertTrue(rs.effective("softly_depends_on").transitive)
            self.assertEqual(
                rs.descendants("depends_on"),
                ["softly_depends_on", "strictly_depends_on"],
            )

    def test_r1_undefined_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / RELATIONS_FILENAME,
                (
                    "version: 1\n"
                    "relations:\n"
                    "  child_rel:\n"
                    "    parent: missing_parent\n"
                    "  grandchild:\n"
                    "    parent: child_rel\n"
                    "  ok_rel:\n"
                    "    symmetric: true\n"
                ),
            )
            rs = load_relation_rules(root)
            self.assertEqual([d.code for d in rs.errors()], ["R1"])
            self.assertTrue(rs.effective("child_rel").disabled)
            self.assertTrue(rs.effective("grandchild").disabled)
            self.assertFalse(rs.effective("ok_rel").disabled)

    def test_r2_parent_cycle_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / RELATIONS_FILENAME,
                (
                    "version: 1\n"
                    "relations:\n"
                    "  a:\n"
                    "    parent: b\n"
                    "    transitive: true\n"
                    "  b:\n"
                    "    parent: a\n"
                    "  c:\n"
                    "    parent: b\n"
                    "  healthy:\n"
                    "    symmetric: true\n"
                ),
            )
            rs = load_relation_rules(root)
            self.assertTrue(any(d.code == "R2" for d in rs.errors()))
            self.assertTrue(rs.effective("a").disabled)
            self.assertTrue(rs.effective("b").disabled)
            self.assertTrue(rs.effective("c").disabled)
            self.assertFalse(rs.effective("healthy").disabled)

    def test_r3_symmetric_inverse_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / RELATIONS_FILENAME,
                (
                    "version: 1\n"
                    "relations:\n"
                    "  bad_sym:\n"
                    "    symmetric: true\n"
                    "    inverse: other_rel\n"
                    "  other_rel:\n"
                    "    symmetric: false\n"
                ),
            )
            rs = load_relation_rules(root)
            self.assertTrue(any(d.code == "R3" for d in rs.errors()))
            self.assertTrue(rs.effective("bad_sym").disabled)
            self.assertFalse(rs.effective("other_rel").disabled)

    def test_r4_inverse_asymmetry_conflict_and_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / RELATIONS_FILENAME,
                (
                    "version: 1\n"
                    "relations:\n"
                    "  a:\n"
                    "    inverse: b\n"
                    "  b:\n"
                    "    inverse: c\n"
                    "  c:\n"
                    "    symmetric: false\n"
                    "  d:\n"
                    "    inverse: implicit_inv\n"
                ),
            )
            rs = load_relation_rules(root)
            self.assertTrue(any(d.code == "R4" and d.severity == "error" for d in rs.diagnostics))
            self.assertTrue(any(d.code == "R4" and d.severity == "warning" for d in rs.diagnostics))
            self.assertTrue(rs.effective("a").disabled)
            self.assertTrue(rs.effective("b").disabled)
            self.assertFalse(rs.effective("d").disabled)

    def test_r5_alias_collision_and_validate_wiki_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "index.md", "---\nokf_version: '0.3'\n---\n# KB\n")
            _write(
                root / "concepts" / "one.md",
                "---\ntype: concept\ntitle: One\n---\nBody.\n",
            )
            _write(
                root / RELATIONS_FILENAME,
                (
                    "version: 1\n"
                    "relations:\n"
                    "  rel_a:\n"
                    "    aliases:\n"
                    "      - shared_alias\n"
                    "      - rel_b\n"
                    "  rel_b:\n"
                    "    aliases:\n"
                    "      - shared_alias\n"
                ),
            )
            report = validate_wiki(root)
            self.assertFalse(report.ok)
            self.assertTrue(any("[R5]" in err for err in report.errors))


if __name__ == "__main__":
    unittest.main()
