"""Unit tests for relation reconciliation, concept pulls, transitive traversal, and synthetic KB CLI scenario (U5/U6)."""
from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from okf_kb_agent.wiki.cli import main as cli_main
from okf_kb_agent.wiki.relations_engine import (
    concept_pulls,
    expand_transitive,
    query_relations,
)
from okf_kb_agent.wiki.relations_rules import RELATIONS_FILENAME
from okf_kb_agent.wiki.sqlite_backend import SQLiteSearchBackend


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _snapshot_hashes(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and ".okf" not in p.parts:
            hashes[p.relative_to(root).as_posix()] = hashlib.sha256(
                p.read_bytes()
            ).hexdigest()
    return hashes


def _run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(argv)
    return rc, buf.getvalue()


class SyntheticKBScenarioTests(unittest.TestCase):
    def _build_synthetic_kb(self, root: Path) -> None:
        _write(root / "index.md", "---\nokf_version: '0.3'\n---\n# Synthetic KB\n")
        _write(
            root / RELATIONS_FILENAME,
            (
                "version: 1\n"
                "relations:\n"
                "  depends_on:\n"
                "    inverse: required_by\n"
                "    transitive: true\n"
                "    symmetric: false\n"
                "  required_by:\n"
                "    inverse: depends_on\n"
                "  strictly_depends_on:\n"
                "    parent: depends_on\n"
                "    transitive: false\n"
                "  introduces:\n"
                "    inverse: documented_in\n"
                "  documented_in:\n"
                "    inverse: introduces\n"
                "  contrasts_with:\n"
                "    symmetric: true\n"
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
                "Reference introducing event sourcing and CQRS projection.\n"
            ),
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
                "  - rel: depends_on\n"
                "    target: concepts/audit-log.md\n"
                "  - rel: contrasts_with\n"
                "    target: concepts/crud-state.md\n"
                "x-okfkb-revisions:\n"
                "  - id: rev-2025\n"
                "    recorded_at: \"2025-03-10T09:00:00+09:00\"\n"
                "    event_at: \"2005\"\n"
                "    reason: revision\n"
                "    summary: Old event sourcing belief from 2025\n"
                "---\n"
                "Event sourcing stores state changes as an append-only sequence.\n"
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
                "relations:\n"
                "  - rel: depends_on\n"
                "    target: concepts/append-only.md\n"
                "---\n"
                "Audit log records chronological events.\n"
            ),
        )
        _write(
            root / "concepts" / "append-only.md",
            (
                "---\n"
                "type: concept\n"
                "title: Append Only\n"
                "event_at: \"2006-01\"\n"
                "generated:\n"
                "  by: builder\n"
                "  at: \"2026-12-31T00:00:00Z\"\n"
                "relations:\n"
                "  - rel: depends_on\n"
                "    target: concepts/event-sourcing.md\n"
                "---\n"
                "Append-only storage prevents in-place mutation.\n"
            ),
        )
        _write(
            root / "concepts" / "strict-dep.md",
            (
                "---\n"
                "type: concept\n"
                "title: Strict Dep\n"
                "event_at: \"2024-01-01\"\n"
                "generated:\n"
                "  by: builder\n"
                "  at: \"2026-12-31T00:00:00Z\"\n"
                "relations:\n"
                "  - rel: strictly_depends_on\n"
                "    target: concepts/audit-log.md\n"
                "---\n"
                "Strict dependency overriding transitive to false.\n"
            ),
        )
        _write(
            root / "concepts" / "crud-state.md",
            (
                "---\n"
                "type: concept\n"
                "title: CRUD State\n"
                "event_at: \"1999\"\n"
                "generated:\n"
                "  by: builder\n"
                "  at: \"2026-12-31T00:00:00Z\"\n"
                "---\n"
                "Mutable current-state persistence.\n"
            ),
        )

    def test_end_to_end_cli_scenario_and_non_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            db = Path(tmp) / "index.sqlite3"
            self._build_synthetic_kb(root)
            before_hashes = _snapshot_hashes(root)

            # 1. Build derived SQLite index
            rc, out = _run_cli(["sqlite", str(root), "--db", str(db), "--force", "--json"])
            self.assertEqual(rc, 0)
            sync_info = json.loads(out)
            self.assertEqual(sync_info["virtual_stubs"], 1)
            self.assertGreaterEqual(sync_info["claims"], 7)
            self.assertGreaterEqual(sync_info["explicit_relations"], 6)

            # 2. --as-of returns 2025 revision only
            rc, out = _run_cli([
                "search", str(root), "event",
                "--claims", "--as-of", "2025-06-01",
                "--db", str(db), "--json",
            ])
            self.assertEqual(rc, 0)
            past_data = json.loads(out)
            self.assertEqual(
                [h["claim_key"] for h in past_data["hits"]], ["rev-2025"]
            )

            # 3. --event-as-of includes coarse_overlap and surfaces unknown_event_time
            rc, out = _run_cli([
                "search", str(root), "event",
                "--claims", "--event-as-of", "2005-06-15",
                "--db", str(db), "--json",
            ])
            self.assertEqual(rc, 0)
            ev_data = json.loads(out)
            es_hits = [h for h in ev_data["hits"] if h["note_path"] == "concepts/event-sourcing.md"]
            self.assertEqual(len(es_hits), 1)
            self.assertEqual(es_hits[0]["event_time_match"], "coarse_overlap")
            self.assertEqual(
                [u["note_path"] for u in ev_data["unknown_event_time"]],
                ["concepts/audit-log.md"],
            )

            # 4. Stubs list shows uncreated concept pulled from reference
            rc, out = _run_cli(["stubs", str(root), "--db", str(db), "--json"])
            self.assertEqual(rc, 0)
            stubs = json.loads(out)
            self.assertEqual(len(stubs), 1)
            self.assertEqual(stubs[0]["node_key"], "concepts/cqrs-projection.md")
            self.assertEqual(stubs[0]["in_degree"], 1)

            # 5. Normal relations reconciliation (explicit_both) + symmetric + inverse
            rc, out = _run_cli([
                "relations", str(root),
                "--from", "concepts/event-sourcing.md",
                "--db", str(db), "--json",
            ])
            self.assertEqual(rc, 0)
            rel_data = json.loads(out)
            doc_in = [
                r for r in rel_data["relations"]
                if r["canonical_rel"] == "documented_in"
                and r["dst"] == "refs/fowler-2005.md"
            ]
            self.assertEqual(len(doc_in), 1)
            self.assertEqual(doc_in[0]["origin"], "explicit_both")

            # Symmetric expansion: crud-state -> event-sourcing
            rc, out = _run_cli([
                "relations", str(root),
                "--from", "concepts/crud-state.md",
                "--rel", "contrasts_with",
                "--db", str(db), "--json",
            ])
            self.assertEqual(rc, 0)
            sym_data = json.loads(out)
            self.assertEqual(len(sym_data["relations"]), 1)
            self.assertEqual(sym_data["relations"][0]["origin"], "inferred_symmetric")

            # 6. Transitive traversal stops safely on data cycle and respects override
            rc, out = _run_cli([
                "relations", str(root),
                "--from", "concepts/event-sourcing.md",
                "--rel", "depends_on",
                "--transitive", "--max-depth", "4",
                "--db", str(db), "--json",
            ])
            self.assertEqual(rc, 0)
            tr_data = json.loads(out)
            trans_hits = [
                r for r in tr_data["relations"]
                if r["origin"] == "inferred_transitive"
            ]
            self.assertEqual(len(trans_hits), 1)
            self.assertEqual(trans_hits[0]["dst"], "concepts/append-only.md")
            self.assertEqual(trans_hits[0]["hop_count"], 2)
            self.assertEqual(len(trans_hits[0]["path"]), 2)

            # strictly_depends_on overrides transitive: false -> empty transitive
            backend = SQLiteSearchBackend(root, db_path=db, auto_sync=False)
            self.assertEqual(
                expand_transitive(
                    backend, "concepts/strict-dep.md", "strictly_depends_on", max_depth=4
                ),
                [],
            )

            # 7. Concept pulls include virtual stub
            pulls = concept_pulls(backend, include_stubs=True)
            targets = {p["target"] for p in pulls}
            self.assertIn("concepts/cqrs-projection.md", targets)
            self.assertIn("concepts/event-sourcing.md", targets)

            # 8. --event-as-of propagates unknown across transitive path
            tr_ev = query_relations(
                backend,
                src="concepts/event-sourcing.md",
                rel="depends_on",
                transitive=True,
                event_as_of="2025-06-15",
            )
            # event-sourcing -> audit-log inherits event_at="2005" (before 2025-06-15)
            # audit-log -> append-only has event_at=None -> transitive path is unknown
            matched_dsts = {r["dst"] for r in tr_ev["relations"]}
            unk_dsts = {r["dst"] for r in tr_ev["unknown_event_time"]}
            self.assertIn("concepts/audit-log.md", matched_dsts)
            self.assertIn("concepts/append-only.md", unk_dsts)

            # 9. Canonical files must be byte-for-byte unchanged
            self.assertEqual(_snapshot_hashes(root), before_hashes)


if __name__ == "__main__":
    unittest.main()
