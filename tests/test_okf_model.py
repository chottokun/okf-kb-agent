"""Tests for OKF frontmatter handling and concept nodes (no network, no deps)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from okf_kb_agent.wiki.frontmatter import (
    FrontmatterError,
    dump_document,
    dump_frontmatter,
    parse_frontmatter,
)
from okf_kb_agent.wiki.model import (
    GENRE_VALUES,
    KNOWN_SOURCE_KINDS,
    SCOPE_WEIGHTS,
    SOURCE_ATTR_KEYS,
    WEB_SOURCE_KINDS,
    Concept,
    ProvenanceEvent,
    SourceRecord,
    extract_links,
    extract_sections,
    iter_concepts,
    load_concept,
    parse_source_entry,
    relevance,
    resolve_source_genre,
    scope_from_heading,
    scope_of,
    tokenize,
    validate_meta,
    write_concept,
)


def write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def node(meta: str, body: str = "# Note\n") -> str:
    return f"---\n{meta}---\n{body}"


class FrontmatterTests(unittest.TestCase):
    def test_parse_scalars_lists_and_types(self):
        meta, body = parse_frontmatter(
            "---\n"
            'type: Patent\n'
            'title: "A: B"\n'
            "tags:\n"
            "  - epo\n"
            "  - patent\n"
            "count: 3\n"
            "ratio: 0.5\n"
            "active: true\n"
            "missing: null\n"
            "inline: [a, \"b c\"]\n"
            "---\n"
            "# Hi\n"
        )
        self.assertEqual(meta["type"], "Patent")
        self.assertEqual(meta["title"], "A: B")
        self.assertEqual(meta["tags"], ["epo", "patent"])
        self.assertEqual(meta["count"], 3)
        self.assertEqual(meta["ratio"], 0.5)
        self.assertIs(meta["active"], True)
        self.assertIsNone(meta["missing"])
        self.assertEqual(meta["inline"], ["a", "b c"])
        self.assertEqual(body, "# Hi\n")

    def test_trailing_block_list_is_not_overwritten(self):
        meta, body = parse_frontmatter(
            "---\n"
            "name: Demo\n"
            "trigger_conditions:\n"
            "  - patent\n"
            "  - 特許\n"
            "---\n"
            "# Body\n"
        )
        self.assertEqual(meta["trigger_conditions"], ["patent", "特許"])
        self.assertEqual(body, "# Body\n")

    def test_trailing_empty_key_becomes_none(self):
        meta, _ = parse_frontmatter("---\ntype: Note\nmissing:\n---\n")
        self.assertIsNone(meta["missing"])

    def test_roundtrip_quotes_colons_hashes_and_newlines(self):
        meta = {
            "type": "Note",
            "title": 'A: B # not a comment',
            "tags": ["a b", "c"],
            "empty": "",
            "text": "line1\nline2",
            "n": 7,
            "flag": False,
            "none": None,
        }
        text = dump_document(meta, "Body\n")
        parsed, body = parse_frontmatter(text)
        self.assertEqual(parsed, meta)
        self.assertEqual(body, "Body\n")

    def test_dump_frontmatter_orders_provenance_keys(self):
        meta = {
            "verified_at": "2026-11-07",
            "basis": "mixed",
            "sources": ["patent-biblio:EP9999999B1"],
            "title": "AlN",
            "type": "Concept",
        }
        text = dump_frontmatter(meta)
        lines = [
            line.split(":")[0].strip()
            for line in text.strip().splitlines()
            if not line.startswith(" ") and line.strip() not in ("---", "...")
        ]
        self.assertEqual(lines, ["type", "title", "basis", "sources", "verified_at"])

    def test_dump_frontmatter_is_deterministic(self):
        text = dump_frontmatter({"tags": ["b", "a"], "type": "Note",
                                 "title": "T"})
        self.assertEqual(
            text,
            "---\ntype: Note\ntitle: T\ntags: [b, a]\n---\n",
        )

    def test_missing_or_unclosed_frontmatter_raises(self):
        for text in ("# no frontmatter\n", "---\ntype: X\n# unclosed\n"):
            with self.subTest(text=text):
                with self.assertRaises(FrontmatterError):
                    parse_frontmatter(text)

    def test_parse_nested_mapping_block_and_flow(self):
        block_meta, _ = parse_frontmatter(
            "---\n"
            "type: Concept\n"
            "meta:\n"
            "  nested: y\n"
            "generated:\n"
            "  by: okf-glm-runner/1\n"
            '  at: "2026-11-28T00:00:00Z"\n'
            "---\n"
        )
        self.assertEqual(block_meta["meta"], {"nested": "y"})
        self.assertEqual(
            block_meta["generated"],
            {"by": "okf-glm-runner/1", "at": "2026-11-28T00:00:00Z"},
        )

        flow_meta, _ = parse_frontmatter(
            "---\n"
            "type: Concept\n"
            'generated: {by: "okf-glm-runner/1", at: "2026-11-28T00:00:00Z"}\n'
            "empty_map: {}\n"
            "---\n"
        )
        self.assertEqual(flow_meta["generated"], block_meta["generated"])
        self.assertEqual(flow_meta["empty_map"], {})

    def test_parse_block_list_of_mappings(self):
        meta, _ = parse_frontmatter(
            "---\n"
            "type: Concept\n"
            "sources:\n"
            "  - id: arxiv-2406.06484\n"
            "    resource: https://arxiv.org/abs/2406.06484\n"
            "    x-okfkb-kind: preprint\n"
            '    x-okfkb-issued: "2024-06-10"\n'
            "  - id: patent-biblio-cn122275376a\n"
            "    resource: https://patents.google.com/patent/CN122275376A\n"
            "    x-okfkb-kind: patent-biblio\n"
            "verified:\n"
            "  - by: process:okf-morning-audit\n"
            '    at: "2026-11-28"\n'
            '  - {by: "human:reviewer", at: "2026-11-28T09:00:00Z"}\n'
            "---\n"
        )
        self.assertEqual(
            meta["sources"],
            [
                {
                    "id": "arxiv-2406.06484",
                    "resource": "https://arxiv.org/abs/2406.06484",
                    "x-okfkb-kind": "preprint",
                    "x-okfkb-issued": "2024-06-10",
                },
                {
                    "id": "patent-biblio-cn122275376a",
                    "resource": "https://patents.google.com/patent/CN122275376A",
                    "x-okfkb-kind": "patent-biblio",
                },
            ],
        )
        self.assertEqual(
            meta["verified"],
            [
                {"by": "process:okf-morning-audit", "at": "2026-11-28"},
                {"by": "human:reviewer", "at": "2026-11-28T09:00:00Z"},
            ],
        )

    def test_parse_rejects_malformed_nesting(self):
        for bad in (
            "---\n  orphan: value\n---\n",
            "---\ntype: X\nmeta:\n  a: 1\n  a: 2\n---\n",
            "---\ntype: X\nsources:\n  - id: a\n  not_a_list_item: b\n---\n",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(FrontmatterError):
                    parse_frontmatter(bad)

    def test_dump_frontmatter_orders_v03_keys(self):
        meta = {
            "x-okfkb-verified-at": "2026-11-26",
            "verified": [{"by": "process:okf-morning-audit", "at": "2026-11-28"}],
            "generated": {"by": "okf-glm-runner/1", "at": "2026-11-28T00:00:00Z"},
            "license": "Apache-2.0",
            "okf_version": "0.3",
            "verified_at": "2026-11-07",
            "basis": "mixed",
            "sources": [{"id": "a", "resource": "https://example.com"}],
            "description": "Desc",
            "title": "AlN",
            "type": "Concept",
        }
        text = dump_frontmatter(meta)
        top_keys = [
            line.split(":", 1)[0]
            for line in text.splitlines()
            if line and not line.startswith(" ") and line.strip() not in ("---", "...")
        ]
        self.assertEqual(
            top_keys,
            [
                "type",
                "okf_version",
                "title",
                "description",
                "license",
                "basis",
                "generated",
                "sources",
                "verified",
                "verified_at",
                "x-okfkb-verified-at",
            ],
        )

    def test_dump_frontmatter_emits_nested_structures_as_block_yaml(self):
        meta = {
            "type": "Concept",
            "tags": ["a", "b"],
            "generated": {"at": "2026-11-28T00:00:00Z", "by": "okf-glm-runner/1"},
            "sources": [
                {
                    "x-okfkb-via": "arxiv",
                    "resource": "https://arxiv.org/abs/2406.06484",
                    "x-okfkb-kind": "preprint",
                    "id": "arxiv-2406.06484",
                }
            ],
            "verified": [
                {"at": "2026-11-28", "by": "process:okf-morning-audit"},
            ],
        }
        expected = (
            "---\n"
            "type: Concept\n"
            "tags: [a, b]\n"
            "generated:\n"
            "  by: okf-glm-runner/1\n"
            '  at: "2026-11-28T00:00:00Z"\n'
            "sources:\n"
            "  - id: arxiv-2406.06484\n"
            "    resource: https://arxiv.org/abs/2406.06484\n"
            "    x-okfkb-kind: preprint\n"
            "    x-okfkb-via: arxiv\n"
            "verified:\n"
            "  - by: process:okf-morning-audit\n"
            '    at: "2026-11-28"\n'
            "---\n"
        )
        self.assertEqual(dump_frontmatter(meta), expected)

    def test_roundtrip_v03_representative_documents(self):
        docs = [
            (
                "---\n"
                'okf_version: "0.3"\n'
                "title: Thermal KB\n"
                "description: Semiconductor thermal management\n"
                "license: Apache-2.0\n"
                "---\n"
                "# Thermal KB\n"
            ),
            (
                "---\n"
                "type: Concept\n"
                "title: AlN\n"
                "tags: [ceramic, substrate]\n"
                'generated: {by: "okf-glm-runner/1", at: "2026-11-28T00:00:00Z"}\n'
                "sources:\n"
                "  - id: arxiv-2406.06484\n"
                "    resource: https://arxiv.org/abs/2406.06484\n"
                "    x-okfkb-kind: preprint\n"
                '    x-okfkb-issued: "2024-06-10"\n'
                "verified:\n"
                "  - by: process:okf-morning-audit\n"
                '    at: "2026-11-28"\n'
                'x-okfkb-verified-at: "2026-11-26"\n'
                "---\n"
                "# AlN\n"
            ),
            (
                "---\n"
                "type: Concept\n"
                "title: Legacy Note\n"
                "sources:\n"
                '  - "preprint:arXiv:2406.06484 issued=2024-06-10"\n'
                "  - web:https://example.com\n"
                'verified_at: "2026-11-26"\n'
                "---\n"
                "Body\n"
            ),
        ]
        for doc in docs:
            with self.subTest(doc=doc[:40]):
                parsed, body = parse_frontmatter(doc)
                dumped = dump_document(parsed, body)
                reparsed, rebody = parse_frontmatter(dumped)
                self.assertEqual(reparsed, parsed)
                self.assertEqual(rebody, body)
                self.assertEqual(dump_document(reparsed, rebody), dumped)

    def test_dump_preserves_unchanged_scalar_serialization(self):
        doc = (
            "---\n"
            "type: Concept\n"
            'okf_version: "0.3"\n'
            "title: Simple Title\n"
            "license: Apache-2.0\n"
            "tags: [b, a]\n"
            'verified_at: "2026-11-26"\n'
            "active: true\n"
            "count: 3\n"
            "---\n"
        )
        parsed, _ = parse_frontmatter(doc)
        self.assertEqual(dump_frontmatter(parsed), doc)

    def test_duplicate_key_is_rejected(self):
        with self.assertRaises(FrontmatterError):
            parse_frontmatter("---\ntype: X\ntype: Y\n---\n")

    def test_inline_comment_is_stripped_but_hash_in_quotes_is_kept(self):
        meta, _ = parse_frontmatter(
            "---\ntype: X  # comment\ntitle: \"a # b\"\n---\n")
        self.assertEqual(meta["type"], "X")
        self.assertEqual(meta["title"], "a # b")


class ConceptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_web_source_kinds_inventory(self):
        self.assertEqual(
            WEB_SOURCE_KINDS,
            (
                "datasheet",
                "product-page",
                "press-release",
                "standard",
                "news",
                "web",
                "manual",
            ),
        )
        self.assertTrue(set(WEB_SOURCE_KINDS).issubset(set(KNOWN_SOURCE_KINDS)))

    def test_load_concept_extracts_meta_links_and_fallbacks(self):
        write(self.root, "patents/EP1.md", node(
            "type: Patent\ntitle: Example\ndescription: A sample\n"
            "tags: [EPO]\ntimestamp: 2026-10-29T00:00:00Z\n",
            "# Example\n\nSee [family](../family/EP2.md) and "
            "[web](https://example.com) and [here](#x).\n",
        ))
        concept = load_concept(self.root / "patents/EP1.md", self.root)
        self.assertEqual(concept.rel, "patents/EP1.md")
        self.assertEqual(concept.type, "Patent")
        self.assertEqual(concept.title, "Example")
        self.assertEqual(concept.description, "A sample")
        self.assertEqual(concept.tags, ["EPO"])
        self.assertEqual([link.target for link in concept.links],
                         ["../family/EP2.md"])
        self.assertEqual(concept.links[0].resolved, "family/EP2.md")

    def test_title_falls_back_to_heading_then_stem(self):
        write(self.root, "a.md", node("type: Note\n", "# Heading A\n"))
        write(self.root, "b.md", node("type: Note\n", "plain\n"))
        self.assertEqual(load_concept(self.root / "a.md", self.root).title,
                         "Heading A")
        self.assertEqual(load_concept(self.root / "b.md", self.root).title,
                         "b")

    def test_links_in_code_are_ignored(self):
        write(self.root, "a.md", node(
            "type: Note\n",
            "`[inline](x.md)`\n\n```\n[fenced](y.md)\n```\n\n"
            "[real](z.md)\n",
        ))
        concept = load_concept(self.root / "a.md", self.root)
        self.assertEqual([link.target for link in concept.links], ["z.md"])

    def test_link_escaping_root_is_not_resolved(self):
        write(self.root, "a.md", node("type: Note\n", "[out](../../x.md)\n"))
        link = load_concept(self.root / "a.md", self.root).links[0]
        self.assertFalse(link.external)
        self.assertIsNone(link.resolved)

    def test_scope_from_standard_headings(self):
        cases = {
            "Taxonomy": "taxonomy",
            "Workflow / Implementation": "workflow",
            "Implementation notes": "workflow",
            "Synergistic Combinations": "synergistic",
            "Gotchas / Anti-Pitfalls": "gotchas",
            "失敗事例": "gotchas",
            "関連": None,
        }
        for heading, expected in cases.items():
            with self.subTest(heading=heading):
                self.assertEqual(scope_from_heading(heading), expected)

    def test_links_capture_nearest_heading_scope_and_context(self):
        body = (
            "# A\n"
            "## Taxonomy\n"
            "[alloy](b.md)\n"
            "## Workflow / Implementation\n"
            "[steps](c.md)\n"
            "### Detail\n"
            "[deep](d.md)\n"
            "## Gotchas / Anti-Pitfalls\n"
            "[failure](e.md)\n"
            "## Related\n"
            "[other](f.md)\n"
        )
        links = extract_links(body, "a.md")
        self.assertEqual([link.section_scope for link in links],
                         ["taxonomy", "workflow", "workflow", "gotchas", None])
        self.assertEqual([link.heading for link in links],
                         ["Taxonomy", "Workflow / Implementation", "Detail",
                          "Gotchas / Anti-Pitfalls", "Related"])
        self.assertIn("alloy", links[0].context)
        self.assertIn("Taxonomy", links[0].context)

    def test_extract_sections_is_fence_aware_and_inherits_scope(self):
        body = (
            "intro\n"
            "# A\n"
            "text\n"
            "## Taxonomy\n"
            "definition\n"
            "### Detail\n"
            "leaf\n"
            "## Gotchas / Anti-Pitfalls\n"
            "- INCOMPATIBLE_EXPLICIT\n"
            "```\n## Not a heading\n```\n"
        )
        sections = extract_sections(body)
        self.assertEqual(sections[0].heading, "")
        self.assertEqual([section.heading for section in sections],
                         ["", "A", "Taxonomy", "Detail",
                          "Gotchas / Anti-Pitfalls"])
        self.assertIsNone(sections[0].scope)
        self.assertEqual(sections[2].scope, "taxonomy")
        self.assertEqual(sections[3].scope, "taxonomy")
        self.assertEqual(sections[4].scope, "gotchas")
        self.assertIn("INCOMPATIBLE_EXPLICIT", sections[4].text)
        self.assertIn("## Not a heading", sections[4].text)

    def test_tokenize_and_relevance(self):
        self.assertEqual(tokenize("Amorphous_ALLoy アモルファス"),
                         ["amorphous_alloy", "アモルファス"])
        self.assertAlmostEqual(relevance(set(tokenize("amorphous")),
                                         "Amorphous alloy"), 1.0)
        self.assertAlmostEqual(relevance({"amorphous", "alloy"},
                                         "amorphous"), 0.5)
        self.assertEqual(relevance(set(), "anything"), 1.0)

    def test_scope_inference(self):
        self.assertEqual(scope_of({"type": "Gotcha"}), "gotchas")
        self.assertEqual(scope_of({"type": "Note", "tags": ["workflow"]}),
                         "workflow")
        self.assertEqual(scope_of({"type": "Note", "scope": "Synergistic"}),
                         "synergistic")
        self.assertEqual(scope_of({"type": "Note"}), "taxonomy")
        self.assertEqual(set(SCOPE_WEIGHTS),
                         {"taxonomy", "workflow", "synergistic", "gotchas"})
        self.assertEqual(SCOPE_WEIGHTS["gotchas"], 2.0)

    def test_validate_meta(self):
        self.assertEqual(validate_meta({"type": "Note"}), [])
        self.assertTrue(validate_meta({}))
        self.assertTrue(validate_meta({"type": ""}))
        self.assertTrue(validate_meta({"type": "Note", "tags": "EPO"}))
        self.assertTrue(validate_meta(
            {"type": "Note", "timestamp": "not-a-date"}))
        self.assertTrue(validate_meta({"type": "Note", "scope": "unknown"}))

    def test_iter_concepts_excludes_navigation_and_sorts(self):
        write(self.root, "b.md", node("type: Note\n"))
        write(self.root, "a/z.md", node("type: Note\n"))
        write(self.root, "index.md", node("type: Index\n"))
        write(self.root, "sub/log.md", node("type: Log\n"))
        write(self.root, "notes.txt", "ignore")
        rels = [c.rel for c in iter_concepts(self.root)]
        self.assertEqual(rels, ["a/z.md", "b.md"])

    def test_write_concept_is_atomic_and_roundtrips(self):
        target = self.root / "x/y.md"
        write_concept(target, {"type": "Note", "title": "Y"}, "# Y\n")
        self.assertEqual(load_concept(target, self.root).title, "Y")
        self.assertEqual(list(target.parent.glob("*.tmp")), [])

    def test_concept_is_a_dataclass(self):
        self.assertIsInstance(
            Concept(path=Path("a.md"), rel="a.md", meta={"type": "Note"},
                    body="", links=[]),
            Concept,
        )

    def test_parse_source_entry_valid_and_invalid(self):
        # valid minimal
        entry = parse_source_entry("patent-biblio:CN122301579A")
        self.assertEqual(entry.kind, "patent-biblio")
        self.assertEqual(entry.id, "CN122301579A")
        self.assertEqual(entry.attrs, {})
        self.assertEqual(entry.raw, "patent-biblio:CN122301579A")

        # valid with URL, colons in id, and all attributes
        full = ("datasheet:https://example.com/a:b.pdf "
                "issued=2024-05-01 retrieved=2026-11-07 via=web")
        entry2 = parse_source_entry(full)
        self.assertEqual(entry2.kind, "datasheet")
        self.assertEqual(entry2.id, "https://example.com/a:b.pdf")
        self.assertEqual(entry2.attrs, {
            "issued": "2024-05-01",
            "retrieved": "2026-11-07",
            "via": "web",
        })

        # invalid cases
        invalids = [
            "",
            "   ",
            123,
            "no-colon-entry",
            ":missing-kind",
            "missing-id:",
            "paper:id foo=bar",  # unknown attribute
            "paper:id issued=2026-02-30",  # invalid date (Feb 30)
            "paper:id issued=20261107",  # no hyphens
            "paper:id retrieved=2026-13-01",  # month 13
            "paper:id via=",  # empty value
            "paper:id no-equals",  # not key=value
            "paper:id via=a via=b",  # duplicate key
        ]
        for bad in invalids:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_source_entry(bad)  # type: ignore[arg-type]

    def test_parse_source_entry_ops_record_and_snapshot(self):
        self.assertIn("ops-record", KNOWN_SOURCE_KINDS)
        self.assertNotIn("ops-record", WEB_SOURCE_KINDS)
        self.assertIn("snapshot", SOURCE_ATTR_KEYS)

        entry = parse_source_entry("ops-record:records/log.md#sec-1 snapshot=tools-md-voicevox")
        self.assertEqual(entry.kind, "ops-record")
        self.assertEqual(entry.id, "records/log.md#sec-1")
        self.assertEqual(entry.attrs, {"snapshot": "tools-md-voicevox"})
        self.assertEqual(entry.raw, "ops-record:records/log.md#sec-1 snapshot=tools-md-voicevox")

        entry_via = parse_source_entry("ops-record:records/log.md via=manual snapshot=snap1")
        self.assertEqual(entry_via.kind, "ops-record")
        self.assertEqual(entry_via.id, "records/log.md")
        self.assertEqual(entry_via.attrs, {"via": "manual", "snapshot": "snap1"})

        self.assertIn("local-file", KNOWN_SOURCE_KINDS)
        self.assertNotIn("local-file", WEB_SOURCE_KINDS)
        entry_local = parse_source_entry(
            "local-file:notes.txt retrieved=2026-11-14 via=local-file snapshot=local_0123456789abcdef"
        )
        self.assertEqual(entry_local.kind, "local-file")
        self.assertEqual(entry_local.id, "notes.txt")
        self.assertEqual(
            entry_local.attrs,
            {
                "retrieved": "2026-11-14",
                "via": "local-file",
                "snapshot": "local_0123456789abcdef",
            },
        )

    def test_parse_source_entry_computational_screening(self):
        self.assertIn("computational-screening", KNOWN_SOURCE_KINDS)
        self.assertNotIn("computational-screening", WEB_SOURCE_KINDS)
        entry = parse_source_entry(
            "computational-screening:screening/run-1 issued=2026-10-18 retrieved=2026-12-18 via=repository"
        )
        self.assertEqual(entry.kind, "computational-screening")
        self.assertEqual(entry.id, "screening/run-1")
        self.assertEqual(
            entry.attrs,
            {"issued": "2026-10-18", "retrieved": "2026-12-18", "via": "repository"},
        )

    def test_parse_source_entry_genre_and_resolve_default(self):
        self.assertIn("genre", SOURCE_ATTR_KEYS)
        self.assertEqual(GENRE_VALUES, ("paper", "patent", "web", "other"))

        # Default mapping from kind when genre= is omitted
        self.assertEqual(resolve_source_genre(parse_source_entry("paper:10.1/x")), "paper")
        self.assertEqual(resolve_source_genre(parse_source_entry("preprint:arXiv:2309.06180")), "paper")
        self.assertEqual(resolve_source_genre(parse_source_entry("patent-biblio:EP1")), "patent")
        self.assertEqual(resolve_source_genre(parse_source_entry("web:https://example.com")), "web")
        self.assertEqual(resolve_source_genre(parse_source_entry("ops-record:log.md snapshot=s1")), "other")
        self.assertEqual(resolve_source_genre(parse_source_entry("local-file:notes.txt snapshot=s2")), "other")

        # Explicit genre= overrides kind default (e.g. web PDF of a paper)
        explicit_paper = parse_source_entry(
            "web:https://www.usenix.org/system/files/osdi22-yu.pdf retrieved=2026-11-13 via=web genre=paper"
        )
        self.assertEqual(explicit_paper.attrs["genre"], "paper")
        self.assertEqual(resolve_source_genre(explicit_paper), "paper")

        explicit_local = parse_source_entry(
            "local-file:report.pdf retrieved=2026-11-14 via=local-file snapshot=local_0123 genre=paper"
        )
        self.assertEqual(resolve_source_genre(explicit_local), "paper")

        with self.assertRaises(ValueError):
            parse_source_entry("local-file:notes.txt genre=invalid")

    def test_validate_meta_provenance_fields(self):
        # valid basis values
        for b in ("external", "model", "mixed", "ops-record"):
            self.assertEqual(validate_meta({"type": "Note", "basis": b}), [])
        # unknown string basis is not a structural error in validate_meta (reported as P9 in validate_provenance)
        self.assertEqual(validate_meta({"type": "Note", "basis": "unknown"}), [])
        # non-string basis remains a structural error
        self.assertTrue(validate_meta({"type": "Note", "basis": 123}))

        # valid sources
        self.assertEqual(validate_meta({
            "type": "Note",
            "sources": ["patent-biblio:EP1", "datasheet:https://ex.com retrieved=2026-11-07 via=web"],
        }), [])
        # unknown kind does NOT fail in validate_meta (warning in P7)
        self.assertEqual(validate_meta({
            "type": "Note",
            "sources": ["unknown-kind:xyz123 via=somewhere"],
        }), [])
        # invalid sources
        self.assertTrue(validate_meta({"type": "Note", "sources": "not-a-list"}))
        self.assertTrue(validate_meta({"type": "Note", "sources": [123]}))
        self.assertTrue(validate_meta({"type": "Note", "sources": ["bad entry no colon"]}))
        self.assertTrue(validate_meta({"type": "Note", "sources": ["paper:id issued=not-a-date"]}))

        # valid verified_at
        self.assertEqual(validate_meta({"type": "Note", "verified_at": "2026-11-07"}), [])
        # invalid verified_at
        self.assertTrue(validate_meta({"type": "Note", "verified_at": "2026-02-30"}))
        self.assertTrue(validate_meta({"type": "Note", "verified_at": "20261107"}))
        self.assertTrue(validate_meta({"type": "Note", "verified_at": 20261107}))

    def test_concept_provenance_properties_and_as_dict(self):
        meta = {
            "type": "Note",
            "basis": "mixed",
            "sources": ["patent-biblio:EP1"],
            "verified_at": "2026-11-07",
        }
        concept = Concept(path=Path("a.md"), rel="a.md", meta=meta, body="", links=[])
        self.assertEqual(concept.basis, "mixed")
        self.assertEqual(concept.sources, ["patent-biblio:EP1"])
        self.assertEqual(concept.verified_at, "2026-11-07")

        d = concept.as_dict()
        self.assertEqual(d["basis"], "mixed")
        self.assertEqual(d["sources"], ["patent-biblio:EP1"])
        self.assertEqual(d["verified_at"], "2026-11-07")

        # default when absent
        c_empty = Concept(path=Path("b.md"), rel="b.md", meta={"type": "Note"}, body="", links=[])
        self.assertIsNone(c_empty.basis)
        self.assertEqual(c_empty.sources, [])
        self.assertIsNone(c_empty.verified_at)
        d_empty = c_empty.as_dict()
        self.assertIsNone(d_empty["basis"])
        self.assertEqual(d_empty["sources"], [])
        self.assertIsNone(d_empty["verified_at"])

    def test_concept_sources_v03_entries_preserved_verbatim(self):
        entry1 = {
            "id": "arxiv-2406.06484",
            "resource": "https://arxiv.org/abs/2406.06484",
            "title": "Sample Paper",
            "x-okfkb-kind": "preprint",
            "x-okfkb-issued": "2024-06-10",
            "x-okfkb-custom": "keep-me",
        }
        entry2 = {
            "resource": "https://example.com/spec",
            "x-custom-flag": True,
        }
        target = self.root / "v03.md"
        write_concept(
            target,
            {"type": "Concept", "title": "AlN", "sources": [entry1, entry2]},
            "# AlN\n",
        )
        concept = load_concept(target, self.root)
        self.assertEqual(concept.sources, [entry1, entry2])
        self.assertEqual(concept.as_dict()["sources"], [entry1, entry2])

        records = concept.source_records
        self.assertEqual(len(records), 2)
        self.assertIsInstance(records[0], SourceRecord)
        self.assertEqual(records[0].id, "arxiv-2406.06484")
        self.assertEqual(records[0].resource, "https://arxiv.org/abs/2406.06484")
        self.assertEqual(records[0].title, "Sample Paper")
        self.assertEqual(
            records[0].extensions,
            {
                "x-okfkb-kind": "preprint",
                "x-okfkb-issued": "2024-06-10",
                "x-okfkb-custom": "keep-me",
            },
        )
        self.assertEqual(records[0].to_dict(), entry1)
        self.assertIsNone(records[1].id)
        self.assertEqual(records[1].to_dict(), entry2)

    def test_concept_sources_dual_format_and_legacy_unchanged(self):
        legacy = "patent-biblio:EP1 via=epo-ops"
        v03 = {
            "id": "arxiv-2406.06484",
            "resource": "https://arxiv.org/abs/2406.06484",
            "x-okfkb-kind": "preprint",
        }
        concept = Concept(
            path=self.root / "mixed.md",
            rel="mixed.md",
            meta={"type": "Concept", "sources": [legacy, v03]},
            body="",
            links=[],
        )
        self.assertEqual(concept.sources, [legacy, v03])
        self.assertEqual(concept.source_records, [SourceRecord.from_mapping(v03)])

    def test_concept_generated_and_verified_roundtrip(self):
        meta = {
            "type": "Concept",
            "title": "AlN",
            "generated": {"by": "okf-glm-runner/1", "at": "2026-11-28T00:00:00Z"},
            "verified": [
                {"by": "process:okf-morning-audit", "at": "2026-11-28"},
                {"by": "human:reviewer", "at": "2026-11-28T09:00:00Z"},
            ],
        }
        target = self.root / "trust.md"
        write_concept(target, meta, "# AlN\n")
        loaded = load_concept(target, self.root)

        self.assertEqual(
            loaded.generated,
            ProvenanceEvent(by="okf-glm-runner/1", at="2026-11-28T00:00:00Z"),
        )
        self.assertEqual(
            loaded.verified,
            [
                ProvenanceEvent(by="process:okf-morning-audit", at="2026-11-28"),
                ProvenanceEvent(by="human:reviewer", at="2026-11-28T09:00:00Z"),
            ],
        )
        d = loaded.as_dict()
        self.assertEqual(d["generated"], meta["generated"])
        self.assertEqual(d["verified"], meta["verified"])

    def test_concept_verified_bare_mapping_accepted_as_single_element_list(self):
        write(
            self.root,
            "bare.md",
            node(
                "type: Concept\n"
                "verified: {by: human:reviewer, at: \"2026-11-28\"}\n",
                "# Bare\n",
            ),
        )
        loaded = load_concept(self.root / "bare.md", self.root)
        self.assertEqual(
            loaded.verified,
            [ProvenanceEvent(by="human:reviewer", at="2026-11-28")],
        )
        self.assertEqual(validate_meta(loaded.meta), [])

    def test_validate_meta_v03_sources_generated_and_verified(self):
        valid = {
            "type": "Concept",
            "generated": {"by": "okf-glm-runner/1", "at": "2026-11-28T00:00:00Z"},
            "sources": [
                {
                    "resource": "https://example.com",
                    "x-okfkb-kind": "web",
                    "x-okfkb-issued": "2026-11-01",
                    "x-okfkb-retrieved": "2026-11-28",
                    "x-okfkb-genre": "web",
                }
            ],
            "verified": [{"by": "process:okf-morning-audit", "at": "2026-11-28"}],
            "x-okfkb-verified-at": "2026-11-28",
        }
        self.assertEqual(validate_meta(valid), [])
        self.assertTrue(validate_meta({"type": "Concept", "sources": [{"id": "missing-resource"}]}))
        self.assertTrue(validate_meta({"type": "Concept", "generated": {"by": "only-by"}}))
        self.assertTrue(validate_meta({"type": "Concept", "verified": ["not-a-mapping"]}))
        self.assertTrue(validate_meta({
            "type": "Concept",
            "sources": [{"resource": "https://example.com", "x-okfkb-issued": "not-a-date"}],
        }))
        self.assertTrue(validate_meta({
            "type": "Concept",
            "sources": [{"resource": "https://example.com", "x-okfkb-retrieved": "2026-13-40"}],
        }))
        self.assertTrue(validate_meta({
            "type": "Concept",
            "sources": [{"resource": "https://example.com", "x-okfkb-genre": "blog"}],
        }))
        self.assertTrue(validate_meta({
            "type": "Concept",
            "x-okfkb-verified-at": "invalid-date",
        }))

    def test_dump_frontmatter_orders_x_okfkb_source_keys_canonically(self):
        meta = {
            "type": "Concept",
            "sources": [
                {
                    "x-okfkb-genre": "paper",
                    "x-okfkb-via": "arxiv",
                    "x-okfkb-retrieved": "2026-11-28",
                    "x-okfkb-snapshot": "snap1",
                    "x-okfkb-issued": "2024-06-10",
                    "x-okfkb-kind": "preprint",
                    "resource": "https://arxiv.org/abs/2406.06484",
                    "id": "arxiv-2406.06484",
                }
            ],
        }
        dumped = dump_frontmatter(meta)
        expected = (
            "---\n"
            "type: Concept\n"
            "sources:\n"
            "  - id: arxiv-2406.06484\n"
            "    resource: https://arxiv.org/abs/2406.06484\n"
            "    x-okfkb-kind: preprint\n"
            '    x-okfkb-issued: "2024-06-10"\n'
            '    x-okfkb-retrieved: "2026-11-28"\n'
            "    x-okfkb-via: arxiv\n"
            "    x-okfkb-snapshot: snap1\n"
            "    x-okfkb-genre: paper\n"
            "---\n"
        )
        self.assertEqual(dumped, expected)

    def test_extract_links_transparent_headings_keep_parent_heading(self):
        body = (
            "## Workflow / Implementation\n"
            "intro\n"
            "### 出典に基づく整理\n"
            "[link1](a.md)\n"
            "### 一般知識（未検証）\n"
            "[link2](b.md)\n"
            "### General Knowledge (Unverified)\n"
            "[link3](c.md)\n"
            "### Based on Sources\n"
            "[link4](d.md)\n"
            "## Gotchas / Anti-Pitfalls\n"
            "[link5](e.md)\n"
        )
        links = extract_links(body, "x.md")
        self.assertEqual(
            [link.heading for link in links],
            [
                "Workflow / Implementation",
                "Workflow / Implementation",
                "Workflow / Implementation",
                "Workflow / Implementation",
                "Gotchas / Anti-Pitfalls",
            ],
        )
        self.assertEqual(
            [link.section_scope for link in links],
            ["workflow", "workflow", "workflow", "workflow", "gotchas"],
        )


class SourceEntryMappingTests(unittest.TestCase):
    def test_source_entry_from_mapping_verbatim_vs_normalized(self):
        from okf_kb_agent.wiki.export import _source_entry_from_mapping
        from okf_kb_agent.wiki.model import (
            coerce_source_entry,
            source_entry_from_mapping,
        )
        from okf_kb_agent.wiki.validate import _coerce_source_entry

        arxiv_item = {
            "resource": "https://arxiv.org/abs/2406.06484",
            "x-okfkb-issued": "2024-06-10",
            "x-okfkb-via": "arxiv",
        }
        v_entry = source_entry_from_mapping(arxiv_item, normalize_id=False)
        self.assertEqual(v_entry.kind, "preprint")
        self.assertEqual(v_entry.id, "https://arxiv.org/abs/2406.06484")
        self.assertEqual(v_entry.raw, "https://arxiv.org/abs/2406.06484")
        self.assertEqual(v_entry.attrs, {"issued": "2024-06-10", "via": "arxiv"})
        self.assertEqual(_coerce_source_entry(arxiv_item), v_entry)

        e_entry = source_entry_from_mapping(arxiv_item, normalize_id=True)
        self.assertEqual(e_entry.kind, "preprint")
        self.assertEqual(e_entry.id, "arXiv:2406.06484")
        self.assertEqual(e_entry.raw, "preprint:arXiv:2406.06484")
        self.assertEqual(_source_entry_from_mapping(arxiv_item), e_entry)

        doi_item = {"resource": "https://doi.org/10.1000/xyz123"}
        self.assertEqual(
            coerce_source_entry(doi_item, normalize_id=True).id,
            "10.1000/xyz123",
        )
        self.assertEqual(
            coerce_source_entry(doi_item, normalize_id=False).id,
            "https://doi.org/10.1000/xyz123",
        )

        patent_item = {"resource": "https://patents.google.com/patent/EP9999999B1"}
        self.assertEqual(
            coerce_source_entry(patent_item, normalize_id=True).id,
            "EP9999999B1",
        )
        self.assertEqual(
            coerce_source_entry(patent_item, normalize_id=False).id,
            "https://patents.google.com/patent/EP9999999B1",
        )

        empty_snap = {"resource": "log.md", "x-okfkb-snapshot": "   "}
        v_snap = _coerce_source_entry(empty_snap)
        self.assertEqual(v_snap.kind, "ops-record")
        self.assertIn("snapshot", v_snap.attrs)
        self.assertEqual(v_snap.attrs["snapshot"], "")
        e_snap = _source_entry_from_mapping(empty_snap)
        self.assertNotIn("snapshot", e_snap.attrs)

        self.assertIsNone(coerce_source_entry({"title": "no resource"}))
        self.assertIsNone(coerce_source_entry(123))
        with self.assertRaises(ValueError):
            source_entry_from_mapping({"title": "no resource"})


class DomainAndScopeTests(unittest.TestCase):
    def test_x_okfkb_domain_roundtrip_and_yaml11_traps(self):
        meta = {
            "type": "Concept",
            "title": "Fe-Si-B-Nb-Cu-Y-N-No alloy",
            "x-okfkb-domain": {
                "category": "Material",
                "chemical_symbols": ["Fe", "Si", "B", "Nb", "Cu", "Y", "N", "No"],
                "excluded_elements": ["Co"],
                "is_negated": False,
                "negated_conditions": [],
                "quantitative_specs": [
                    {"metric": "saturation_flux_density", "condition": ">= 1.2 T"},
                    {"metric": "coercivity", "condition": "<= 0.5 T"},
                    {"metric": "annealing_temp", "condition": "500-550 C"},
                ],
            },
            "x-okfkb-needs-reaudit": [
                {"parent": "concepts/base.md", "reason": "correction:typo", "at": "2027-01-02"},
            ],
        }
        doc = dump_document(meta, "# Alloy\n")
        parsed_meta, parsed_body = parse_frontmatter(doc)
        self.assertEqual(validate_meta(parsed_meta), [])
        self.assertEqual(parsed_meta["x-okfkb-domain"], meta["x-okfkb-domain"])
        self.assertEqual(parsed_meta["x-okfkb-needs-reaudit"], meta["x-okfkb-needs-reaudit"])
        self.assertEqual(parsed_body, "# Alloy\n")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / "concepts/alloy.md"
            p.parent.mkdir(parents=True)
            write_concept(p, parsed_meta, parsed_body)
            concept = load_concept(p, root)
            self.assertIsNotNone(concept.domain_spec)
            assert concept.domain_spec is not None
            self.assertEqual(concept.domain_spec.category, "Material")
            self.assertIn("Y", concept.domain_spec.chemical_symbols)
            self.assertIn("N", concept.domain_spec.chemical_symbols)
            self.assertIn("No", concept.domain_spec.chemical_symbols)
            self.assertEqual(concept.domain_spec.excluded_elements, ("Co",))
            self.assertFalse(concept.domain_spec.is_negated)
            self.assertTrue(concept.needs_reaudit)
            self.assertEqual(len(concept.reaudit_records), 1)

    def test_h2_heading_scopes_for_taxonomy_synergistic_gotchas(self):
        self.assertEqual(scope_from_heading("Taxonomy & Synonyms"), "taxonomy")
        self.assertEqual(scope_from_heading("Synergistic Combinations"), "synergistic")
        self.assertEqual(scope_from_heading("実施例"), "synergistic")
        self.assertEqual(scope_from_heading("Gotchas & Trade-offs"), "gotchas")
        self.assertEqual(scope_from_heading("比較例とトレードオフ"), "gotchas")

        body = (
            "# Alloy\n\n"
            "## Taxonomy & Synonyms\n"
            "[base](base.md)\n\n"
            "## Synergistic Combinations\n"
            "[good](good.md)\n\n"
            "## Gotchas & Trade-offs\n"
            "[bad](bad.md)\n"
        )
        links = extract_links(body, "concepts/alloy.md")
        scope_by_target = {lnk.target: lnk.section_scope for lnk in links}
        self.assertEqual(scope_by_target["base.md"], "taxonomy")
        self.assertEqual(scope_by_target["good.md"], "synergistic")
        self.assertEqual(scope_by_target["bad.md"], "gotchas")


if __name__ == "__main__":
    unittest.main()
