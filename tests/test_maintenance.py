"""Tests for Phase 4 read-only maintenance report (``okf maint-report``)."""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from okf_kb_agent.wiki.cli import main
from okf_kb_agent.wiki.maintenance import build_maintenance_report
from okf_kb_agent.wiki.suppression import SuppressionStore


def _write_note(
    root: Path,
    rel: str,
    body: str,
    *,
    relations: str = "",
    revisions: str = "",
) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = ""
    if relations:
        extra += f"relations:\n{relations}\n"
    if revisions:
        extra += f"x-okfkb-revisions:\n{revisions}\n"
    text = (
        "---\n"
        "type: concept\n"
        f"title: {Path(rel).stem}\n"
        "description: Test note\n"
        "basis: observed\n"
        f"{extra}"
        "---\n\n"
        f"{body}\n"
    )
    path.write_text(text, encoding="utf-8")
    return path


def _snapshot_hashes(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if ".okf" in p.parts:
            continue
        hashes[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashes


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class TestMaintenanceReport(unittest.TestCase):
    def test_canonical_and_rules_untouched_and_no_maint_db_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_note(
                root,
                "concepts/alpha.md",
                "Alpha body.",
                relations=(
                    "  - rel: depends_on\n    target: concepts/beta.md\n"
                    "  - rel: depends-on\n    target: concepts/gamma.md"
                ),
            )
            _write_note(root, "concepts/beta.md", "Beta body.")
            _write_note(root, "concepts/gamma.md", "Gamma body.")
            (root / "okfkb-relations.yaml").write_text(
                "relations:\n"
                "  depends_on:\n"
                "    description: dependency\n",
                encoding="utf-8",
            )
            before = _snapshot_hashes(root)

            code, out, _ = _run_cli(["maint-report", str(root), "--json"])
            self.assertEqual(code, 0)
            after = _snapshot_hashes(root)
            self.assertEqual(before, after)
            self.assertFalse((root / ".okf" / "maintenance.sqlite3").exists())

            report = json.loads(out)
            self.assertTrue(report["rules_file_present"])
            self.assertFalse(report["label_dict_present"])
            self.assertGreaterEqual(report["summary"]["relation_folds"], 1)

    def test_relation_folds_and_stub_merges_and_unregistered_with_dict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_note(
                root,
                "concepts/alpha.md",
                "Alpha body.",
                relations=(
                    "  - rel: depends_on\n    target: concepts/target_node.md\n"
                    "  - rel: depends-on\n    target: concepts/target-node.md\n"
                    "  - rel: depends\n    target: concepts/beta.md\n"
                    "  - rel: cites\n    target: concepts/beta.md\n"
                    "  - rel: cits\n    target: concepts/beta.md\n"
                    "  - rel: aln\n    target: concepts/beta.md\n"
                    "  - rel: gan\n    target: concepts/beta.md\n"
                    "  - rel: old_alias\n    target: concepts/beta.md\n"
                    "  - rel: canonical_rel\n    target: concepts/beta.md\n"
                    "  - rel: custom_label\n    target: concepts/beta-note.md"
                ),
            )
            _write_note(root, "concepts/beta_note.md", "Beta note real.")
            (root / "okfkb-relations.yaml").write_text(
                "relations:\n"
                "  canonical_rel:\n"
                "    aliases:\n"
                "      - old_alias\n",
                encoding="utf-8",
            )
            (root / "okfkb-relation-labels.md").write_text(
                "# Relation Labels\n\n- `custom_label`: custom description\n",
                encoding="utf-8",
            )

            report = build_maintenance_report(root)
            self.assertTrue(report["label_dict_present"])

            fold_keys = {item["candidate_key"] for item in report["relation_folds"]}
            self.assertIn("relation_fold:depends-on|depends_on", fold_keys)
            self.assertIn("relation_fold:depends|depends_on", fold_keys)
            self.assertIn("relation_fold:cites|cits", fold_keys)
            # Registered alias pair and short unrelated labels must not be flagged
            self.assertNotIn("relation_fold:canonical_rel|old_alias", fold_keys)
            self.assertNotIn("relation_fold:aln|gan", fold_keys)

            # Stub-to-stub and stub-to-real merges
            merge_kinds = {
                item["candidate_key"]: item["kind"] for item in report["stub_merges"]
            }
            self.assertEqual(
                merge_kinds.get("stub_merge:concepts/target-node.md|concepts/target_node.md"),
                "stub_to_stub_merge",
            )
            self.assertEqual(
                merge_kinds.get("stub_merge:concepts/beta-note.md|concepts/beta_note.md"),
                "stub_to_real_match",
            )

            # Unregistered relations include label dict flag
            unreg_by_rel = {item["rel"]: item for item in report["unregistered_relations"]}
            self.assertIn("custom_label", unreg_by_rel)
            self.assertTrue(unreg_by_rel["custom_label"]["in_label_dict"])
            self.assertNotIn("canonical_rel", unreg_by_rel)
            self.assertNotIn("old_alias", unreg_by_rel)

    def test_no_rules_file_reports_all_relations_without_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_note(
                root,
                "concepts/alpha.md",
                "Alpha body.",
                relations=(
                    "  - rel: uses\n    target: concepts/beta.md\n"
                    "  - rel: uses\n    target: concepts/gamma.md\n"
                    "  - rel: mentions\n    target: concepts/beta.md"
                ),
            )
            _write_note(root, "concepts/beta.md", "Beta body.")
            _write_note(root, "concepts/gamma.md", "Gamma body.")

            report = build_maintenance_report(root)
            self.assertFalse(report["rules_file_present"])
            self.assertEqual(report["rule_health"]["errors"], [])
            unreg = [item["rel"] for item in report["unregistered_relations"]]
            self.assertEqual(unreg, ["uses", "mentions"])

    def test_rule_health_and_bilateral_discrepancies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_note(
                root,
                "concepts/a.md",
                "A body.",
                relations="  - rel: depends_on\n    target: concepts/b.md",
            )
            _write_note(
                root,
                "concepts/b.md",
                "B body.",
                relations="  - rel: depends_on\n    target: concepts/a.md",
            )
            (root / "okfkb-relations.yaml").write_text(
                "relations:\n"
                "  bad_child:\n"
                "    parent: missing_parent\n"
                "  depends_on:\n"
                "    inverse: required_by\n",
                encoding="utf-8",
            )

            report = build_maintenance_report(root)
            rh = report["rule_health"]
            self.assertGreaterEqual(len(rh["errors"]), 1)
            self.assertGreaterEqual(len(rh["orphan_inverses"]), 1)

            bd = report["bilateral_discrepancies"]
            self.assertGreaterEqual(len(bd["items"]), 1)
            self.assertEqual(bd["items"][0]["mismatch_type"], "asymmetric_same_direction")

    def test_correction_candidates_and_suppression_and_attention_footer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_note(
                root,
                "concepts/alpha.md",
                "The widget processes data reliably every morning in production.",
                revisions=(
                    "  - id: r1\n"
                    "    recorded_at: '2026-06-01T10:00:00Z'\n"
                    "    reason: revision\n"
                    "    summary: 'The widget processes data reliably every morning in production.'\n"
                    "  - id: r2\n"
                    "    recorded_at: '2026-06-02T10:00:00Z'\n"
                    "    reason: revision\n"
                    "    summary: 'The widget processes data reliably every morning in producton.'\n"
                    "  - id: r_far\n"
                    "    recorded_at: '2026-09-01T10:00:00Z'\n"
                    "    reason: revision\n"
                    "    summary: 'The widget processes data reliably every morning in productio.'"
                ),
            )

            report = build_maintenance_report(root, correction_window_days=7)
            cands = report["correction_candidates"]
            self.assertEqual(len(cands), 1)
            cand = cands[0]
            self.assertEqual(cand["note_path"], "concepts/alpha.md")
            self.assertIn("diff_preview", cand)
            self.assertNotIn("similarity", cand)
            self.assertNotIn("score", cand)
            self.assertNotIn("weight", cand)

            # Suppress candidate and verify it disappears unless --include-suppressed
            store = SuppressionStore(root)
            now = datetime(2026, 6, 3, 0, 0, 0, tzinfo=timezone.utc)
            store.add(
                cand["candidate_key"],
                "correction",
                reason="intentional edit",
                evidence_hash=cand["evidence_hash"],
                ttl_mode="ttl",
                ttl_days=10,
                now_utc=now,
            )
            r_sup = build_maintenance_report(root, now_utc=now + timedelta(days=2))
            self.assertEqual(r_sup["summary"]["correction_candidates"], 0)
            self.assertEqual(r_sup["summary"]["suppressed_count"], 1)

            r_inc = build_maintenance_report(
                root, include_suppressed=True, now_utc=now + timedelta(days=2)
            )
            self.assertEqual(r_inc["summary"]["correction_candidates"], 1)
            self.assertTrue(r_inc["correction_candidates"][0]["suppressed"])

            # After TTL expires, candidate resurfaces
            r_exp = build_maintenance_report(root, now_utc=now + timedelta(days=15))
            self.assertEqual(r_exp["summary"]["correction_candidates"], 1)
            self.assertEqual(r_exp["summary"]["resurfaced_count"], 1)
            self.assertEqual(r_exp["correction_candidates"][0]["resurface_reason"], "ttl_expired")

            # Re-reject twice more so reject_count == 3 -> appears in promotion_candidates
            store.add(
                cand["candidate_key"],
                "correction",
                reason="still intentional",
                evidence_hash=cand["evidence_hash"],
                ttl_mode="ttl",
                ttl_days=10,
                now_utc=now + timedelta(days=16),
            )
            store.add(
                cand["candidate_key"],
                "correction",
                reason="definitely intentional",
                evidence_hash=cand["evidence_hash"],
                ttl_mode="ttl",
                ttl_days=10,
                now_utc=now + timedelta(days=17),
            )

            # Insert a needs_owner_review correction_record to test attention_footer
            conn = sqlite3.connect(str(store.db_path))
            try:
                conn.execute(
                    "INSERT INTO correction_records ("
                    "record_id, created_at, status, reason, actor, target_files_json, "
                    "patch_diff, patch_sha256, high_impact, impact_reasons_json, "
                    "forced_high_impact, git_apply_check, patch_check, frontmatter_check, "
                    "validate_check, validation_errors_json, db_rebuilt, commit_status"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, '[]', 0, 'not_run', 'not_run', "
                    "'not_run', 'not_run', '[]', 0, 'not_requested')",
                    (
                        "corr-deadbeef01234567",
                        "2026-06-20T00:00:00.000000Z",
                        "needs_owner_review",
                        "high impact test",
                        "operator",
                        '["concepts/alpha.md"]',
                        "",
                        "c" * 64,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            r_footer = build_maintenance_report(root, now_utc=now + timedelta(days=18))
            footer = r_footer["attention_footer"]
            self.assertEqual(len(footer["promotion_candidates"]), 1)
            self.assertEqual(footer["promotion_candidates"][0]["reject_count"], 3)
            self.assertTrue(
                any(
                    item.get("record_id") == "corr-deadbeef01234567"
                    for item in footer["needs_attention"]
                )
            )

            # Text output includes Attention / Promotion Summary
            code, text_out, _ = _run_cli(["maint-report", str(root)])
            self.assertEqual(code, 0)
            self.assertIn("## Attention / Promotion Summary", text_out)


if __name__ == "__main__":
    unittest.main()
