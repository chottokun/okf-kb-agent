"""Tests for deterministic offline ``okf export`` (no network)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from okf_kb_agent.wiki.cli import main as okf_main
from okf_kb_agent.wiki.export import export_bundle, export_kb
from okf_kb_agent.wiki.verify import snapshot_key_for_url


class TestOkfExport(unittest.TestCase):
    def _write_concept(
        self,
        kb: Path,
        slug: str,
        *,
        title: str,
        sources: list[str],
        body: str = "Body text.\n",
    ) -> None:
        cdir = kb / "concepts"
        cdir.mkdir(parents=True, exist_ok=True)
        src_lines = "\n".join(f'  - "{s}"' for s in sources)
        content = (
            "---\n"
            "type: Concept\n"
            f'title: "{title}"\n'
            'description: "desc"\n'
            f"tags: [{slug}]\n"
            "scope: taxonomy\n"
            "basis: external\n"
            "sources:\n"
            f"{src_lines}\n"
            'verified_at: "2026-11-14"\n'
            "---\n\n"
            f"# {title}\n\n"
            f"{body}"
        )
        (cdir / f"{slug}.md").write_text(content, encoding="utf-8")

    def test_index_order_and_arxiv_and_missing_cache_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb = root / "kb-research"
            self._write_concept(
                kb,
                "z-concept",
                title="First in Index",
                sources=[
                    "preprint:arXiv:2309.06180 issued=2023-09-12 retrieved=2026-11-14 via=arxiv",
                    "paper:10.9999/missing.doi issued=2024-05-01 retrieved=2026-11-14 via=crossref",
                ],
                body="See [Second](a-concept.md) and [Pat](../patents/EP123A1.md).\n",
            )
            self._write_concept(
                kb,
                "a-concept",
                title="Second in Index",
                sources=[
                    "preprint:arXiv:2309.06180 issued=2023-09-12 retrieved=2026-11-14 via=arxiv",
                    "web:https://example.org/paper.pdf retrieved=2026-11-14 via=web genre=paper",
                ],
            )
            self._write_concept(
                kb,
                "m-unlisted",
                title="Unlisted Concept",
                sources=["local-file:notes.txt retrieved=2026-11-14 via=local-file snapshot=local_1234"],
            )
            (kb / "concepts" / "index.md").write_text(
                "# concepts\n\n"
                "- [First in Index](z-concept.md)\n"
                "- [Second in Index](a-concept.md)\n",
                encoding="utf-8",
            )

            # Patent file
            pdir = kb / "patents"
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "EP123A1.md").write_text(
                "---\n"
                "type: Patent\n"
                'title: "Sample Patent"\n'
                "publication: EP123A1\n"
                "tags: [thermal]\n"
                "---\n\n# Sample Patent\n",
                encoding="utf-8",
            )

            # arXiv XML cache inside KB
            arxiv_dir = kb / "evidence" / "arxiv"
            arxiv_dir.mkdir(parents=True, exist_ok=True)
            (arxiv_dir / "2309.06180.xml").write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">\n'
                "  <entry>\n"
                "    <title>Efficient Memory Management with PagedAttention</title>\n"
                "    <published>2023-09-12T00:00:00Z</published>\n"
                "    <author><name>Woosuk Kwon</name></author>\n"
                "    <author><name>Zhuohan Li</name></author>\n"
                "  </entry>\n"
                "</feed>\n",
                encoding="utf-8",
            )

            # Web PDF snapshot metadata with genre=paper
            snap_key = snapshot_key_for_url("https://example.org/paper.pdf")
            snap_dir = kb / "evidence" / "snapshots"
            snap_dir.mkdir(parents=True, exist_ok=True)
            (snap_dir / f"{snap_key}.meta.json").write_text(
                json.dumps({
                    "url": "https://example.org/paper.pdf",
                    "title": "Web Hosted Paper PDF",
                    "extracted_publisher": "USENIX",
                    "extracted_issued": "2022-07-11",
                }),
                encoding="utf-8",
            )

            res = export_kb(kb, cache_dirs=[], format_version=2)
            # index.md appearance order, then unlisted alphabetically
            self.assertEqual(
                [c["slug"] for c in res["concepts"]],
                ["z-concept", "a-concept", "m-unlisted"],
            )
            self.assertEqual(res["stats"]["papers"], 3)
            self.assertEqual(res["stats"]["patents"], 1)

            papers_by_id = {p["id"]: p for p in res["papers"]}
            self.assertIn("arXiv:2309.06180", papers_by_id)
            p_arxiv = papers_by_id["arXiv:2309.06180"]
            self.assertTrue(p_arxiv["metadata_cached"])
            self.assertEqual(p_arxiv["title"], "Efficient Memory Management with PagedAttention")
            self.assertEqual(p_arxiv["authors"], ["Woosuk Kwon", "Zhuohan Li"])
            self.assertEqual(p_arxiv["year"], 2023)
            self.assertEqual(p_arxiv["related_concepts"], ["z-concept", "a-concept"])

            p_web = papers_by_id["https://example.org/paper.pdf"]
            self.assertTrue(p_web["metadata_cached"])
            self.assertEqual(p_web["title"], "Web Hosted Paper PDF")
            self.assertEqual(p_web["venue"], "USENIX")
            self.assertEqual(p_web["related_concepts"], ["a-concept"])

            p_missing = papers_by_id["10.9999/missing.doi"]
            self.assertFalse(p_missing["metadata_cached"])
            self.assertIsNone(p_missing["title"])
            self.assertEqual(p_missing["year"], 2024)
            self.assertEqual(p_missing["url"], "https://doi.org/10.9999/missing.doi")
            self.assertEqual(res["warnings"], ["missing local metadata cache for paper: 10.9999/missing.doi"])

            # Concept-side structured sources & bidirectional IDs
            c_first = res["concepts"][0]
            self.assertEqual(c_first["paper_ids"], ["arXiv:2309.06180", "10.9999/missing.doi"])
            self.assertEqual(c_first["patent_ids"], ["EP123A1"])
            self.assertEqual(c_first["sources"][0]["genre"], "paper")

            c_unlisted = res["concepts"][2]
            self.assertEqual(c_unlisted["sources"][0]["genre"], "other")

            # Format v1 omits papers & structured sources for backwards compatibility
            res_v1 = export_kb(kb, cache_dirs=[], format_version=1)
            self.assertNotIn("papers", res_v1)
            self.assertNotIn("sources", res_v1["concepts"][0])

    def test_crossref_external_cache_and_cli_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb1 = root / "kb-a"
            kb2 = root / "kb-b"
            self._write_concept(
                kb1,
                "c1",
                title="Concept 1",
                sources=["paper:10.1016/j.diamond.2014.04.007 via=crossref"],
            )
            self._write_concept(
                kb2,
                "c2",
                title="Concept 2",
                sources=["ops-record:log.md snapshot=s1"],
            )

            ext_cache = root / "ext_cache"
            cr_dir = ext_cache / "crossref"
            cr_dir.mkdir(parents=True, exist_ok=True)
            (cr_dir / "10.1016_j.diamond.2014.04.007.json").write_text(
                json.dumps({
                    "message": {
                        "title": ["Diamond Composite Thermal Properties"],
                        "author": [{"given": "Jane", "family": "Doe"}],
                        "container-title": ["Diamond and Related Materials"],
                        "published-print": {"date-parts": [[2014, 6, 1]]},
                        "URL": "https://doi.org/10.1016/j.diamond.2014.04.007",
                    }
                }),
                encoding="utf-8",
            )

            out_file = root / "bundle.json"
            rc = okf_main([
                "export",
                str(kb1),
                str(kb2),
                "--label",
                "KB A",
                "--label",
                "KB B",
                "--cache-dir",
                str(ext_cache),
                "--out",
                str(out_file),
            ])
            self.assertEqual(rc, 0)
            bundle = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(bundle["format_version"], 2)
            self.assertEqual([k["label"] for k in bundle["kbs"]], ["KB A", "KB B"])
            self.assertEqual(bundle["kbs"][0]["papers"][0]["title"], "Diamond Composite Thermal Properties")
            self.assertEqual(bundle["kbs"][0]["papers"][0]["authors"], ["Jane Doe"])
            self.assertEqual(bundle["kbs"][0]["papers"][0]["year"], 2014)
            self.assertEqual(bundle["warnings"], [])

            # Determinism check
            b1 = export_bundle([(kb1, "KB A")], cache_dirs=[ext_cache], generated_at="2026-11-14T15:00:00+09:00")
            b2 = export_bundle([(kb1, "KB A")], cache_dirs=[ext_cache], generated_at="2026-11-14T15:00:00+09:00")
            self.assertEqual(b1, b2)

    def test_cached_snapshot_without_title_emits_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb = Path(tmpdir) / "kb-snap"
            pdf_url = "https://www.usenix.org/system/files/osdi22-yu.pdf"
            self._write_concept(
                kb,
                "continuous-batching",
                title="Continuous Batching",
                sources=[f"web:{pdf_url} retrieved=2026-11-13 via=web genre=paper"],
            )
            snap_key = snapshot_key_for_url(pdf_url)
            snap_dir = kb / "evidence" / "snapshots"
            snap_dir.mkdir(parents=True, exist_ok=True)
            (snap_dir / f"{snap_key}.meta.json").write_text(
                json.dumps({"url": pdf_url, "final_url": pdf_url}),
                encoding="utf-8",
            )

            res = export_kb(kb, cache_dirs=[], format_version=2)
            self.assertEqual(res["stats"]["papers"], 1)
            paper = res["papers"][0]
            self.assertTrue(paper["metadata_cached"])
            self.assertIsNone(paper["title"])
            self.assertEqual(
                res["warnings"],
                [f"missing bibliographic title in local cache for paper: {pdf_url}"],
            )

    def test_mixed_format_kb_normalizes_and_dedups_paper_and_patent_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb = Path(tmpdir) / "kb-mixed"
            # Note 1: legacy string sources + patent link
            self._write_concept(
                kb,
                "legacy-note",
                title="Legacy Note",
                sources=[
                    "preprint:arXiv:2406.06484 via=arxiv",
                    "patent-biblio:EP9999999B1 via=epo-ops",
                ],
                body="# Legacy\n\nSee [EP9999999B1](../patents/EP9999999B1.md).\n",
            )
            # Note 2: v0.3 entry-form sources for the SAME preprint and SAME patent (biblio + claims) + link
            c2_dir = kb / "concepts"
            c2_dir.mkdir(parents=True, exist_ok=True)
            (c2_dir / "v03-note.md").write_text(
                "---\n"
                "type: Concept\n"
                "title: v0.3 Note\n"
                "sources:\n"
                "  - id: arxiv-2406.06484\n"
                "    resource: https://arxiv.org/abs/2406.06484\n"
                "    x-okfkb-kind: preprint\n"
                "    x-okfkb-via: arxiv\n"
                "  - id: patent-biblio-ep9999999b1\n"
                "    resource: https://patents.google.com/patent/EP9999999B1\n"
                "    x-okfkb-kind: patent-biblio\n"
                "    x-okfkb-via: epo-ops\n"
                "  - id: patent-claims-ep9999999b1\n"
                "    resource: https://patents.google.com/patent/EP9999999B1\n"
                "    x-okfkb-kind: patent-claims\n"
                "    x-okfkb-via: epo-ops\n"
                "---\n"
                "# v0.3\n\nSee [EP9999999B1](../patents/EP9999999B1.md).\n",
                encoding="utf-8",
            )

            res = export_kb(kb, cache_dirs=[], format_version=2)
            by_slug = {c["slug"]: c for c in res["concepts"]}

            self.assertEqual(by_slug["legacy-note"]["paper_ids"], ["arXiv:2406.06484"])
            self.assertEqual(by_slug["v03-note"]["paper_ids"], ["arXiv:2406.06484"])
            self.assertEqual(by_slug["legacy-note"]["patent_ids"], ["EP9999999B1"])
            self.assertEqual(by_slug["v03-note"]["patent_ids"], ["EP9999999B1"])

            # Viewer papers collection has one deduplicated entry in the legacy key space
            self.assertEqual(len(res["papers"]), 1)
            self.assertEqual(res["papers"][0]["id"], "arXiv:2406.06484")
            self.assertEqual(
                sorted(res["papers"][0]["related_concepts"]),
                ["legacy-note", "v03-note"],
            )

    def test_concept_patent_notes_counted_in_patents(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb = Path(tmpdir) / "kb-pat"
            cdir = kb / "concepts"
            cdir.mkdir(parents=True)
            (cdir / "patent-ep111a1.md").write_text(
                "---\ntype: Patent\ntitle: \"Concept Patent\"\n"
                "publication: EP111A1\ntags: [patent, ep]\n"
                "basis: external\nsources: []\n---\n\n# Concept Patent\n",
                encoding="utf-8",
            )
            self._write_concept(
                kb, "plain", title="Plain", sources=[],
                body="See [pat](patent-ep111a1.md).\n",
            )
            pdir = kb / "patents"
            pdir.mkdir()
            (pdir / "EP222A1.md").write_text(
                "---\ntype: Patent\ntitle: \"Dir Patent\"\n"
                "publication: EP222A1\ntags: [patent]\n---\n\n# Dir\n",
                encoding="utf-8",
            )
            res = export_kb(kb, cache_dirs=[], format_version=2)
            self.assertEqual(res["stats"]["concepts"], 2)
            self.assertEqual(res["stats"]["patents"], 2)
            # concept patent is not double-counted in total_notes
            self.assertEqual(res["stats"]["total_notes"], 3)
            by_slug = {e["slug"]: e for e in res["patents"]}
            self.assertEqual(by_slug["patent-ep111a1"]["publication"], "EP111A1")
            self.assertEqual(by_slug["patent-ep111a1"]["related_concepts"], ["plain"])
            res_pat = export_kb(kb, cache_dirs=[], format_version=2, scope="patents")
            self.assertEqual(res_pat["stats"]["patents"], 2)
            self.assertEqual(res_pat["stats"]["total_notes"], 2)

    def test_exports_all_sections_slug_collisions_and_v03_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb = Path(tmpdir) / "kb-sections"
            (kb / "concepts").mkdir(parents=True)
            (kb / "gotchas").mkdir(parents=True)
            (kb / "workflows").mkdir(parents=True)
            (kb / "synergistic").mkdir(parents=True)

            (kb / "concepts" / "shared.md").write_text(
                "---\n"
                "type: Concept\n"
                'title: "Concept Shared"\n'
                "basis: external\n"
                "sources: []\n"
                "generated:\n"
                "  by: agent/1\n"
                '  at: "2026-11-01"\n'
                "verified:\n"
                "  - by: human:reviewer\n"
                '    at: "2026-11-02"\n'
                'verified_at: "2026-11-02"\n'
                "---\n"
                "# Concept Shared\n\n"
                "See [gotcha](../gotchas/shared.md) and [wf](../workflows/run.md).\n",
                encoding="utf-8",
            )
            (kb / "gotchas" / "shared.md").write_text(
                "---\n"
                "type: Gotcha\n"
                'title: "Gotcha Shared"\n'
                "basis: model\n"
                "verified:\n"
                "  by: process:audit\n"
                '  at: "2026-11-03"\n'
                "---\n"
                "# Gotcha Shared\n",
                encoding="utf-8",
            )
            (kb / "workflows" / "run.md").write_text(
                "---\ntype: Workflow\ntitle: \"Run\"\nbasis: ops-record\n---\n# Run\n",
                encoding="utf-8",
            )
            (kb / "synergistic" / "combo.md").write_text(
                "---\ntype: Synergistic\ntitle: \"Combo\"\nbasis: model\n---\n# Combo\n",
                encoding="utf-8",
            )

            res = export_kb(kb, cache_dirs=[], format_version=2)
            self.assertEqual(res["stats"]["concepts"], 4)
            self.assertEqual(res["stats"]["total_notes"], 4)
            by_rel = {c["rel"]: c for c in res["concepts"]}
            self.assertEqual(
                sorted(by_rel),
                [
                    "concepts/shared.md",
                    "gotchas/shared.md",
                    "synergistic/combo.md",
                    "workflows/run.md",
                ],
            )
            c_shared = by_rel["concepts/shared.md"]
            self.assertEqual(c_shared["section"], "concepts")
            self.assertEqual(c_shared["generated"], {"by": "agent/1", "at": "2026-11-01"})
            self.assertEqual(c_shared["verified"], [{"by": "human:reviewer", "at": "2026-11-02"}])
            self.assertEqual(c_shared["verified_at"], "2026-11-02")
            self.assertEqual(c_shared["trust_tier"], "human-reviewed")
            # Cross-section link to same slug resolves by rel (not treated as self-link)
            self.assertEqual(c_shared["links"], ["shared", "run"])

            g_shared = by_rel["gotchas/shared.md"]
            self.assertEqual(g_shared["section"], "gotchas")
            self.assertIsNone(g_shared["generated"])
            self.assertEqual(g_shared["verified"], [{"by": "process:audit", "at": "2026-11-03"}])

    def test_examples_wiki_exports_all_sections(self) -> None:
        examples_wiki = Path(__file__).resolve().parents[1] / "examples" / "wiki"
        if not examples_wiki.is_dir():
            self.skipTest("examples/wiki not present")
        res = export_kb(examples_wiki, cache_dirs=[], format_version=2)
        self.assertEqual(res["stats"]["total_notes"], 36)
        sections = {c["section"] for c in res["concepts"]}
        self.assertTrue({"concepts", "gotchas", "synergistic", "workflows"}.issubset(sections))

    def test_paginated_index_order_is_respected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            cdir = kb / "concepts"
            cdir.mkdir(parents=True)
            for slug in ("alpha", "beta", "gamma", "delta"):
                (cdir / f"{slug}.md").write_text(
                    f'---\ntype: Concept\ntitle: "{slug.title()}"\nbasis: model\n---\n# {slug}\n',
                    encoding="utf-8",
                )
            (cdir / "index.md").write_text(
                "# concepts\n\n- [Delta](delta.md)\n\n[More](index-2.md)\n",
                encoding="utf-8",
            )
            (cdir / "index-2.md").write_text(
                "# concepts\n\n- [Gamma](gamma.md)\n- [Beta](beta.md)\n\n[More](index-10.md)\n",
                encoding="utf-8",
            )
            (cdir / "index-10.md").write_text(
                "# concepts\n\n- [Alpha](alpha.md)\n",
                encoding="utf-8",
            )
            res = export_kb(kb, cache_dirs=[], format_version=2)
            slugs = [c["slug"] for c in res["concepts"]]
            self.assertEqual(slugs, ["delta", "gamma", "beta", "alpha"])

    def test_format_v3_fields_rules_stats_and_v1_v2_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb = Path(tmpdir) / "kb-v3"
            cdir = kb / "concepts"
            cdir.mkdir(parents=True)
            (cdir / "alpha.md").write_text(
                "---\n"
                "type: Concept\n"
                'title: "Alpha"\n'
                'description: "First concept"\n'
                "tags: [sample]\n"
                "scope: taxonomy\n"
                "basis: model\n"
                'event_at: "2024-06"\n'
                "verified:\n"
                "  - by: human:reviewer\n"
                '    at: "2026-01-15"\n'
                "relations:\n"
                "  - rel: supports\n"
                "    target: concepts/beta.md\n"
                '    event_at: "2024-07-01"\n'
                "    tags: [ignored-in-v3]\n"
                "attributes:\n"
                "  category: baseline\n"
                "  nested:\n"
                "    count: 2\n"
                "    flags: [ok]\n"
                "---\n\n# Alpha\n",
                encoding="utf-8",
            )
            (cdir / "beta.md").write_text(
                "---\n"
                "type: Concept\n"
                'title: "Beta"\n'
                "tags: [sample]\n"
                "basis: model\n"
                "---\n\n# Beta\n",
                encoding="utf-8",
            )
            (kb / "okfkb-relations.yaml").write_text(
                "relations:\n"
                "  supports:\n"
                "    inverse: supported_by\n"
                "    aliases: [backs]\n"
                "  related_to:\n"
                "    symmetric: true\n"
                "  depends_on:\n"
                "    parent: supports\n"
                "    transitive: true\n",
                encoding="utf-8",
            )

            res_v3 = export_kb(kb, cache_dirs=[], format_version=3)
            by_slug = {c["slug"]: c for c in res_v3["concepts"]}
            alpha = by_slug["alpha"]
            beta = by_slug["beta"]

            self.assertEqual(alpha["event_at"], "2024-06")
            self.assertEqual(alpha["event_precision"], "month")
            self.assertEqual(alpha["recorded_at"], "2026-01-15T00:00:00.000000Z")
            self.assertEqual(
                alpha["relations"],
                [
                    {
                        "rel": "supports",
                        "target": "concepts/beta.md",
                        "target_slug": "beta",
                        "event_at": "2024-07-01",
                    }
                ],
            )
            self.assertNotIn("tags", alpha["relations"][0])
            self.assertEqual(
                alpha["attributes"],
                {"category": "baseline", "nested": {"count": 2, "flags": ["ok"]}},
            )
            self.assertEqual(alpha["extensions"], {})

            # Absent timestamps must be None, never the 1970 epoch sentinel
            self.assertIsNone(beta["event_at"])
            self.assertIsNone(beta["event_precision"])
            self.assertIsNone(beta["recorded_at"])
            self.assertEqual(beta["relations"], [])
            self.assertEqual(beta["attributes"], {})
            self.assertEqual(beta["extensions"], {})

            self.assertEqual(res_v3["stats"]["event_known"], 1)
            self.assertEqual(res_v3["stats"]["relations"], 1)
            self.assertIn("supports", res_v3["relation_rules"])
            self.assertEqual(res_v3["relation_rules"]["supports"]["inverse"], "supported_by")
            self.assertEqual(res_v3["relation_rules"]["supports"]["aliases"], ["backs"])
            self.assertFalse(res_v3["relation_rules"]["supports"]["disabled"])
            self.assertTrue(res_v3["relation_rules"]["related_to"]["symmetric"])
            self.assertTrue(res_v3["relation_rules"]["depends_on"]["transitive"])
            self.assertEqual(res_v3["relation_rules"]["depends_on"]["parent"], "supports")

            # v3 bundle keeps relation_rules under kbs[i] only (no top-level mirror)
            bundle_v3 = export_bundle(
                [(kb, "Sample V3")],
                cache_dirs=[],
                format_version=3,
                generated_at="2026-12-31T00:00:00+09:00",
            )
            self.assertEqual(bundle_v3["format_version"], 3)
            self.assertNotIn("relation_rules", bundle_v3)
            self.assertIn("supports", bundle_v3["kbs"][0]["relation_rules"])

            # v1 and v2 remain unchanged without v3 keys
            for ver in (1, 2):
                res_old = export_kb(kb, cache_dirs=[], format_version=ver)
                self.assertNotIn("relation_rules", res_old)
                self.assertNotIn("event_known", res_old["stats"])
                self.assertNotIn("relations", res_old["stats"])
                c0 = res_old["concepts"][0]
                for key in ("event_at", "event_precision", "recorded_at", "relations", "attributes", "extensions"):
                    self.assertNotIn(key, c0)

    def test_format_v3_invalid_fields_and_rules_diagnostics_warn(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            kb = Path(tmpdir) / "kb-v3-bad"
            cdir = kb / "concepts"
            cdir.mkdir(parents=True)
            (cdir / "bad.md").write_text(
                "---\n"
                "type: Concept\n"
                'title: "Bad"\n'
                "basis: model\n"
                'event_at: "not-a-date"\n'
                "relations:\n"
                "  - rel: ''\n"
                "    target: concepts/other.md\n"
                "  - rel: links_to\n"
                "    target: https://example.com/escape\n"
                "  - rel: links_to\n"
                "    target: ../outside.md\n"
                "  - rel: links_to\n"
                "    target: concepts/ok.md\n"
                '    event_at: "bad-rel-date"\n'
                "attributes: not-a-mapping\n"
                "---\n\n# Bad\n",
                encoding="utf-8",
            )
            (kb / "okfkb-relations.yaml").write_text(
                "relations:\n"
                "  child:\n"
                "    parent: missing_parent\n",
                encoding="utf-8",
            )

            res = export_kb(kb, cache_dirs=[], format_version=3)
            bad = res["concepts"][0]
            self.assertIsNone(bad["event_at"])
            self.assertIsNone(bad["event_precision"])
            self.assertIsNone(bad["recorded_at"])
            self.assertEqual(bad["attributes"], {})
            self.assertEqual(
                bad["relations"],
                [
                    {
                        "rel": "links_to",
                        "target": "concepts/ok.md",
                        "target_slug": "ok",
                        "event_at": None,
                    }
                ],
            )
            self.assertTrue(any("invalid event_at in bad:" in w for w in res["warnings"]))
            self.assertTrue(any("invalid relation in bad:" in w for w in res["warnings"]))
            self.assertTrue(any("invalid attributes in bad:" in w for w in res["warnings"]))
            self.assertTrue(any("[R1]" in w for w in res["warnings"]))
            self.assertTrue(res["relation_rules"]["child"]["disabled"])

    def test_format_v3_cli_and_absent_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kb = root / "kb-norules"
            self._write_concept(kb, "solo", title="Solo", sources=[])
            out_file = root / "v3.json"
            rc = okf_main([
                "export",
                str(kb),
                "--format-version",
                "3",
                "--cache-dir",
                str(root),
                "--out",
                str(out_file),
            ])
            self.assertEqual(rc, 0)
            data = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(data["format_version"], 3)
            self.assertNotIn("relation_rules", data)
            self.assertEqual(data["kbs"][0]["relation_rules"], {})
            self.assertEqual(data["stats"]["event_known"], 0)
            self.assertEqual(data["stats"]["relations"], 0)


if __name__ == "__main__":
    unittest.main()
