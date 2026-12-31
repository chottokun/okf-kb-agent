"""Tests for generic tag exclusion and term/path scrubbing in ``okf export``."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from okf_kb_agent.wiki.cli import main as okf_main
from okf_kb_agent.wiki.export import export_bundle, export_kb
from okf_kb_agent.wiki.export_filter import (
    EXCLUDED_NOTE_LABEL,
    EXCLUDED_TAG_LABEL,
    check_export_bundle,
    filter_export_bundle,
)


def _write_note(
    kb: Path,
    rel: str,
    *,
    note_type: str = "Concept",
    title: str,
    description: str = "desc",
    tags: list[str] | None = None,
    publication: str | None = None,
    sources: list[str] | None = None,
    body: str = "Body text.\n",
) -> None:
    path = kb / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    tag_str = ", ".join(tags or [])
    lines = [
        "---",
        f"type: {note_type}",
        f'title: "{title}"',
        f'description: "{description}"',
        f"tags: [{tag_str}]",
    ]
    if publication is not None:
        lines.append(f"publication: {publication}")
    if sources is not None:
        lines.append("sources:")
        for src in sources:
            lines.append(f'  - "{src}"')
    lines.extend([
        "scope: taxonomy",
        "basis: external",
        "---",
        "",
        f"# {title}",
        "",
        body,
    ])
    path.write_text("\n".join(lines), encoding="utf-8")


def _make_sample_kb(root: Path, name: str = "kb-example") -> Path:
    kb = root / name
    _write_note(
        kb,
        "concepts/public-note.md",
        title="Public Note",
        description="Note where the private/draft tag is not applied.",
        tags=["public", "guide"],
        sources=["preprint:arXiv:2401.00001 via=arxiv"],
        body=(
            "See [Secret](secret-note.md) and plain secret-note mention.\n"
            "Also note the private/draft tag is not applied here.\n"
            "Unix path /home/alice/work/doc.md and Win path C:\\Users\\alice\\work\\doc.md.\n"  # public-guard: allow
            "KB ref: kb-example.\n"
        ),
    )
    _write_note(
        kb,
        "concepts/secret-note.md",
        title="Secret Note",
        description="Internal draft note",
        tags=["private/draft", "internal"],
        sources=["preprint:arXiv:2401.00001 via=arxiv"],
        body="Secret body referencing secret-note.\n",
    )
    _write_note(
        kb,
        "concepts/patent-ep000a1.md",
        note_type="Patent",
        title="Concept Patent",
        tags=["private/draft", "patent"],
        publication="EP000A1",
        body="Restricted patent note.\n",
    )
    _write_note(
        kb,
        "patents/EP111A1.md",
        note_type="Patent",
        title="Public Patent",
        tags=["patent"],
        publication="EP111A1",
        body="Public patent mentioning secret-note.\n",
    )
    (kb / "synonyms.json").write_text(
        json.dumps({
            "groups": [
                ["alpha", "secret-note", "beta"],
                ["private/draft", "only-one-left"],
                ["gamma", "delta"],
            ]
        }),
        encoding="utf-8",
    )
    return kb


class TestExportFilter(unittest.TestCase):
    def test_noop_returns_bundle_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb = _make_sample_kb(Path(tmpdir))
            bundle = export_bundle(
                [(kb, "Example")],
                cache_dirs=[],
                generated_at="2026-12-01T00:00:00+09:00",
            )
            filtered = filter_export_bundle(bundle)
            self.assertIs(filtered, bundle)
            self.assertEqual(check_export_bundle(bundle, scrub_home_paths=False), [])
            # With default flags, check_export_bundle still catches home paths.
            home_leftovers = check_export_bundle(bundle)
            self.assertTrue(any("home path" in m for m in home_leftovers))

    def test_drops_tagged_concepts_and_adjusts_stats_single_kb(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb = _make_sample_kb(Path(tmpdir))
            single = export_kb(kb, cache_dirs=[], format_version=2)
            # Before filtering: 3 concepts (public, secret, patent-ep000a1), 2 patents (EP111A1, EP000A1), total_notes=4
            self.assertEqual(single["stats"]["concepts"], 3)
            self.assertEqual(single["stats"]["patents"], 2)
            self.assertEqual(single["stats"]["total_notes"], 4)
            self.assertEqual(single["stats"]["synonym_groups"], 3)

            filtered = filter_export_bundle(
                single,
                exclude_tags=("private/draft",),
                scrub_terms={"kb-example": "kb-public"},
            )
            self.assertEqual([c["slug"] for c in filtered["concepts"]], ["public-note"])
            self.assertEqual([p["slug"] for p in filtered["patents"]], ["EP111A1"])
            self.assertEqual(filtered["stats"]["concepts"], 1)
            self.assertEqual(filtered["stats"]["patents"], 1)
            self.assertEqual(filtered["stats"]["total_notes"], 2)
            self.assertEqual(filtered["stats"]["synonym_groups"], 2)
            self.assertEqual(filtered["id"], "kb-public")
            self.assertEqual(filtered["label"], "kb-public")

            # Original bundle was not mutated
            self.assertEqual(single["stats"]["concepts"], 3)

    def test_neutralises_prose_tags_slug_refs_links_synonyms_and_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb = _make_sample_kb(Path(tmpdir))
            bundle = export_bundle(
                [(kb, "Example")],
                cache_dirs=[],
                generated_at="2026-12-01T00:00:00+09:00",
            )
            filtered = filter_export_bundle(
                bundle,
                exclude_tags=("private/draft",),
                scrub_terms={"kb-example": "kb-public"},
            )
            # Top-level mirror stays consistent with kbs[0]
            self.assertEqual(filtered["stats"], filtered["kbs"][0]["stats"])
            self.assertEqual(filtered["concepts"], filtered["kbs"][0]["concepts"])
            self.assertEqual(filtered["patents"], filtered["kbs"][0]["patents"])
            self.assertEqual(filtered["synonyms"], filtered["kbs"][0]["synonyms"])
            self.assertEqual(filtered["papers"], filtered["kbs"][0]["papers"])
            self.assertEqual(filtered["kb"], "kb-public")

            pub = filtered["concepts"][0]
            self.assertEqual(pub["links"], [])
            self.assertNotIn("private/draft", pub["description"])
            self.assertIn(EXCLUDED_TAG_LABEL, pub["description"])
            self.assertNotIn("secret-note", pub["body"])
            self.assertIn(EXCLUDED_NOTE_LABEL, pub["body"])
            self.assertNotIn("private/draft", pub["body"])
            self.assertNotIn("/home/alice/", pub["body"])  # public-guard: allow
            self.assertIn("~/work/doc.md", pub["body"])  # public-guard: allow
            self.assertNotIn("C:\\Users\\alice\\", pub["body"])
            self.assertIn("~\\work\\doc.md", pub["body"])
            self.assertNotIn("kb-example", pub["body"])
            self.assertIn("kb-public", pub["body"])

            # Synonyms: secret-note dropped from group 1, private/draft dropped leaving <2 so group 2 removed
            self.assertEqual(
                filtered["synonyms"]["groups"],
                [["alpha", "beta"], ["gamma", "delta"]],
            )

            # Paper related_concepts cleaned
            self.assertEqual(filtered["papers"][0]["related_concepts"], ["public-note"])

            # Check passes cleanly
            self.assertEqual(
                check_export_bundle(
                    filtered,
                    exclude_tags=("private/draft",),
                    scrub_terms={"kb-example": "kb-public"},
                ),
                [],
            )

    def test_check_catches_surviving_tagged_concept_and_home_paths(self) -> None:
        bundle = {
            "concepts": [
                {
                    "slug": "leaky",
                    "title": "Leaky",
                    "description": "clean",
                    "tags": ["private/draft"],
                    "body": "path /home/bob/data.txt",  # public-guard: allow
                    "links": [],
                }
            ],
            "patents": [],
            "synonyms": {"groups": []},
            "stats": {"concepts": 1, "patents": 0, "total_notes": 1, "synonym_groups": 0},
        }
        leftovers = check_export_bundle(bundle, exclude_tags=("private/draft",))
        self.assertTrue(any("surviving concept carries excluded tag" in m for m in leftovers))
        self.assertTrue(any("Unix home path" in m for m in leftovers))

    def test_self_verify_raises_when_scrub_term_still_present(self) -> None:
        bundle = {
            "concepts": [
                {
                    "slug": "one",
                    "title": "One",
                    "description": "kb-example",
                    "tags": ["public"],
                    "body": "text",
                    "links": [],
                }
            ],
            "patents": [],
            "synonyms": {"groups": []},
            "stats": {"concepts": 1, "patents": 0, "total_notes": 1, "synonym_groups": 0},
        }
        with self.assertRaises(ValueError):
            filter_export_bundle(bundle, scrub_terms={"kb-example": "kb-example-v2"})

    def test_cli_export_and_check_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb = _make_sample_kb(root)
            raw_out = root / "raw.json"
            clean_out = root / "clean.json"

            # Unfiltered export
            rc = okf_main(["export", str(kb), "--cache-dir", str(root), "--out", str(raw_out)])
            self.assertEqual(rc, 0)

            # check-export fails on unfiltered bundle
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = okf_main([
                    "check-export",
                    str(raw_out),
                    "--exclude-tag",
                    "private/draft",
                    "--scrub-term",
                    "kb-example=kb-public",
                ])
            self.assertEqual(rc, 1)
            self.assertTrue(buf.getvalue().strip())

            # Filtered export
            rc = okf_main([
                "export",
                str(kb),
                "--cache-dir",
                str(root),
                "--exclude-tag",
                "private/draft",
                "--scrub-term",
                "kb-example=kb-public",
                "--out",
                str(clean_out),
            ])
            self.assertEqual(rc, 0)

            # check-export passes on filtered bundle
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = okf_main([
                    "check-export",
                    str(clean_out),
                    "--exclude-tag",
                    "private/draft",
                    "--scrub-term",
                    "kb-example=kb-public",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), "OK")

            # Verify written JSON is clean and consistent
            data = json.loads(clean_out.read_text(encoding="utf-8"))
            self.assertEqual([c["slug"] for c in data["concepts"]], ["public-note"])
            self.assertEqual(data["stats"], data["kbs"][0]["stats"])

    def test_cli_rejects_invalid_scrub_term(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb = _make_sample_kb(root)
            dummy = root / "dummy.json"
            dummy.write_text("{}", encoding="utf-8")
            for bad in ("no-equals", "=empty-old"):
                rc = okf_main(["export", str(kb), "--scrub-term", bad])
                self.assertEqual(rc, 2)
            # check-export rejects empty OLD, but accepts bare OLD
            rc = okf_main(["check-export", str(dummy), "--scrub-term", "=empty-old"])
            self.assertEqual(rc, 2)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = okf_main(["check-export", str(dummy), "--scrub-term", "old-token"])
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), "OK")

    def test_links_related_concepts_patent_ids_and_synonyms_scrubbed(self) -> None:
        bundle = {
            "concepts": [
                {
                    "slug": "keep-kb-example",
                    "title": "Keep",
                    "description": "ok",
                    "tags": ["public"],
                    "links": ["drop-me", "other-kb-example"],
                    "patent_ids": ["EP000A1", "ep111a1"],
                    "body": "clean",
                },
                {
                    "slug": "drop-me",
                    "title": "Drop",
                    "description": "x",
                    "tags": ["private/draft"],
                    "links": [],
                    "body": "x",
                },
                {
                    "slug": "drop-patent",
                    "type": "Patent",
                    "title": "Drop Patent",
                    "publication": "EP000A1",
                    "tags": ["private/draft"],
                    "links": [],
                    "body": "x",
                },
            ],
            "patents": [
                {
                    "slug": "EP111A1",
                    "title": "Keep Patent",
                    "tags": ["patent"],
                    "publication": "EP111A1",
                    "related_concepts": ["drop-me", "other-kb-example"],
                }
            ],
            "papers": [
                {
                    "id": "p1",
                    "related_concepts": ["drop-me", "other-kb-example"],
                }
            ],
            "synonyms": {
                "note": "from kb-example",
                "groups": [
                    ["alpha", "see drop-me", "beta"],
                    ["private/draft term", "gamma"],
                ],
            },
            "stats": {"concepts": 3, "patents": 1, "total_notes": 4, "synonym_groups": 2, "papers": 1},
        }
        filtered = filter_export_bundle(
            bundle,
            exclude_tags=("private/draft",),
            scrub_terms={"kb-example": "kb-public"},
        )
        keep = filtered["concepts"][0]
        self.assertEqual(keep["links"], ["other-kb-public"])
        self.assertEqual(keep["patent_ids"], ["ep111a1"])
        self.assertEqual(filtered["patents"][0]["related_concepts"], ["other-kb-public"])
        self.assertEqual(filtered["papers"][0]["related_concepts"], ["other-kb-public"])
        self.assertEqual(filtered["synonyms"]["note"], "from kb-public")
        self.assertEqual(filtered["synonyms"]["groups"], [["alpha", "beta"]])
        self.assertEqual(filtered["stats"]["synonym_groups"], 1)

    def test_tagged_patent_dropped_including_scope_patents(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb = root / "kb-pat"
            _write_note(
                kb,
                "patents/EP200A1.md",
                note_type="Patent",
                title="Private Patent",
                tags=["private/draft", "patent"],
                publication="EP200A1",
            )
            _write_note(
                kb,
                "patents/EP201A1.md",
                note_type="Patent",
                title="Public Patent",
                tags=["patent"],
                publication="EP201A1",
            )
            bundle = export_bundle(
                [(kb, "Patents")],
                cache_dirs=[],
                scope="patents",
                exclude_tags=("private/draft",),
                generated_at="2026-12-01T00:00:00+09:00",
            )
            self.assertEqual(bundle["concepts"], [])
            self.assertEqual([p["slug"] for p in bundle["patents"]], ["EP201A1"])
            self.assertEqual(bundle["stats"]["patents"], 1)
            self.assertEqual(bundle["stats"]["total_notes"], 1)

    def test_orphan_paper_dropped_but_originally_empty_kept(self) -> None:
        bundle = {
            "concepts": [
                {"slug": "drop-c", "tags": ["private/draft"], "links": [], "body": ""},
                {"slug": "keep-c", "tags": ["public"], "links": [], "body": ""},
            ],
            "patents": [],
            "papers": [
                {"id": "orphan", "related_concepts": ["drop-c"]},
                {"id": "empty-orig", "related_concepts": []},
                {"id": "surviving", "related_concepts": ["drop-c", "keep-c"]},
            ],
            "synonyms": {"groups": []},
            "stats": {"concepts": 2, "patents": 0, "total_notes": 2, "synonym_groups": 0, "papers": 3},
        }
        filtered = filter_export_bundle(bundle, exclude_tags=("private/draft",))
        self.assertEqual([p["id"] for p in filtered["papers"]], ["empty-orig", "surviving"])
        self.assertEqual(filtered["stats"]["papers"], 2)

    def test_scrub_order_slug_and_tag_before_scrub_terms(self) -> None:
        bundle = {
            "concepts": [
                {
                    "slug": "pub",
                    "tags": ["public"],
                    "links": [],
                    "body": "Ref secret-note and tag private/draft.",
                },
                {
                    "slug": "secret-note",
                    "tags": ["private/draft"],
                    "links": [],
                    "body": "hidden",
                },
            ],
            "patents": [],
            "synonyms": {"groups": []},
            "stats": {"concepts": 2, "patents": 0, "total_notes": 2, "synonym_groups": 0},
        }
        # If scrub_terms ran first, secret-note would become "renamed" instead of [excluded note].
        filtered = filter_export_bundle(
            bundle,
            exclude_tags=("private/draft",),
            scrub_terms={"secret-note": "renamed", "private/draft": "tag-renamed"},
        )
        body = filtered["concepts"][0]["body"]
        self.assertIn(EXCLUDED_NOTE_LABEL, body)
        self.assertIn(EXCLUDED_TAG_LABEL, body)
        self.assertNotIn("renamed", body)

    def test_boundary_aware_tag_matching_and_prefix_overlapping_tags(self) -> None:
        bundle = {
            "concepts": [
                {
                    "slug": "pub",
                    "tags": ["private/draft-v2", "international"],
                    "links": [],
                    "body": "Keep private/draft-v2 and international; drop private/draft and internal.",
                },
                {
                    "slug": "drop",
                    "tags": ["private/draft"],
                    "links": [],
                    "body": "gone",
                },
            ],
            "patents": [],
            "synonyms": {"groups": []},
            "stats": {"concepts": 2, "patents": 0, "total_notes": 2, "synonym_groups": 0},
        }
        filtered = filter_export_bundle(bundle, exclude_tags=("private/draft", "internal"))
        pub = filtered["concepts"][0]
        self.assertEqual(pub["tags"], ["private/draft-v2", "international"])
        self.assertIn("private/draft-v2", pub["body"])
        self.assertIn("international", pub["body"])
        self.assertEqual(pub["body"].count(EXCLUDED_TAG_LABEL), 2)

    def test_multi_kb_same_slug_scoped_per_kb(self) -> None:
        bundle = {
            "kbs": [
                {
                    "id": "kb-a",
                    "concepts": [
                        {"slug": "shared-slug", "rel": "concepts/shared-slug.md", "tags": ["private/draft"], "links": [], "body": "a"},
                        {"slug": "a-pub", "rel": "concepts/a-pub.md", "tags": ["public"], "links": ["shared-slug"], "body": "see shared-slug"},
                    ],
                    "patents": [],
                    "synonyms": {"groups": []},
                    "stats": {"concepts": 2, "patents": 0, "total_notes": 2, "synonym_groups": 0},
                },
                {
                    "id": "kb-b",
                    "concepts": [
                        {"slug": "shared-slug", "rel": "concepts/shared-slug.md", "tags": ["public"], "links": [], "body": "b keeps shared-slug"},
                    ],
                    "patents": [],
                    "synonyms": {"groups": []},
                    "stats": {"concepts": 1, "patents": 0, "total_notes": 1, "synonym_groups": 0},
                },
            ],
            "warnings": [],
        }
        filtered = filter_export_bundle(bundle, exclude_tags=("private/draft",))
        kb_a, kb_b = filtered["kbs"]
        self.assertEqual([c["slug"] for c in kb_a["concepts"]], ["a-pub"])
        self.assertEqual(kb_a["concepts"][0]["links"], [])
        self.assertIn(EXCLUDED_NOTE_LABEL, kb_a["concepts"][0]["body"])
        self.assertEqual([c["slug"] for c in kb_b["concepts"]], ["shared-slug"])
        self.assertEqual(kb_b["concepts"][0]["rel"], "concepts/shared-slug.md")
        self.assertEqual(kb_b["concepts"][0]["body"], "b keeps shared-slug")

    def test_external_urls_preserved_and_wikilinks_neutralised(self) -> None:
        bundle = {
            "concepts": [
                {
                    "slug": "pub",
                    "tags": ["public"],
                    "links": [],
                    "body": (
                        "Keep https://example.com/secret-note and http://example.org/secret-note "
                        "and mailto:secret-note@example.com and [ext](https://example.com/secret-note). "
                        "Drop [[secret-note|Custom Label]] and [[secret-note]]."
                    ),
                },
                {"slug": "secret-note", "tags": ["private/draft"], "links": [], "body": "x"},
            ],
            "patents": [],
            "synonyms": {"groups": []},
            "stats": {"concepts": 2, "patents": 0, "total_notes": 2, "synonym_groups": 0},
        }
        filtered = filter_export_bundle(bundle, exclude_tags=("private/draft",))
        body = filtered["concepts"][0]["body"]
        self.assertIn("https://example.com/secret-note", body)
        self.assertIn("http://example.org/secret-note", body)
        self.assertIn("mailto:secret-note@example.com", body)
        self.assertIn("[ext](https://example.com/secret-note)", body)
        self.assertNotIn("[[secret-note", body)
        self.assertNotIn("Custom Label", body)
        self.assertEqual(body.count(EXCLUDED_NOTE_LABEL), 2)

    def test_home_path_variants_and_flag_behavior(self) -> None:
        bundle = {
            "concepts": [
                {
                    "slug": "pub",
                    "tags": ["public"],
                    "links": [],
                    "body": (
                        "/home/alice/a.md /Users/bob/b.md "  # public-guard: allow
                        "C:\\Users\\carol\\c.md c:/Users/dave/d.md "  # public-guard: allow
                        "end=/home/eve. (/Users/frank)"  # public-guard: allow
                    ),
                }
            ],
            "patents": [],
            "synonyms": {"groups": []},
            "stats": {"concepts": 1, "patents": 0, "total_notes": 1, "synonym_groups": 0},
        }
        # check-export with no flags checks home paths by default
        leftovers = check_export_bundle(bundle)
        self.assertTrue(any("Unix home path" in m for m in leftovers))
        self.assertTrue(any("Windows home path" in m for m in leftovers))
        self.assertEqual(check_export_bundle(bundle, scrub_home_paths=False), [])

        # filter with explicit scrub_home_paths=True even without tags/terms
        filtered = filter_export_bundle(bundle, scrub_home_paths=True)
        body = filtered["concepts"][0]["body"]
        self.assertEqual(body, "~/a.md ~/b.md ~\\c.md ~/d.md end=~. (~)")  # public-guard: allow
        self.assertEqual(check_export_bundle(filtered), [])

        # filter with scrub_home_paths=False preserves home paths
        kept = filter_export_bundle(bundle, scrub_home_paths=False)
        self.assertIs(kept, bundle)

    def test_check_export_cli_json_nondict_and_home_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            arr_file = root / "arr.json"
            arr_file.write_text("[]", encoding="utf-8")
            rc = okf_main(["check-export", str(arr_file)])
            self.assertEqual(rc, 1)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = okf_main(["check-export", str(arr_file), "--json"])
            self.assertEqual(rc, 1)
            self.assertFalse(json.loads(buf.getvalue())["ok"])

            home_file = root / "home.json"
            home_file.write_text(json.dumps({"note": "/Users/alice/doc.md"}), encoding="utf-8")  # public-guard: allow
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = okf_main(["check-export", str(home_file), "--json"])
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["leftovers"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = okf_main(["check-export", str(home_file), "--no-scrub-home-paths", "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])

    def test_warnings_and_casefold_total_notes(self) -> None:
        bundle = {
            "concepts": [
                {"slug": "EP111a1", "tags": ["public"], "links": [], "body": ""},
                {"slug": "drop-c", "tags": ["private/draft"], "links": [], "body": ""},
            ],
            "patents": [
                {"slug": "ep111A1", "tags": ["patent"], "related_concepts": []},
            ],
            "warnings": [
                "unparseable source in drop-c: 'bad' (err)",
                "unparseable source in EP111a1: 'bad' (err)",
            ],
            "synonyms": {"groups": []},
            "stats": {"concepts": 2, "patents": 1, "total_notes": 2, "synonym_groups": 0},
        }
        filtered = filter_export_bundle(bundle, exclude_tags=("private/draft",))
        self.assertEqual(filtered["stats"]["total_notes"], 1)
        self.assertEqual(filtered["warnings"], ["unparseable source in EP111a1: 'bad' (err)"])

    def test_format_v1_and_scope_concepts(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb = _make_sample_kb(Path(tmpdir))
            v1 = export_kb(kb, cache_dirs=[], format_version=1)
            filtered = filter_export_bundle(v1, exclude_tags=("private/draft",))
            self.assertNotIn("papers", filtered)
            self.assertEqual([c["slug"] for c in filtered["concepts"]], ["public-note"])

            sc = export_bundle(
                [(kb, "Example")],
                cache_dirs=[],
                scope="concepts",
                exclude_tags=("private/draft",),
                generated_at="2026-12-01T00:00:00+09:00",
            )
            self.assertEqual([c["slug"] for c in sc["concepts"]], ["public-note"])
            self.assertEqual(sc["patents"], [])

    def test_write_export_bundle_fail_closed_no_file_created(self) -> None:
        from okf_kb_agent.wiki.export import write_export_bundle

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb = _make_sample_kb(root)
            out_path = root / "must-not-exist.json"
            with self.assertRaises(ValueError):
                write_export_bundle(
                    out_path,
                    [(kb, "Example")],
                    cache_dirs=[],
                    scrub_terms={"kb-example": "kb-example-v2"},
                )
            self.assertFalse(out_path.exists())

    def test_v3_relations_attributes_rules_and_warnings_filtering(self) -> None:
        bundle = {
            "format_version": 3,
            "kbs": [
                {
                    "id": "kb-example",
                    "concepts": [
                        {
                            "slug": "keep-note",
                            "tags": ["public"],
                            "event_at": "2024-01",
                            "event_precision": "month",
                            "recorded_at": "2026-01-01T00:00:00.000000Z",
                            "links": [],
                            "relations": [
                                {
                                    "rel": "supports",
                                    "target": "concepts/secret-note.md",
                                    "target_slug": "secret-note",
                                    "event_at": None,
                                },
                                {
                                    "rel": "cites",
                                    "target": "patents/EP000A1.md",
                                    "target_slug": "EP000A1",
                                    "event_at": None,
                                },
                                {
                                    "rel": "supports",
                                    "target": "concepts/other-note.md",
                                    "target_slug": "other-note",
                                    "event_at": "2024-02",
                                },
                            ],
                            "attributes": {
                                "summary": "from kb-example",
                                "tags": ["private/draft", "keep-tag"],
                                "kb-example-key": "val",
                            },
                            "extensions": {},
                        },
                        {
                            "slug": "secret-note",
                            "tags": ["private/draft"],
                            "event_at": "2025-01",
                            "links": [],
                            "relations": [],
                            "attributes": {},
                            "extensions": {},
                        },
                        {
                            "slug": "drop-pat",
                            "type": "Patent",
                            "publication": "EP000A1",
                            "tags": ["private/draft"],
                            "event_at": None,
                            "links": [],
                            "relations": [],
                            "attributes": {},
                            "extensions": {},
                        },
                    ],
                    "patents": [],
                    "synonyms": {"groups": []},
                    "relation_rules": {
                        "supports": {
                            "parent": None,
                            "inverse": "supported_by",
                            "transitive": False,
                            "symmetric": False,
                            "aliases": ["kb-example-alias"],
                            "disabled": False,
                        },
                        "kb-example-rule": {
                            "parent": None,
                            "inverse": None,
                            "transitive": False,
                            "symmetric": False,
                            "aliases": [],
                            "disabled": False,
                        },
                    },
                    "warnings": [
                        "invalid event_at in secret-note: 'bad' (err)",
                        "invalid relation in secret-note: entry 0 missing rel",
                        "invalid attributes in keep-note: must be a mapping",
                    ],
                    "stats": {
                        "concepts": 3,
                        "patents": 0,
                        "total_notes": 3,
                        "synonym_groups": 0,
                        "event_known": 2,
                        "relations": 3,
                    },
                }
            ],
            "warnings": [],
        }

        filtered = filter_export_bundle(
            bundle,
            exclude_tags=("private/draft",),
            scrub_terms={"kb-example": "kb-public"},
        )
        kb = filtered["kbs"][0]
        keep = kb["concepts"][0]
        # Excluded slug and excluded patent relation entries are dropped entirely
        self.assertEqual(
            keep["relations"],
            [
                {
                    "rel": "supports",
                    "target": "concepts/other-note.md",
                    "target_slug": "other-note",
                    "event_at": "2024-02",
                }
            ],
        )
        # Nested attributes.tags is scrubbed (not exempted like top-level tags)
        self.assertEqual(keep["attributes"]["tags"], [EXCLUDED_TAG_LABEL, "keep-tag"])
        self.assertEqual(keep["attributes"]["summary"], "from kb-public")
        self.assertIn("kb-public-key", keep["attributes"])
        self.assertNotIn("kb-example-key", keep["attributes"])
        # relation_rules keys and values are scrubbed
        self.assertIn("kb-public-rule", kb["relation_rules"])
        self.assertNotIn("kb-example-rule", kb["relation_rules"])
        self.assertEqual(kb["relation_rules"]["supports"]["aliases"], ["kb-public-alias"])
        # v3 warnings for dropped slugs are removed
        self.assertEqual(kb["warnings"], ["invalid attributes in keep-note: must be a mapping"])
        # Stats recounted after filtering
        self.assertEqual(kb["stats"]["event_known"], 1)
        self.assertEqual(kb["stats"]["relations"], 1)
        self.assertEqual(filtered["stats"]["event_known"], 1)
        self.assertEqual(filtered["stats"]["relations"], 1)
        self.assertNotIn("relation_rules", filtered)

        self.assertEqual(
            check_export_bundle(
                filtered,
                exclude_tags=("private/draft",),
                scrub_terms={"kb-example": "kb-public"},
            ),
            [],
        )

    def test_dict_key_collision_after_scrub_raises(self) -> None:
        bundle = {
            "concepts": [
                {
                    "slug": "pub",
                    "tags": ["public"],
                    "links": [],
                    "attributes": {
                        "kb-example": 1,
                        "kb-public": 2,
                    },
                }
            ],
            "patents": [],
            "synonyms": {"groups": []},
            "stats": {"concepts": 1, "patents": 0, "total_notes": 1, "synonym_groups": 0},
        }
        with self.assertRaises(ValueError):
            filter_export_bundle(bundle, scrub_terms={"kb-example": "kb-public"})

    def test_check_catches_leaked_dict_key_and_nested_attributes_tag(self) -> None:
        bundle = {
            "concepts": [
                {
                    "slug": "pub",
                    "tags": ["public"],
                    "links": [],
                    "attributes": {
                        "kb-example-key": "ok",
                        "tags": ["private/draft"],
                    },
                }
            ],
            "patents": [],
            "synonyms": {"groups": []},
            "stats": {"concepts": 1, "patents": 0, "total_notes": 1, "synonym_groups": 0},
        }
        leftovers = check_export_bundle(
            bundle,
            exclude_tags=("private/draft",),
            scrub_terms={"kb-example": "kb-public"},
        )
        self.assertTrue(any("(key)" in m for m in leftovers))
        self.assertTrue(any("attributes.tags[0]" in m for m in leftovers))


if __name__ == "__main__":
    unittest.main()
