"""Phase 0 specification and backward-compatibility tests."""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from okf_kb_agent.epo import EpoApiError
from okf_kb_agent.wiki.cli import main as cli_main
from okf_kb_agent.wiki.export import export_kb
from okf_kb_agent.wiki.frontmatter import (
    FrontmatterError,
    dump_frontmatter,
    parse_frontmatter,
    parse_yaml_mapping,
)
from okf_kb_agent.wiki.tooling import wiki_stats
from okf_kb_agent.wiki.index import plan_indexes, write_indexes
from okf_kb_agent.wiki.ingest import ingest_publication
from okf_kb_agent.wiki.model import (
    load_concept,
    parse_event_at,
    resolve_relation_target,
    validate_meta,
    validate_meta_warnings,
)
from okf_kb_agent.wiki.search import LocalSearchBackend
from okf_kb_agent.wiki.sqlite_backend import SQLiteSearchBackend
from okf_kb_agent.wiki.stamp import stamp_verified
from okf_kb_agent.wiki.validate import (
    KNOWN_VALIDATION_RULES,
    STRICT_PROVENANCE_RULES,
    validate_relations_file,
    validate_wiki,
)
from tests.test_okf_ingest import FakeEpo, LATER, NOW

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _load_guard():
    spec = importlib.util.spec_from_file_location(
        "check_public_repo", REPO_ROOT / "scripts" / "check_public_repo.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_baseline_wiki(root: Path) -> None:
    _write(
        root,
        "concepts/alpha.md",
        "---\n"
        "type: Concept\n"
        "title: Alpha Concept\n"
        "description: Alpha baseline description\n"
        "tags: [baseline, alpha]\n"
        "basis: model\n"
        "---\n"
        "# Alpha Concept\n\n"
        "Related to [Beta](beta.md).\n",
    )
    _write(
        root,
        "concepts/beta.md",
        "---\n"
        "type: Patent\n"
        "title: Beta Patent\n"
        "description: Beta patent description\n"
        "tags: [patent, beta]\n"
        "timestamp: 2026-01-10T00:00:00Z\n"
        "basis: external\n"
        "sources:\n"
        "  - id: patent-biblio-ep1000000a1\n"
        "    resource: https://patents.google.com/patent/EP1000000A1\n"
        "    x-okfkb-kind: patent-biblio\n"
        "verified:\n"
        "  - by: process:test-audit\n"
        "    at: \"2026-01-11\"\n"
        "---\n"
        "# Beta Patent\n\n"
        "See [Alpha](alpha.md).\n",
    )
    write_indexes(root)


class Phase0CompatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "wiki"

    def test_1_legacy_baseline_wiki_passes_cleanly(self) -> None:
        _build_baseline_wiki(self.root)
        report = validate_wiki(self.root, strict_provenance=True)
        self.assertTrue(report.ok, report.errors)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [])
        self.assertIn("M1", KNOWN_VALIDATION_RULES)
        self.assertIn("M2", KNOWN_VALIDATION_RULES)
        self.assertNotIn("M1", STRICT_PROVENANCE_RULES)
        self.assertNotIn("M2", STRICT_PROVENANCE_RULES)

    def test_2_event_at_valid_precisions_and_double_quoted_roundtrip(self) -> None:
        cases = [
            ("2022", "year"),
            ("2022-05", "month"),
            ("2022-05-12", "day"),
            ("2022-05-12T09:30:00+09:00", "datetime"),
            ("2022-05-12T00:30:00Z", "datetime"),
        ]
        for raw, expected_prec in cases:
            with self.subTest(raw=raw):
                norm, prec = parse_event_at(raw)
                self.assertEqual(norm, raw)
                self.assertEqual(prec, expected_prec)
                meta = {"type": "Concept", "event_at": raw}
                self.assertEqual(validate_meta(meta), [])
                self.assertEqual(validate_meta_warnings(meta), [])
                dumped = dump_frontmatter(meta)
                self.assertIn(f'event_at: "{raw}"', dumped)
                parsed, _ = parse_frontmatter(dumped + "# Title\n")
                self.assertEqual(parsed["event_at"], raw)

        # null and omitted
        for meta in ({"type": "Concept", "event_at": None}, {"type": "Concept"}):
            self.assertEqual(validate_meta(meta), [])
            self.assertEqual(validate_meta_warnings(meta), [])
        self.assertIn("event_at: null", dump_frontmatter({"type": "Concept", "event_at": None}))

    def test_3_event_at_coercion_and_invalid_values(self) -> None:
        # Unquoted 4-digit int -> normalized with M2 warning
        self.assertEqual(parse_event_at(2024), ("2024", "year"))
        meta_int = {"type": "Concept", "event_at": 2024}
        self.assertEqual(validate_meta(meta_int), [])
        self.assertEqual([r for r, _ in validate_meta_warnings(meta_int)], ["M2"])
        self.assertIn('event_at: "2024"', dump_frontmatter(meta_int))

        # Python date / tz-aware datetime -> normalized with M2 warning
        d_val = date(2024, 5, 1)
        self.assertEqual(parse_event_at(d_val), ("2024-05-01", "day"))
        self.assertEqual(validate_meta({"type": "Concept", "event_at": d_val}), [])
        self.assertEqual(
            [r for r, _ in validate_meta_warnings({"type": "Concept", "event_at": d_val})],
            ["M2"],
        )
        self.assertIn('event_at: "2024-05-01"', dump_frontmatter({"type": "Concept", "event_at": d_val}))

        dt_val = datetime(2024, 5, 1, 9, 30, tzinfo=timezone.utc)
        self.assertEqual(parse_event_at(dt_val), (dt_val.isoformat(), "datetime"))
        self.assertEqual(validate_meta({"type": "Concept", "event_at": dt_val}), [])
        self.assertEqual(
            [r for r, _ in validate_meta_warnings({"type": "Concept", "event_at": dt_val})],
            ["M2"],
        )
        self.assertIn(
            f'event_at: "{dt_val.isoformat()}"',
            dump_frontmatter({"type": "Concept", "event_at": dt_val}),
        )

        # Invalid values
        invalids = [
            datetime(2024, 5, 1, 9, 30),  # naive datetime
            "",
            True,
            "2022-02-30",
            "2022-13",
            20240501,
        ]
        for bad in invalids:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_event_at(bad)
                self.assertTrue(validate_meta({"type": "Concept", "event_at": bad}))
        with self.assertRaises(FrontmatterError):
            dump_frontmatter({"type": "Concept", "event_at": datetime(2024, 5, 1, 9, 30)})

    def test_4_relations_valid_set(self) -> None:
        _build_baseline_wiki(self.root)
        _write(
            self.root,
            "concepts/alpha.md",
            "---\n"
            "type: Concept\n"
            "title: Alpha Concept\n"
            "description: Alpha baseline description\n"
            "tags: [baseline, alpha]\n"
            "basis: model\n"
            "event_at: \"2022\"\n"
            "relations:\n"
            "  - rel: references\n"
            "    target: concepts/future-stub.md\n"
            "    event_at: \"2022-05\"\n"
            "    tags: [supporting]\n"
            "    x-note: keep-me\n"
            "  - rel: references\n"
            "    target: concepts/future-stub.md\n"
            "  - rel: related_to\n"
            "    target: concepts/beta.md\n"
            "---\n"
            "# Alpha Concept\n\n"
            "Related to [Beta](beta.md).\n",
        )
        _write(
            self.root,
            "concepts/beta.md",
            "---\n"
            "type: Patent\n"
            "title: Beta Patent\n"
            "description: Beta patent description\n"
            "tags: [patent, beta]\n"
            "timestamp: 2026-01-10T00:00:00Z\n"
            "basis: external\n"
            "sources:\n"
            "  - id: patent-biblio-ep1000000a1\n"
            "    resource: https://patents.google.com/patent/EP1000000A1\n"
            "    x-okfkb-kind: patent-biblio\n"
            "relations: [{rel: related_to, target: concepts/alpha.md}]\n"
            "verified:\n"
            "  - by: process:test-audit\n"
            "    at: \"2026-01-11\"\n"
            "---\n"
            "# Beta Patent\n\n"
            "See [Alpha](alpha.md).\n",
        )
        _write(
            self.root,
            "concepts/empty-rel.md",
            "---\n"
            "type: Concept\n"
            "title: Empty Relations\n"
            "basis: model\n"
            "relations: []\n"
            "---\n"
            "# Empty Relations\n\n"
            "See [Alpha](alpha.md).\n",
        )
        write_indexes(self.root)
        report = validate_wiki(self.root, strict_provenance=True)
        self.assertTrue(report.ok, report.errors)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [])
        alpha = load_concept(self.root / "concepts/alpha.md", self.root)
        self.assertEqual(alpha.event_at, "2022")
        self.assertEqual(len(alpha.relations), 3)
        self.assertEqual(alpha.relations[0]["x-note"], "keep-me")

    def test_5_relations_invalid_set(self) -> None:
        cases = [
            "not-a-list",
            ["not-a-mapping"],
            [{"target": "concepts/a.md"}],
            [{"rel": "  ", "target": "concepts/a.md"}],
            [{"rel": "cites"}],
            [{"rel": "cites", "target": ""}],
            [{"rel": "cites", "target": "https://example.com/x"}],
            [{"rel": "cites", "target": "../escape.md"}],
            [{"rel": "cites", "target": "/abs/path.md"}],
            [{"rel": "cites", "target": "concepts/a.md", "event_at": "2022-13"}],
            [{"rel": "cites", "target": "concepts/a.md", "tags": [123]}],
        ]
        for rels in cases:
            with self.subTest(relations=rels):
                errs = validate_meta({"type": "Concept", "relations": rels})
                self.assertTrue(errs, f"expected error for {rels!r}")
        self.assertIsNone(resolve_relation_target("https://example.com"))
        self.assertIsNone(resolve_relation_target("../escape.md"))
        self.assertIsNone(resolve_relation_target("/abs/path.md"))
        self.assertEqual(resolve_relation_target("concepts/a.md#sec"), "concepts/a.md")
        self.assertEqual(resolve_relation_target("bare-id"), "bare-id")

    def test_6_unknown_and_synonym_keys(self) -> None:
        meta = {
            "type": "Concept",
            "timestamp": "2026-01-10T00:00:00Z",
            "x-custom-flag": True,
            "unknown_future_key": "future-value",
        }
        self.assertEqual(validate_meta(meta), [])
        self.assertEqual(validate_meta_warnings(meta), [])
        roundtrip, _ = parse_frontmatter(dump_frontmatter(meta) + "# T\n")
        self.assertTrue(roundtrip["x-custom-flag"])
        self.assertEqual(roundtrip["unknown_future_key"], "future-value")

        _build_baseline_wiki(self.root)
        _write(
            self.root,
            "concepts/syn.md",
            "---\n"
            "type: Concept\n"
            "title: Synonym Note\n"
            "basis: model\n"
            "date: \"2024-01-01\"\n"
            "occurred_at: \"2024-01-02\"\n"
            "related: [alpha]\n"
            "links: [beta]\n"
            "---\n"
            "# Synonym Note\n\n"
            "See [Alpha](alpha.md).\n",
        )
        write_indexes(self.root)
        report = validate_wiki(self.root, strict_provenance=True)
        self.assertTrue(report.ok, report.errors)
        m1_warnings = [w for w in report.warnings if "[M1]" in w]
        self.assertEqual(len(m1_warnings), 4)

        strict_m1 = validate_wiki(self.root, fail_on=["M1"])
        self.assertFalse(strict_m1.ok)
        self.assertEqual(len([e for e in strict_m1.errors if "[M1]" in e]), 4)

    def test_7_ingest_preserves_phase0_and_extension_keys(self) -> None:
        failing_client = FakeEpo(
            claims_error=EpoApiError("not available", status=404)
        )
        ingest_publication(failing_client, "EP9999999B1", self.root, now=NOW)
        node_path = self.root / "patents/EP9999999B1.md"
        meta, body = parse_frontmatter(node_path.read_text(encoding="utf-8"))
        meta.pop("x-okfkb-verified-at", None)
        meta["verified_at"] = "2026-10-29"
        meta["event_at"] = "2018-01-31"
        meta["relations"] = [{"rel": "documented_in", "target": "concepts/alpha.md"}]
        meta["x-custom"] = "keep-custom"
        meta["unknown_future_key"] = {"nested": 1}
        node_path.write_text(dump_frontmatter(meta) + body, encoding="utf-8")
        before_bytes = node_path.read_bytes()

        # No-op re-ingest does not rewrite the file
        ingest_publication(failing_client, "EP9999999B1", self.root, now=LATER)
        self.assertEqual(node_path.read_bytes(), before_bytes)

        # Substantive re-ingest preserves event_at/relations/x-custom/unknown_future_key
        # while still dropping legacy verified_at.
        ingest_publication(FakeEpo(), "EP9999999B1", self.root, now=LATER)
        after, _ = parse_frontmatter(node_path.read_text(encoding="utf-8"))
        self.assertEqual(after["event_at"], "2018-01-31")
        self.assertEqual(
            after["relations"],
            [{"rel": "documented_in", "target": "concepts/alpha.md"}],
        )
        self.assertEqual(after["x-custom"], "keep-custom")
        self.assertEqual(after["unknown_future_key"], {"nested": 1})
        self.assertNotIn("verified_at", after)
        self.assertEqual(after["x-okfkb-verified-at"], "2026-11-11")

    def test_8_relations_yaml_validation(self) -> None:
        # Missing is valid
        self.root.mkdir(parents=True, exist_ok=True)
        self.assertEqual(validate_relations_file(self.root), [])

        # Valid v1 with all fields + unknown key
        valid_yaml = (
            "version: 1\n"
            "relations:\n"
            "  depends_on:\n"
            "    description: A depends on B\n"
            "    inverse: required_by\n"
            "    transitive: true\n"
            "    symmetric: false\n"
            "    aliases: [relies_on]\n"
            "    x-extra: ignored\n"
            "  strictly_depends_on:\n"
            "    parent: depends_on\n"
            "    transitive: false\n"
        )
        parsed = parse_yaml_mapping(valid_yaml)
        self.assertEqual(parsed["version"], 1)
        _write(self.root, "okfkb-relations.yaml", valid_yaml)
        self.assertEqual(validate_relations_file(self.root), [])

        # Invalid cases
        bad_cases = [
            "version: 1\n\trelations: {}\n",  # malformed YAML (tab)
            "version: 2\nrelations: {}\n",
            "version: 1\nrelations:\n  a:\n    parent: [x, y]\n",
            "version: 1\nrelations:\n  a:\n    transitive: \"yes\"\n",
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                _write(self.root, "okfkb-relations.yaml", bad)
                self.assertTrue(validate_relations_file(self.root))

    def test_9_dot_okf_exclusion(self) -> None:
        code = cli_main(["init", str(self.root)])
        self.assertEqual(code, 0)
        gitignore = self.root / ".gitignore"
        self.assertTrue(gitignore.exists())
        self.assertIn(".okf/", gitignore.read_text(encoding="utf-8"))
        # Idempotent re-init
        before = gitignore.read_text(encoding="utf-8")
        cli_main(["init", str(self.root)])
        self.assertEqual(gitignore.read_text(encoding="utf-8"), before)

        guard = _load_guard()
        for path in (".okf/index.sqlite3", ".okf/index.sqlite3-wal", "sub/.okf/data.bin"):
            self.assertTrue(
                any(p.search(path) for p in guard.FORBIDDEN_PATHS),
                f"expected FORBIDDEN_PATHS to reject {path}",
            )

    def test_10_compat_invariance(self) -> None:
        _build_baseline_wiki(self.root)
        base_indexes = plan_indexes(self.root)
        base_stats = wiki_stats(self.root)
        base_export = export_kb(self.root)
        base_local = [
            (h.node, h.score) for h in LocalSearchBackend(self.root).search("Alpha")
        ]
        base_sqlite = [
            (h.node, h.score) for h in SQLiteSearchBackend(self.root).search("Alpha")
        ]
        base_validate = validate_wiki(self.root, strict_provenance=True)
        self.assertTrue(base_validate.ok)

        # Add Phase 0 fields + okfkb-relations.yaml
        _write(
            self.root,
            "concepts/alpha.md",
            "---\n"
            "type: Concept\n"
            "title: Alpha Concept\n"
            "description: Alpha baseline description\n"
            "tags: [baseline, alpha]\n"
            "basis: model\n"
            "event_at: \"2024-05-01\"\n"
            "x-exp: true\n"
            "relations:\n"
            "  - rel: cites\n"
            "    target: concepts/future-stub.md\n"
            "    event_at: \"2024-05\"\n"
            "---\n"
            "# Alpha Concept\n\n"
            "Related to [Beta](beta.md).\n",
        )
        _write(
            self.root,
            "okfkb-relations.yaml",
            (
                "version: 1\n"
                "relations:\n"
                "  cites:\n"
                "    inverse: cited_by\n"
                "  cited_by:\n"
                "    inverse: cites\n"
            ),
        )

        self.assertEqual(plan_indexes(self.root), base_indexes)
        self.assertEqual(wiki_stats(self.root), base_stats)
        after_export = export_kb(self.root)
        self.assertEqual(after_export["concepts"], base_export["concepts"])
        self.assertEqual(
            [(h.node, h.score) for h in LocalSearchBackend(self.root).search("Alpha")],
            base_local,
        )
        sqlite_backend = SQLiteSearchBackend(self.root)
        sqlite_backend.sync(force=True)
        self.assertEqual(
            [(h.node, h.score) for h in sqlite_backend.search("Alpha")],
            base_sqlite,
        )
        after_validate = validate_wiki(self.root, strict_provenance=True)
        self.assertTrue(after_validate.ok, after_validate.errors)
        self.assertEqual(after_validate.warnings, base_validate.warnings)

        # stamp_verified preserves event_at, relations, x-exp
        stamp_verified(
            self.root,
            ["concepts/alpha.md"],
            by="process:test-audit",
            at="2026-12-31T00:00:00Z",
        )
        stamped, _ = parse_frontmatter(
            (self.root / "concepts/alpha.md").read_text(encoding="utf-8")
        )
        self.assertEqual(stamped["event_at"], "2024-05-01")
        self.assertEqual(
            stamped["relations"],
            [{"rel": "cites", "target": "concepts/future-stub.md", "event_at": "2024-05"}],
        )
        self.assertTrue(stamped["x-exp"])


if __name__ == "__main__":
    unittest.main()
