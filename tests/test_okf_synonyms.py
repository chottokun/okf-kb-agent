"""Tests for bounded synonym expansion and retrieval evaluation."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from okf_kb_agent.wiki.search import LocalSearchBackend, pattern_for
from okf_kb_agent.wiki.synonyms import (
    ExpandedSearchBackend,
    SynonymIndex,
    classify_tag_provenance,
    classify_tag_tier,
    evaluate_synonyms,
    extract_concept_synonym_groups,
    inventory_wiki_tags,
    load_eval_queries,
    pattern_reason,
    sync_synonyms,
)


def write(root: Path, rel: str, meta: str, body: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{meta}---\n{body}", encoding="utf-8")
    return path


class SynonymTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        write(self.root, "a.md", "type: Note\ntitle: Glass note\n",
              "# Glass note\nMetallic glass cools rapidly.\n")
        self.index = SynonymIndex.from_data([
            ["amorphous alloy", "metallic glass", "アモルファス合金"],
            ["claim", "クレーム"],
        ])

    def test_validation_and_expansion_are_bounded(self):
        self.assertEqual(self.index.expand_query("metallic glass film")[0],
                         "metallic glass film")
        variants = self.index.expand_query("metallic glass film")
        self.assertIn("amorphous alloy film", variants)
        self.assertIn("アモルファス合金 film", variants)
        many = self.index.expand_query("metallic glass claim", max_variants=3)
        self.assertLessEqual(len(many), 3)
        with self.assertRaises(ValueError):
            SynonymIndex.from_data([["one"]])
        with self.assertRaises(ValueError):
            SynonymIndex.from_data([["same", "same"]])
        with self.assertRaises(ValueError):
            SynonymIndex.from_data([["a", "b"], ["A", "c"]])
        with self.assertRaises(ValueError):
            self.index.expand_query("x", max_variants=0)
        boundary = SynonymIndex.from_data([["art", "芸術"]])
        self.assertEqual(boundary.expand_query("part"), ["part"])
        self.assertEqual(boundary.expand_query("art"), ["art", "芸術"])

    def test_expanded_backend_recovers_synonym_query(self):
        backend = LocalSearchBackend(self.root)
        self.assertEqual(backend.search("amorphous alloy"), [])
        expanded = ExpandedSearchBackend(backend, self.index)
        hits = expanded.search("amorphous alloy")
        self.assertEqual([hit.node for hit in hits], ["a.md"])
        self.assertEqual(expanded.search_keywords("amorphous alloy", top_k=1),
                         ["a.md"])

    def test_evaluate_measures_failure_and_recommends_pattern_c(self):
        backend = LocalSearchBackend(self.root)
        queries = [
            {"id": "syn-1", "query": "amorphous alloy",
             "expected": ["a.md"]},
            {"id": "syn-2", "query": "クレーム",
             "expected": ["missing.md"]},
        ]
        result = evaluate_synonyms(
            self.root, backend, SynonymIndex.from_data([[
                "amorphous alloy", "metallic glass"]]),
            queries=queries, limit=3)
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["baseline_failures"], 2)
        self.assertEqual(result["failures"], 1)
        self.assertAlmostEqual(result["failure_rate"], 0.5)
        self.assertEqual(result["recommended_pattern"], "C")
        self.assertIn("15%", result["pattern_reason"])
        self.assertEqual(result["rows"][0]["baseline_ok"], False)

    def test_query_file_loading_and_pattern_threshold(self):
        path = self.root / "eval_queries.json"
        path.write_text(json.dumps({"queries": [
            {"query": "metallic glass", "expected": ["./a.md"]},
        ]}), encoding="utf-8")
        queries = load_eval_queries(path)
        self.assertEqual(queries[0]["expected"], ["a.md"])
        self.assertEqual(pattern_for(10, 0.15), "A")
        self.assertEqual(pattern_for(10, 0.16), "C")
        self.assertEqual(pattern_for(2001, 0.0), "C")
        with self.assertRaises(ValueError):
            pattern_for(10, 1.1)
        self.assertIn("above 500", pattern_reason(600, 0.01))
        path.write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_eval_queries(path)


class SynonymSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_extracts_concept_groups_and_filters_generic_and_unowned_shared_tags(self):
        # Concept 1: AlN (has unique aliases + generic tags + shared tag '放熱基板')
        write(
            self.root,
            "concepts/aluminum-nitride.md",
            "type: Concept\n"
            "title: '窒化アルミニウム（AlN）高熱伝導セラミックス'\n"
            "tags: [AlN, aluminum-nitride, 窒化アルミニウム, セラミックス, 放熱基板, thermal-conductivity, semiconductor]\n",
            "# AlN\n",
        )
        # Concept 2: SiC (owns 'SiC' via title, shares '放熱基板' and 'パワー半導体')
        write(
            self.root,
            "concepts/silicon-carbide.md",
            "type: Concept\n"
            "title: '炭化ケイ素（SiC）と高熱伝導 SiC 材料'\n"
            "tags: [SiC, silicon-carbide, 炭化ケイ素, パワー半導体, 放熱基板, thermal-conductivity]\n",
            "# SiC\n",
        )
        # Concept 3: Silver sintering (references 'SiC' as context tag, should NOT steal 'SiC')
        write(
            self.root,
            "concepts/silver-sintering.md",
            "type: Concept\n"
            "title: '焼結銀（Silver Sintering）ダイアタッチ'\n"
            "tags: [silver-sintering, 焼結銀, ダイアタッチ, パワー半導体, SiC]\n",
            "# Silver Sintering\n",
        )
        # Concept 4: Overview note with only generic tags -> < 2 terms -> skipped
        write(
            self.root,
            "concepts/semiconductor-thermal-materials.md",
            "type: Concept\n"
            "title: '半導体向け高熱伝導材料（分野概観）'\n"
            "tags: [semiconductor, thermal, thermal-conductivity, 高熱伝導, 放熱, 半導体, overview, taxonomy]\n",
            "# Overview\n",
        )
        # Non-concept nodes (Patent, Summary) must be ignored
        write(
            self.root,
            "patents/EP1.md",
            "type: Patent\ntitle: 'Pat'\ntags: [epo, patent, AlN, SiC]\n",
            "# Pat\n",
        )
        write(
            self.root,
            "SUMMARY.md",
            "type: Summary\ntitle: 'Summary'\ntags: [summary, AlN, SiC, semiconductor]\n",
            "# Summary\n",
        )

        groups = extract_concept_synonym_groups(
            self.root, exclude_tags=["セラミックス", "放熱基板", "thermal-conductivity", "semiconductor", "パワー半導体", "ダイアタッチ", "thermal", "高熱伝導", "放熱", "半導体", "overview", "taxonomy", "grease", "pad"])
        self.assertEqual(
            groups,
            [
                ["aluminum-nitride", "AlN", "窒化アルミニウム"],
                ["silicon-carbide", "SiC", "炭化ケイ素"],
                ["silver-sintering", "焼結銀"],
            ],
        )
        # Validate compatibility with SynonymIndex
        idx = SynonymIndex.from_data(groups)
        self.assertEqual(len(idx.groups), 3)

    def test_canonical_owner_resolution_for_slug_initials_and_prefixes(self):
        write(
            self.root,
            "concepts/thermal-interface-materials.md",
            "type: Concept\n"
            "title: '熱界面材料（TIM / Thermal Interface Material）'\n"
            "tags: [TIM, thermal-interface-material, 熱界面材料, 放熱, semiconductor, grease, pad, phase-change]\n",
        )
        write(
            self.root,
            "concepts/phase-change-tim.md",
            "type: Concept\n"
            "title: '相変化 TIM（Phase-Change Thermal Interface Material）'\n"
            "tags: [phase-change, PCM, TIM, thermal-interface-material, 相変化, 熱界面材料, semiconductor, thermal]\n",
        )
        groups = extract_concept_synonym_groups(
            self.root, exclude_tags=["セラミックス", "放熱基板", "thermal-conductivity", "semiconductor", "パワー半導体", "ダイアタッチ", "thermal", "高熱伝導", "放熱", "半導体", "overview", "taxonomy", "grease", "pad"])
        self.assertEqual(
            groups,
            [
                ["phase-change-tim", "phase-change", "PCM", "相変化"],
                ["thermal-interface-materials", "TIM", "thermal-interface-material", "熱界面材料"],
            ],
        )

    def test_sync_synonyms_is_deterministic_and_idempotent(self):
        write(
            self.root,
            "concepts/loop-heat-pipe.md",
            "type: Concept\n"
            "title: 'ループヒートパイプ（Loop Heat Pipe）'\n"
            "tags: [loop-heat-pipe, ループヒートパイプ, two-phase, lhp, capillary-wick, thermal, cooling, semiconductor, server, aerospace]\n",
        )
        first = sync_synonyms(self.root, exclude_tags=["two-phase", "capillary-wick", "thermal", "cooling", "semiconductor", "server", "aerospace"])
        self.assertTrue(first["written"])
        self.assertFalse(first["stale"])
        syn_path = self.root / "synonyms.json"
        self.assertTrue(syn_path.exists())
        raw_first = syn_path.read_bytes()

        # Check JSON key order and trailing newline
        text = raw_first.decode("utf-8")
        self.assertTrue(text.endswith("\n"))
        data = json.loads(text)
        self.assertEqual(list(data.keys()), ["groups", "generated_groups", "manual_groups", "exclude_tags"])
        self.assertEqual(data["generated_groups"], [["loop-heat-pipe", "ループヒートパイプ", "lhp"]])
        self.assertEqual(data["manual_groups"], [])
        self.assertEqual(data["groups"], [["loop-heat-pipe", "ループヒートパイプ", "lhp"]])

        # Second sync must be a no-op with identical bytes
        second = sync_synonyms(self.root)
        self.assertFalse(second["written"])
        self.assertFalse(second["stale"])
        self.assertEqual(syn_path.read_bytes(), raw_first)

        # Check mode reports stale=False
        check_res = sync_synonyms(self.root, check=True)
        self.assertFalse(check_res["written"])
        self.assertFalse(check_res["stale"])

    def test_migrates_legacy_handwritten_list_to_manual_groups(self):
        syn_path = self.root / "synonyms.json"
        syn_path.write_text(
            json.dumps([["claim", "クレーム"], ["amorphous alloy", "metallic glass"]]),
            encoding="utf-8",
        )
        write(
            self.root,
            "concepts/heat-pipe.md",
            "type: Concept\ntitle: 'ヒートパイプ'\ntags: [heat-pipe, ヒートパイプ, thermal]\n",
        )

        res = sync_synonyms(self.root, exclude_tags=["thermal"])
        self.assertTrue(res["written"])
        data = json.loads(syn_path.read_text(encoding="utf-8"))
        self.assertEqual(
            data["manual_groups"],
            [["claim", "クレーム"], ["amorphous alloy", "metallic glass"]],
        )
        self.assertEqual(
            data["generated_groups"],
            [["heat-pipe", "ヒートパイプ"]],
        )
        self.assertEqual(
            data["groups"],
            [
                ["claim", "クレーム"],
                ["amorphous alloy", "metallic glass"],
                ["heat-pipe", "ヒートパイプ"],
            ],
        )
        # SynonymIndex.from_path loads the merged groups seamlessly
        idx = SynonymIndex.from_path(syn_path)
        self.assertEqual(len(idx.groups), 3)

    def test_preserves_manual_groups_and_removes_deleted_concept_tags_on_resync(self):
        write(
            self.root,
            "concepts/alsic.md",
            "type: Concept\ntitle: 'AlSiC'\ntags: [AlSiC, aluminum-silicon-carbide, old-tag]\n",
        )
        sync_synonyms(self.root)
        syn_path = self.root / "synonyms.json"
        data = json.loads(syn_path.read_text(encoding="utf-8"))
        # User adds a manual group and a custom alias to AlSiC
        data["manual_groups"] = [
            ["custom-term", "カスタム用語"],
            ["AlSiC", "アルシック"],
        ]
        syn_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # Concept note removes 'old-tag' and adds 'アルミニウム炭化ケイ素複合材'
        write(
            self.root,
            "concepts/alsic.md",
            "type: Concept\ntitle: 'AlSiC'\ntags: [AlSiC, aluminum-silicon-carbide, アルミニウム炭化ケイ素複合材]\n",
        )
        sync_synonyms(self.root)
        updated = json.loads(syn_path.read_text(encoding="utf-8"))
        # 'old-tag' is gone from generated_groups and groups
        self.assertEqual(
            updated["generated_groups"],
            [["AlSiC", "aluminum-silicon-carbide", "アルミニウム炭化ケイ素複合材"]],
        )
        self.assertEqual(
            updated["manual_groups"],
            [["custom-term", "カスタム用語"], ["AlSiC", "アルシック"]],
        )
        # Overlapping manual group ["AlSiC", "アルシック"] absorbed unseen generated terms
        self.assertEqual(
            updated["groups"],
            [
                ["custom-term", "カスタム用語"],
                ["AlSiC", "アルシック", "aluminum-silicon-carbide", "アルミニウム炭化ケイ素複合材"],
            ],
        )
        # Validated by SynonymIndex
        idx = SynonymIndex.from_path(syn_path)
        self.assertIn("アルシック", idx.expand_query("AlSiC"))
        self.assertIn("アルミニウム炭化ケイ素複合材", idx.expand_query("AlSiC"))

    def test_sync_synonyms_preserves_tier_a_tags(self):
        write(
            self.root,
            "concepts/alsic.md",
            "type: Concept\ntitle: 'AlSiC'\ntags: [AlSiC, aluminum-silicon-carbide]\n",
        )
        sync_synonyms(self.root)
        syn_path = self.root / "synonyms.json"
        data = json.loads(syn_path.read_text(encoding="utf-8"))
        data["tier_a_tags"] = ["custom-tier-a", "alsic"]
        syn_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        sync_synonyms(self.root)
        updated = json.loads(syn_path.read_text(encoding="utf-8"))
        self.assertIn("tier_a_tags", updated)
        self.assertEqual(updated["tier_a_tags"], ["custom-tier-a", "alsic"])

    def test_sync_synonyms_preserves_kb_exclude_tags(self):
        write(
            self.root,
            "concepts/spray-cooling.md",
            "type: Concept\ntitle: 'Spray Cooling'\ntags: [spray-cooling, cooling]\n",
        )
        (self.root / "synonyms.json").write_text(
            json.dumps({"exclude_tags": ["cooling"]}), encoding="utf-8")
        sync_synonyms(self.root)
        payload = json.loads(
            (self.root / "synonyms.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["exclude_tags"], ["cooling"])
        flat = [t for group in payload["generated_groups"] for t in group]
        self.assertNotIn("cooling", flat)
        # Explicit exclude_tags are persisted into the KB configuration.
        sync_synonyms(self.root, exclude_tags=["thermal"])
        payload = json.loads(
            (self.root / "synonyms.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["exclude_tags"], ["cooling", "thermal"])

    def test_classify_tag_tier(self):
        # Excluded tags -> None
        # Structural tags are excluded by default; domain tags are not.
        self.assertIsNone(classify_tag_tier("patent"))
        self.assertIsNone(classify_tag_tier("workflow"))
        self.assertEqual(classify_tag_tier("cooling"), "Tier B")
        self.assertIsNone(
            classify_tag_tier("cooling", exclude_tags=["cooling"]))

        # Concept slug match -> Tier A
        self.assertEqual(
            classify_tag_tier("spray-cooling", concept_slug="spray-cooling"),
            "Tier A",
        )

        # tier_a_list match -> Tier A
        self.assertEqual(
            classify_tag_tier("direct-bond-copper", tier_a_list=["direct-bond-copper", "dbc"]),
            "Tier A",
        )

        # manual_groups match -> Tier A
        self.assertEqual(
            classify_tag_tier("al-sic", manual_groups=[["AlSiC", "al-sic"]]),
            "Tier A",
        )

        # Descriptive tag not matching any Tier A rule or exclude -> Tier B
        self.assertEqual(
            classify_tag_tier("dielectric-fluid", concept_slug="spray-cooling"),
            "Tier B",
        )

    def test_inventory_wiki_tags(self):
        write(
            self.root,
            "concepts/spray-cooling.md",
            "type: Concept\ntitle: 'Spray Cooling'\ntags: [spray-cooling, cooling, dielectric-fluid]\n",
        )
        write(
            self.root,
            "concepts/alsic.md",
            "type: Concept\ntitle: 'AlSiC'\ntags: [alsic, thermal, mmc]\n",
        )
        # index.md should be ignored
        write(
            self.root,
            "concepts/index.md",
            "type: Index\ntitle: 'Index'\ntags: [index-tag]\n",
        )

        # Domain exclude tags are KB-local configuration in synonyms.json.
        (self.root / "synonyms.json").write_text(
            json.dumps({"exclude_tags": ["cooling", "thermal", "mmc"]}),
            encoding="utf-8")
        inv = inventory_wiki_tags(self.root)
        self.assertEqual(inv["total_concepts"], 2)
        # Tags: spray-cooling, cooling, dielectric-fluid, alsic, thermal, mmc (cooling, thermal, mmc excluded via KB config)
        self.assertIn("spray-cooling", inv["tags_by_tier"]["Tier A"])
        self.assertIn("alsic", inv["tags_by_tier"]["Tier A"])
        self.assertIn("dielectric-fluid", inv["tags_by_tier"]["Tier B"])
        self.assertIn("cooling", inv["tags_by_tier"]["Tier 外"])
        self.assertEqual(inv["tier_counts"]["Tier B"], 1)
        self.assertEqual(inv["tag_frequencies"]["dielectric-fluid"], 1)

    def test_exclude_tags_additive_union_preserves_defaults(self):
        """exclude_tags adds to DEFAULT_EXCLUDE_TAGS without replacing them."""
        # 'workflow' is a structural default, 'custom-exclude' is custom
        self.assertIsNone(classify_tag_tier("workflow", exclude_tags=["custom-exclude"]))
        self.assertIsNone(classify_tag_tier("custom-exclude", exclude_tags=["custom-exclude"]))
        self.assertEqual(
            classify_tag_provenance("workflow", exclude_tags=["custom-exclude"]),
            "excluded",
        )
        self.assertEqual(
            classify_tag_provenance("custom-exclude", exclude_tags=["custom-exclude"]),
            "excluded",
        )

    def test_classify_tag_provenance_rules_and_normalization(self):
        """Verify 6 provenance values, deterministic precedence, and hyphen/space normalization."""
        # 1. excluded (structural default, or KB-configured domain tag)
        self.assertEqual(classify_tag_provenance("workflow"), "excluded")
        self.assertEqual(
            classify_tag_provenance(
                "liquid-cooling", exclude_tags=["liquid-cooling"]),
            "excluded")
        self.assertEqual(
            classify_tag_provenance(
                "liquid cooling", exclude_tags=["liquid-cooling"]),
            "excluded")

        # 2. concept_slug
        self.assertEqual(
            classify_tag_provenance("spray-cooling", concept_slug="spray-cooling"),
            "concept_slug",
        )
        self.assertEqual(
            classify_tag_provenance("spray cooling", concept_slug="spray-cooling"),
            "concept_slug",
        )

        # 3. concept_slug_other
        self.assertEqual(
            classify_tag_provenance(
                "graphite-sheet",
                concept_slug="graphene-film",
                all_concept_slugs=["graphene-film", "graphite-sheet"],
            ),
            "concept_slug_other",
        )
        self.assertEqual(
            classify_tag_provenance(
                "graphite sheet",
                concept_slug="graphene-film",
                all_concept_slugs=["graphene-film", "graphite-sheet"],
            ),
            "concept_slug_other",
        )

        # 4. tier_a_tags
        self.assertEqual(
            classify_tag_provenance(
                "direct-bond-copper",
                concept_slug="other",
                tier_a_list=["direct-bond-copper"],
            ),
            "tier_a_tags",
        )
        self.assertEqual(
            classify_tag_provenance(
                "direct bond copper",
                concept_slug="other",
                tier_a_list=["direct-bond-copper"],
            ),
            "tier_a_tags",
        )

        # 5. manual_group
        self.assertEqual(
            classify_tag_provenance(
                "al-sic",
                concept_slug="other",
                manual_groups=[["AlSiC", "al-sic"]],
            ),
            "manual_group",
        )
        self.assertEqual(
            classify_tag_provenance(
                "al sic",
                concept_slug="other",
                manual_groups=[["AlSiC", "al-sic"]],
            ),
            "manual_group",
        )

        # 6. free
        self.assertEqual(
            classify_tag_provenance("dielectric-fluid", concept_slug="spray-cooling"),
            "free",
        )

        # Precedence: excluded > concept_slug > concept_slug_other > tier_a_tags > manual_group > free
        # e.g., 'workflow' even if matching concept_slug is excluded
        self.assertEqual(
            classify_tag_provenance("workflow", concept_slug="workflow"),
            "excluded",
        )

    def test_inventory_wiki_tags_disjoint_tiers_and_provenance_keys(self):
        """Seed 3: Tier A and Tier B do not overlap, and output keys include provenance labels."""
        write(
            self.root,
            "concepts/graphite-sheet.md",
            "type: Concept\ntitle: 'Graphite Sheet'\ntags: [graphite-sheet]\n",
        )
        write(
            self.root,
            "concepts/graphene-film.md",
            "type: Concept\ntitle: 'Graphene Film'\ntags: [graphene-film, graphite-sheet, free-tag]\n",
        )

        inv = inventory_wiki_tags(self.root)
        tier_a_set = set(inv["tags_by_tier"]["Tier A"])
        tier_b_set = set(inv["tags_by_tier"]["Tier B"])
        # Tier A and Tier B must be disjoint
        self.assertTrue(
            tier_a_set.isdisjoint(tier_b_set),
            f"Overlap found between Tier A and Tier B: {tier_a_set & tier_b_set}",
        )
        # graphite-sheet is in Tier A (concept_slug for graphite-sheet.md, concept_slug_other for graphene-film.md)
        self.assertIn("graphite-sheet", tier_a_set)
        self.assertNotIn("graphite-sheet", tier_b_set)

        # Output keys must include provenance labels
        self.assertIn("tags_by_provenance", inv)
        self.assertIn("provenance_counts", inv)
        self.assertIn("concept_slug", inv["tags_by_provenance"])
        self.assertIn("concept_slug_other", inv["tags_by_provenance"])
        self.assertIn("free", inv["tags_by_provenance"])
        self.assertIn("excluded", inv["tags_by_provenance"])
        self.assertIn("graphite-sheet", inv["tags_by_provenance"]["concept_slug_other"])


class GuardrailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_four_way_decisions(self):
        from okf_kb_agent.wiki.synonyms import (
            SymbolProfile,
            check_synonym_guardrail,
        )

        # ALLOW_MERGE: general terms with empty chemical_symbols
        self.assertEqual(
            check_synonym_guardrail(SymbolProfile(), SymbolProfile()).decision,
            "ALLOW_MERGE",
        )
        # ALLOW_MERGE: matching compositions and same polarity
        nb_a = SymbolProfile(chemical_symbols=frozenset({"Fe", "Si", "B", "Nb", "Cu"}))
        nb_b = SymbolProfile(chemical_symbols=frozenset({"Fe", "Si", "B", "Nb", "Cu"}))
        self.assertEqual(check_synonym_guardrail(nb_a, nb_b).decision, "ALLOW_MERGE")

        # SPLIT_SIBLING: Fe-Si-B-Nb-Cu vs Fe-Si-B-P-Cu
        p_cu = SymbolProfile(chemical_symbols=frozenset({"Fe", "Si", "B", "P", "Cu"}))
        res_sib = check_synonym_guardrail(nb_a, p_cu)
        self.assertEqual(res_sib.decision, "SPLIT_SIBLING")
        self.assertEqual(res_sib.details["src_only"], ["Nb"])
        self.assertEqual(res_sib.details["dst_only"], ["P"])

        # SPLIT_CHILD: Fe-Si-B (parent) vs Fe-Si-B-Nb-Cu (child)
        parent = SymbolProfile(chemical_symbols=frozenset({"Fe", "Si", "B"}))
        res_child = check_synonym_guardrail(parent, nb_a)
        self.assertEqual(res_child.decision, "SPLIT_CHILD")
        self.assertEqual(res_child.details["parent_side"], "src")
        self.assertEqual(res_child.details["extra_elements"], ["Cu", "Nb"])

        # Decoupled is_negated vs excluded_elements: Co-free vs unconstrained same system -> SPLIT_CHILD, NOT BLOCK_CONFLICT
        co_free = SymbolProfile(
            chemical_symbols=frozenset({"Fe", "Si", "B", "Nb", "Cu"}),
            excluded_elements=frozenset({"Co"}),
            is_negated=False,
        )
        res_excl_child = check_synonym_guardrail(nb_a, co_free)
        self.assertEqual(res_excl_child.decision, "SPLIT_CHILD")
        self.assertEqual(res_excl_child.details["extra_excluded"], ["Co"])

        # Distinct excluded elements -> SPLIT_SIBLING
        nb_free = SymbolProfile(
            chemical_symbols=frozenset({"Fe", "Si", "B"}),
            excluded_elements=frozenset({"Nb"}),
        )
        co_free_base = SymbolProfile(
            chemical_symbols=frozenset({"Fe", "Si", "B"}),
            excluded_elements=frozenset({"Co"}),
        )
        self.assertEqual(
            check_synonym_guardrail(co_free_base, nb_free).decision,
            "SPLIT_SIBLING",
        )

        # BLOCK_CONFLICT: excluded_elements=["Co"] vs chemical_symbols containing "Co"
        with_co = SymbolProfile(chemical_symbols=frozenset({"Fe", "Co", "B"}))
        res_block = check_synonym_guardrail(co_free, with_co)
        self.assertEqual(res_block.decision, "BLOCK_CONFLICT")
        self.assertEqual(res_block.details["conflict_elements"], ["Co"])

        # BLOCK_CONFLICT: process polarity mismatch (field-free vs field-annealed)
        field_free = SymbolProfile(is_negated=True, negated_conditions=frozenset({"無磁場"}))
        field_on = SymbolProfile(is_negated=False)
        res_pol = check_synonym_guardrail(field_free, field_on)
        self.assertEqual(res_pol.decision, "BLOCK_CONFLICT")

    def test_fallback_extraction_and_false_positive_rejection(self):
        from okf_kb_agent.wiki.domain_config import load_builtin_chemical_vocab
        from okf_kb_agent.wiki.synonyms import (
            SymbolProfile,
            check_synonym_guardrail,
            extract_symbol_profile,
            extract_symbol_profile_from_term,
        )

        # Without vocab, text fallback extraction stays completely disabled
        self.assertEqual(
            extract_symbol_profile(
                None,
                title="Coフリー Fe-Si-B-Nb-Cu ナノ結晶軟磁性合金",
                body="無磁場熱処理",
            ),
            SymbolProfile(),
        )
        self.assertEqual(
            extract_symbol_profile_from_term("fe-si-b-nb-cu"),
            SymbolProfile(),
        )

        vocab = load_builtin_chemical_vocab("chemical-composition")

        # General Japanese terms stay empty even with vocab
        self.assertEqual(
            extract_symbol_profile_from_term("非晶質薄帯", vocab=vocab).chemical_symbols,
            frozenset(),
        )
        self.assertEqual(
            extract_symbol_profile_from_term("アモルファスリボン", vocab=vocab).chemical_symbols,
            frozenset(),
        )

        # Formula + JP/EN exclusion extraction (and is_negated remains False!)
        prof = extract_symbol_profile(
            None,
            title="Coフリー Fe-Si-B-Nb-Cu ナノ結晶軟磁性合金",
            body="参照: EP9999999B1 https://example.com/Co-Fe `In-As-No`\n```\nAl-Ti-V\n```\n",
            vocab=vocab,
        )
        self.assertEqual(prof.chemical_symbols, frozenset({"Fe", "Si", "B", "Nb", "Cu"}))
        self.assertEqual(prof.excluded_elements, frozenset({"Co"}))
        self.assertFalse(prof.is_negated)

        # False-positive rejection on English tokens / acronyms / patent IDs
        clean = extract_symbol_profile(
            None,
            title="In As No He OKF KV anti-pitfall co-op EP9999999B1 US1234567A",
            body="This note has no alloy formulas.",
            vocab=vocab,
        )
        self.assertEqual(clean.chemical_symbols, frozenset())
        self.assertEqual(clean.excluded_elements, frozenset())
        self.assertFalse(clean.is_negated)

        # Lowercase slug composition chain
        slug_nb = extract_symbol_profile_from_term("fe-si-b-nb-cu", vocab=vocab)
        slug_p = extract_symbol_profile_from_term("fe-si-b-p-cu", vocab=vocab)
        self.assertEqual(
            check_synonym_guardrail(slug_nb, slug_p).decision,
            "SPLIT_SIBLING",
        )

        # Process negation polarity
        neg = extract_symbol_profile(None, title="無磁場熱処理 Fe-Si-B", vocab=vocab)
        pos = extract_symbol_profile(None, title="磁場中熱処理 Fe-Si-B", vocab=vocab)
        self.assertTrue(neg.is_negated)
        self.assertFalse(pos.is_negated)
        self.assertEqual(check_synonym_guardrail(neg, pos).decision, "BLOCK_CONFLICT")

    def test_sync_synonyms_blocks_incompatible_alloy_merge(self):
        from okf_kb_agent.wiki.domain_config import load_builtin_chemical_vocab
        from okf_kb_agent.wiki.synonyms import check_synonym_group_guardrail

        # Manual group already holds Fe-Si-B-Nb-Cu and shared alias
        (self.root / "synonyms.json").write_text(
            json.dumps({
                "manual_groups": [["Fe-Si-B-Nb-Cu", "nanocrystalline-core"]],
                "generated_groups": [],
            }),
            encoding="utf-8",
        )
        write(
            self.root,
            "concepts/fe-si-b-p-cu.md",
            (
                "type: Concept\n"
                "title: Fe-Si-B-P-Cu alloy\n"
                "tags: [Fe-Si-B-P-Cu, nanocrystalline-core, FeSiBPCu]\n"
                "x-okfkb-domain:\n"
                "  chemical_symbols: [Fe, Si, B, P, Cu]\n"
            ),
            "# Fe-Si-B-P-Cu\n",
        )

        # Without okfkb-domain.yaml, the chemical guardrail aspect is inactive
        sync_synonyms(self.root)
        data_off = json.loads((self.root / "synonyms.json").read_text(encoding="utf-8"))
        nb_group_off = next(g for g in data_off["groups"] if "Fe-Si-B-Nb-Cu" in g)
        self.assertIn("Fe-Si-B-P-Cu", nb_group_off)

        # Enable chemical_composition with preset vocabulary
        (self.root / "okfkb-domain.yaml").write_text(
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    preset: chemical-composition\n"
            ),
            encoding="utf-8",
        )
        sync_synonyms(self.root)
        data = json.loads((self.root / "synonyms.json").read_text(encoding="utf-8"))
        # Merged group containing Fe-Si-B-Nb-Cu MUST NOT absorb Fe-Si-B-P-Cu
        nb_group = next(g for g in data["groups"] if "Fe-Si-B-Nb-Cu" in g)
        self.assertNotIn("Fe-Si-B-P-Cu", nb_group)
        self.assertNotIn("fe-si-b-p-cu", nb_group)

        # Explicit-frontmatter-only mode (fallback_extraction: false) still blocks
        # when both concepts declare x-okfkb-domain.
        (self.root / "okfkb-domain.yaml").write_text(
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    fallback_extraction: false\n"
            ),
            encoding="utf-8",
        )
        write(
            self.root,
            "concepts/fe-si-b-nb-cu.md",
            (
                "type: Concept\n"
                "title: Fe-Si-B-Nb-Cu alloy\n"
                "tags: [Fe-Si-B-Nb-Cu, nanocrystalline-core]\n"
                "x-okfkb-domain:\n"
                "  chemical_symbols: [Fe, Si, B, Nb, Cu]\n"
            ),
            "# Fe-Si-B-Nb-Cu\n",
        )
        sync_synonyms(self.root)
        data_explicit = json.loads((self.root / "synonyms.json").read_text(encoding="utf-8"))
        nb_group_exp = next(g for g in data_explicit["groups"] if "Fe-Si-B-Nb-Cu" in g)
        self.assertNotIn("Fe-Si-B-P-Cu", nb_group_exp)

        vocab = load_builtin_chemical_vocab("chemical-composition")
        findings = check_synonym_group_guardrail(
            ["Fe-Si-B-Nb-Cu", "Fe-Si-B-P-Cu"], vocab=vocab
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["decision"], "SPLIT_SIBLING")
        self.assertEqual(
            check_synonym_group_guardrail(["Fe-Si-B-Nb-Cu", "Fe-Si-B-P-Cu"]),
            [],
        )


if __name__ == "__main__":
    unittest.main()
