"""Tests for Phase 4 sidecar suppression store and CLI (``okf suppress``)."""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from okf_kb_agent.wiki.cli import main
from okf_kb_agent.wiki.sqlite_backend import SQLiteSearchBackend
from okf_kb_agent.wiki.suppression import (
    SuppressionStore,
    compute_evidence_hash,
    evaluate_suppression,
    make_candidate_key,
)


def _write_note(root: Path, rel: str, body: str, *, relations: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    rel_block = f"relations:\n{relations}\n" if relations else ""
    text = (
        "---\n"
        "type: concept\n"
        f"title: {Path(rel).stem}\n"
        "description: Test note\n"
        "basis: observed\n"
        f"{rel_block}"
        "---\n\n"
        f"{body}\n"
    )
    path.write_text(text, encoding="utf-8")
    return path


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class TestSuppressionKeysAndEvaluation(unittest.TestCase):
    def test_candidate_key_determinism_and_directionality(self) -> None:
        self.assertEqual(
            make_candidate_key("relation_fold", "Depends_On", "depends-on"),
            make_candidate_key("relation_fold", "depends-on", "  depends_on "),
        )
        self.assertNotEqual(
            make_candidate_key("relation_fold", "depends_on", "depends-on"),
            "relation_fold:depends_on|depends_on",
        )
        self.assertEqual(
            make_candidate_key("stub_merge", "concepts/B.md", "concepts/a.md"),
            make_candidate_key("stub_merge", "concepts/a.md", "concepts/b.md"),
        )
        # Symmetric relation_candidate is order-independent
        self.assertEqual(
            make_candidate_key(
                "relation_candidate",
                "concepts/b.md", "related_to", "concepts/a.md",
                inferred_type="symmetric",
            ),
            make_candidate_key(
                "relation_candidate",
                "concepts/a.md", "related_to", "concepts/b.md",
                inferred_type="symmetric",
            ),
        )
        # Directed relation_candidate preserves direction
        self.assertNotEqual(
            make_candidate_key(
                "relation_candidate",
                "concepts/a.md", "documented_in", "refs/b.md",
                inferred_type="inverse",
            ),
            make_candidate_key(
                "relation_candidate",
                "refs/b.md", "documented_in", "concepts/a.md",
                inferred_type="inverse",
            ),
        )
        # relation_conflict is pair order-independent
        self.assertEqual(
            make_candidate_key(
                "relation_conflict",
                "a.md", "uses", "b.md", "uses",
                mismatch_type="asymmetric_same_direction",
            ),
            make_candidate_key(
                "relation_conflict",
                "b.md", "uses", "a.md", "uses",
                mismatch_type="asymmetric_same_direction",
            ),
        )
        # correction is claim-id order-independent
        self.assertEqual(
            make_candidate_key("correction", "c2", "c1", note_path="Concepts/A.md"),
            make_candidate_key("correction", "c1", "c2", note_path="concepts/a.md"),
        )

    def test_evaluate_suppression_priority_rules(self) -> None:
        base_time = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        ev1 = compute_evidence_hash({"kind": "unregistered_relation", "rel": "x", "bucket": "1-2"})
        ev2 = compute_evidence_hash({"kind": "unregistered_relation", "rel": "x", "bucket": "3-9"})

        with tempfile.TemporaryDirectory() as tmp:
            store = SuppressionStore(tmp)

            # permanent: never resurfaces even when evidence hash or reeval changes
            perm = store.add(
                "unregistered_relation:perm_rel",
                "unregistered_relation",
                reason="intentionally kept",
                evidence_hash=ev1,
                evidence_json={"rules_sha1": "old"},
                ttl_mode="permanent",
                reeval_rules={"min_usage_count": 1, "on_rules_change": True},
                now_utc=base_time,
            )
            self.assertEqual(
                evaluate_suppression(
                    perm,
                    ev2,
                    {"usage_count": 999, "rules_sha1": "new"},
                    now_utc=base_time + timedelta(days=5000),
                ),
                ("suppressed", None),
            )

            # ttl: expired takes precedence over evidence_changed
            ttl_entry = store.add(
                "unregistered_relation:ttl_rel",
                "unregistered_relation",
                reason="wait one quarter",
                evidence_hash=ev1,
                evidence_json={"rules_sha1": "old"},
                ttl_mode="ttl",
                ttl_days=30,
                reeval_rules={"min_usage_count": 10},
                reeval_note="manual note does not trigger",
                now_utc=base_time,
            )
            self.assertEqual(
                evaluate_suppression(
                    ttl_entry, ev1, {"usage_count": 2}, now_utc=base_time + timedelta(days=10)
                ),
                ("suppressed", None),
            )
            self.assertEqual(
                evaluate_suppression(
                    ttl_entry, ev2, {"usage_count": 2}, now_utc=base_time + timedelta(days=10)
                ),
                ("resurfaced", "evidence_changed"),
            )
            self.assertEqual(
                evaluate_suppression(
                    ttl_entry, ev1, {"usage_count": 10}, now_utc=base_time + timedelta(days=10)
                ),
                ("resurfaced", "reeval_trigger"),
            )
            self.assertEqual(
                evaluate_suppression(
                    ttl_entry, ev2, {"usage_count": 10}, now_utc=base_time + timedelta(days=31)
                ),
                ("resurfaced", "ttl_expired"),
            )

            # conditional: evidence change and reeval trigger resurface
            cond_entry = store.add(
                "unregistered_relation:cond_rel",
                "unregistered_relation",
                reason="watch rules",
                evidence_hash=ev1,
                evidence_json={"rules_sha1": "old"},
                ttl_mode="conditional",
                reeval_rules={"on_rules_change": True},
                now_utc=base_time,
            )
            self.assertEqual(
                evaluate_suppression(
                    cond_entry, ev1, {"rules_sha1": "old"}, now_utc=base_time + timedelta(days=400)
                ),
                ("suppressed", None),
            )
            self.assertEqual(
                evaluate_suppression(
                    cond_entry, ev1, {"rules_sha1": "new"}, now_utc=base_time + timedelta(days=5)
                ),
                ("resurfaced", "reeval_trigger"),
            )
            self.assertEqual(
                evaluate_suppression(
                    cond_entry, ev2, {"rules_sha1": "old"}, now_utc=base_time + timedelta(days=5)
                ),
                ("resurfaced", "evidence_changed"),
            )


class TestSuppressionPersistenceAndCLI(unittest.TestCase):
    def test_read_paths_do_not_create_maint_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_note(root, "concepts/alpha.md", "Alpha concept.")
            maint_db = root / ".okf" / "maintenance.sqlite3"

            code, out, _ = _run_cli(["suppress", "list", str(root), "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out), [])
            self.assertFalse(maint_db.exists())

            code, out, _ = _run_cli(["suppress", "prune", str(root), "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["count"], 0)
            self.assertFalse(maint_db.exists())

            code, _, _ = _run_cli(["suppress", "remove", str(root), "unregistered_relation:x"])
            self.assertEqual(code, 1)
            self.assertFalse(maint_db.exists())

    def test_sidecar_survives_index_sqlite_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_note(
                root,
                "concepts/alpha.md",
                "Alpha body.",
                relations="  - rel: custom_rel\n    target: concepts/beta.md",
            )
            _write_note(root, "concepts/beta.md", "Beta body.")

            # Force initial index build
            code, _, _ = _run_cli(["sqlite", str(root), "--force", "--json"])
            self.assertEqual(code, 0)
            index_db = root / ".okf" / "index.sqlite3"
            maint_db = root / ".okf" / "maintenance.sqlite3"
            self.assertTrue(index_db.exists())

            # Auto-hash suppress add
            code, out, _ = _run_cli([
                "suppress", "add", str(root), "unregistered_relation:custom_rel",
                "--kind", "unregistered_relation",
                "--reason", "not ready for rules",
                "--json",
            ])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(payload["ttl_mode"], "ttl")
            self.assertIsNotNone(payload["expires_at"])
            self.assertEqual(payload["reject_count"], 1)
            self.assertTrue(maint_db.exists())

            # Delete index.sqlite3 and rebuild
            index_db.unlink()
            code, _, _ = _run_cli(["sqlite", str(root), "--force", "--json"])
            self.assertEqual(code, 0)

            # Suppression still exists
            code, out, _ = _run_cli(["suppress", "list", str(root), "--json"])
            self.assertEqual(code, 0)
            items = json.loads(out)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["candidate_key"], "unregistered_relation:custom_rel")

    def test_cli_flag_mapping_and_missing_candidate_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_note(root, "concepts/alpha.md", "Alpha body.")

            # Missing candidate without --evidence-hash -> exit 2
            code, _, err = _run_cli([
                "suppress", "add", str(root), "unregistered_relation:nonexistent",
                "--kind", "unregistered_relation",
                "--reason", "test",
            ])
            self.assertEqual(code, 2)
            self.assertIn("not found", err)

            # Explicit --evidence-hash works and sets evidence_json='{}'
            fake_hash = "a" * 64
            code, out, _ = _run_cli([
                "suppress", "add", str(root), "unregistered_relation:cond_only",
                "--kind", "unregistered_relation",
                "--reason", "watch usage",
                "--reeval-min-usage", "5",
                "--evidence-hash", fake_hash,
                "--json",
            ])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["ttl_mode"], "conditional")
            self.assertIsNone(data["expires_at"])
            self.assertEqual(data["evidence"], {})

            # Re-add with --permanent increments reject_count and clears expires_at
            code, out, _ = _run_cli([
                "suppress", "add", str(root), "unregistered_relation:cond_only",
                "--kind", "unregistered_relation",
                "--reason", "permanent now",
                "--permanent",
                "--evidence-hash", fake_hash,
                "--json",
            ])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["ttl_mode"], "permanent")
            self.assertIsNone(data["expires_at"])
            self.assertEqual(data["reject_count"], 2)

            # --ttl-days and --permanent are mutually exclusive
            with self.assertRaises(SystemExit) as ctx:
                _run_cli([
                    "suppress", "add", str(root), "unregistered_relation:bad",
                    "--kind", "unregistered_relation",
                    "--reason", "bad",
                    "--ttl-days", "10",
                    "--permanent",
                ])
            self.assertEqual(ctx.exception.code, 2)

    def test_prune_dry_run_and_apply_and_no_weight_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_note(root, "concepts/alpha.md", "Alpha body.")
            store = SuppressionStore(root)
            past = datetime(2020, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
            store.add(
                "unregistered_relation:old_one",
                "unregistered_relation",
                reason="expired entry",
                evidence_hash="b" * 64,
                ttl_mode="ttl",
                ttl_days=5,
                now_utc=past,
            )

            # Dry-run prune leaves entry intact
            code, out, _ = _run_cli(["suppress", "prune", str(root), "--json"])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertFalse(data["applied"])
            self.assertEqual(data["count"], 1)
            self.assertEqual(len(store.list()), 1)

            # Apply prune deletes entry
            code, out, _ = _run_cli(["suppress", "prune", str(root), "--apply", "--json"])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertTrue(data["applied"])
            self.assertEqual(data["count"], 1)
            self.assertEqual(len(store.list()), 0)

            # Verify no weight/confidence/score columns in maintenance.sqlite3
            conn = sqlite3.connect(str(store.db_path))
            try:
                for table in ("maint_meta", "suppressions", "correction_records"):
                    cols = {row[1].lower() for row in conn.execute(f"PRAGMA table_info({table})")}
                    for forbidden in ("weight", "confidence", "score"):
                        self.assertNotIn(forbidden, cols, f"{table} must not have {forbidden}")
            finally:
                conn.close()

            # Ensure SQLiteSearchBackend still works cleanly
            backend = SQLiteSearchBackend(root, auto_sync=True)
            self.assertGreaterEqual(backend.stats()["documents"], 1)


if __name__ == "__main__":
    unittest.main()
