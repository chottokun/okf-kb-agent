"""Unit tests for derived SQLite schema, virtual stubs, and temporal claims (U2/U3)."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from okf_kb_agent.wiki.sqlite_backend import SQLiteSearchBackend
from okf_kb_agent.wiki.temporal_query import claim_history, search_claims


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class SQLiteTemporalTests(unittest.TestCase):
    def _build_kb(self, root: Path) -> None:
        _write(
            root / "index.md",
            "---\nokf_version: '0.3'\n---\n# Test KB\n",
        )
        _write(
            root / "concepts" / "event-sourcing.md",
            (
                "---\n"
                "type: concept\n"
                "title: Event Sourcing\n"
                "event_at: \"2005\"\n"
                "generated:\n"
                "  by: builder\n"
                "  at: \"2026-12-31T00:00:00Z\"\n"
                "relations:\n"
                "  - rel: documented_in\n"
                "    target: refs/fowler-2005.md\n"
                "x-okfkb-revisions:\n"
                "  - id: rev-old\n"
                "    recorded_at: \"2025-03-10T09:00:00+09:00\"\n"
                "    event_at: \"2005\"\n"
                "    reason: revision\n"
                "    summary: Old event sourcing belief\n"
                "  - id: rev-typo\n"
                "    recorded_at: \"2025-04-01T09:00:00+09:00\"\n"
                "    reason: correction\n"
                "    summary: Should never be stored\n"
                "---\n"
                "Updated event sourcing definition.\n"
            ),
        )
        _write(
            root / "concepts" / "audit-log.md",
            (
                "---\n"
                "type: concept\n"
                "title: Audit Log\n"
                "event_at: null\n"
                "generated:\n"
                "  by: builder\n"
                "  at: \"2026-12-31T00:00:00Z\"\n"
                "---\n"
                "Event log with unknown event time.\n"
            ),
        )
        _write(
            root / "refs" / "fowler-2005.md",
            (
                "---\n"
                "type: reference\n"
                "title: Fowler 2005\n"
                "event_at: \"2005-12-12\"\n"
                "generated:\n"
                "  by: builder\n"
                "  at: \"2026-12-31T00:00:00Z\"\n"
                "relations:\n"
                "  - rel: introduces\n"
                "    target: concepts/event-sourcing.md\n"
                "  - rel: introduces\n"
                "    target: concepts/cqrs-projection.md\n"
                "---\n"
                "Reference introducing event sourcing.\n"
            ),
        )

    def test_no_weight_columns_in_derived_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            db = Path(tmp) / "index.sqlite3"
            self._build_kb(root)
            backend = SQLiteSearchBackend(root, db_path=db, auto_sync=True)
            conn = sqlite3.connect(backend.db_path)
            try:
                for table in (
                    "okf_nodes",
                    "claims",
                    "explicit_relations",
                    "relation_rules_cache",
                    "relation_candidates",
                ):
                    cols = {
                        row[1].lower()
                        for row in conn.execute(f"PRAGMA table_info({table})")
                    }
                    self.assertFalse(
                        cols & {"weight", "confidence", "score"},
                        f"unexpected weight column in {table}: {cols}",
                    )
            finally:
                conn.close()

    def test_idempotent_rebuild_and_virtual_stub_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            db1 = Path(tmp) / "db1.sqlite3"
            db2 = Path(tmp) / "db2.sqlite3"
            self._build_kb(root)

            b1 = SQLiteSearchBackend(root, db_path=db1, auto_sync=True)
            b2 = SQLiteSearchBackend(root, db_path=db2, auto_sync=True)
            s1, s2 = b1.stats(), b2.stats()
            self.assertEqual(s1["nodes"], 3)
            self.assertEqual(s1["virtual_stubs"], 1)
            self.assertEqual(s1["claims"], s2["claims"])
            self.assertEqual(s1["explicit_relations"], s2["explicit_relations"])

            # Normal search must NOT return virtual stubs
            hits = b1.search("cqrs")
            self.assertEqual([h.node for h in hits], [])

            # Stub listing shows provenance
            stubs = b1.list_stubs()
            self.assertEqual(len(stubs), 1)
            self.assertEqual(stubs[0]["node_key"], "concepts/cqrs-projection.md")
            self.assertEqual(stubs[0]["in_degree"], 1)
            self.assertEqual(
                stubs[0]["provenance"][0]["src_note"], "refs/fowler-2005.md"
            )

            # Realize the stub without touching refs/fowler-2005.md
            _write(
                root / "concepts" / "cqrs-projection.md",
                (
                    "---\n"
                    "type: concept\n"
                    "title: CQRS Projection\n"
                    "---\n"
                    "Realized projection note.\n"
                ),
            )
            b1.sync()
            self.assertEqual(b1.stats()["virtual_stubs"], 0)
            self.assertEqual(b1.stats()["nodes"], 4)
            self.assertEqual(b1.list_stubs(), [])

    def test_as_of_event_as_of_and_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            db = Path(tmp) / "index.sqlite3"
            self._build_kb(root)
            backend = SQLiteSearchBackend(root, db_path=db, auto_sync=True)

            # Past recorded snapshot returns old revision only
            past = search_claims(backend, "event", as_of="2025-06-01")
            self.assertEqual(
                [h["claim_key"] for h in past["hits"]], ["rev-old"]
            )
            self.assertIn("Old event sourcing belief", past["hits"][0]["snippet"])

            # Current recorded snapshot returns updated notes only
            now = search_claims(backend, "event")
            self.assertTrue(all(h["valid_to"] is None for h in now["hits"]))

            # Correction entry must never appear in claims or history
            hist = claim_history(backend, "concepts/event-sourcing.md")
            self.assertEqual([h["claim_key"] for h in hist], ["rev-old", "__note__"])
            self.assertEqual(hist[0]["replace_reason"], "initial")
            self.assertIsNotNone(hist[0]["valid_to"])
            self.assertEqual(hist[1]["replace_reason"], "revision")
            self.assertEqual(hist[1]["supersedes_claim_id"], hist[0]["claim_id"])
            self.assertIsNone(hist[1]["valid_to"])

            # Event time filter separates coarse_overlap and unknown
            ev_res = search_claims(backend, "event", event_as_of="2005-06-15")
            es_hit = next(
                h for h in ev_res["hits"] if h["note_path"] == "concepts/event-sourcing.md"
            )
            self.assertEqual(es_hit["event_time_match"], "coarse_overlap")
            self.assertEqual(
                [u["note_path"] for u in ev_res["unknown_event_time"]],
                ["concepts/audit-log.md"],
            )

            # strict_precision excludes coarse_overlap
            ev_strict = search_claims(
                backend, "event", event_as_of="2005-06-15", strict_precision=True
            )
            self.assertEqual(ev_strict["hits"], [])

            # exclude_unknown_time hides NULL event_at
            ev_no_unk = search_claims(
                backend, "event", event_as_of="2005-06-15", exclude_unknown_time=True
            )
            self.assertEqual(ev_no_unk["unknown_event_time"], [])


if __name__ == "__main__":
    unittest.main()
