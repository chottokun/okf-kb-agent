"""Tests for KB-side domain declaration gate (okfkb-domain.yaml) and external vocab."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from okf_kb_agent.wiki import _guardrail
from okf_kb_agent.wiki.domain_config import (
    DOMAIN_CONFIG_FILENAME,
    list_builtin_vocab_presets,
    load_builtin_chemical_vocab,
    load_domain_config,
)
from okf_kb_agent.wiki.validate import validate_domain_config_file, validate_wiki


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class DomainConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "wiki"
        self.root.mkdir()
        _write(self.root, "index.md", "---\nokf_version: '0.3'\n---\n# Index\n")

    def test_core_has_no_hardcoded_chemistry_vocab(self):
        for attr in (
            "IUPAC_ELEMENTS",
            "_ELEMENT_BY_LOWER",
            "_ALLOY_ANCHOR_ELEMENTS",
            "_JP_ELEMENT_NAMES",
            "_JP_NON_ELEMENT_EXCLUSIONS",
            "_PROCESS_NEGATION_PATTERNS",
        ):
            self.assertFalse(hasattr(_guardrail, attr), f"unexpected core constant: {attr}")

        prof = _guardrail.extract_symbol_profile_from_term("Fe-Si-B-Nb-Cu")
        self.assertEqual(prof, _guardrail.SymbolProfile())

    def test_absent_config_is_inactive_with_zero_diagnostics(self):
        cfg = load_domain_config(self.root)
        self.assertFalse(cfg.present)
        self.assertFalse(cfg.chemical_guardrail_enabled)
        self.assertIsNone(cfg.chemical_vocab)
        self.assertEqual(cfg.diagnostics, [])
        self.assertEqual(validate_domain_config_file(self.root), [])

    def test_preset_loads_all_118_elements_including_string_no(self):
        self.assertEqual(list_builtin_vocab_presets(), ("chemical-composition",))
        vocab = load_builtin_chemical_vocab("chemical-composition")
        self.assertEqual(len(vocab.elements), 118)
        self.assertIn("No", vocab.elements)
        self.assertNotIn(False, vocab.elements)
        self.assertEqual(len(vocab.alloy_anchor_elements), 42)
        self.assertEqual(len(vocab.jp_element_names), 10)
        self.assertEqual(vocab.jp_non_element_exclusions, (("希土類", "rare-earth-free"),))
        self.assertEqual(len(vocab.process_negation_patterns), 11)

        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "categories:\n"
                "  - Material\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    preset: chemical-composition\n"
            ),
        )
        cfg = load_domain_config(self.root)
        self.assertTrue(cfg.present)
        self.assertTrue(cfg.chemical_guardrail_enabled)
        self.assertEqual(cfg.categories, ("Material",))
        self.assertIsNotNone(cfg.chemical_vocab)
        self.assertEqual(len(cfg.chemical_vocab.elements), 118)
        self.assertEqual(cfg.diagnostics, [])

    def test_enabled_without_vocab_or_with_fallback_disabled(self):
        # Enabled with no preset / vocab_file / inline -> explicit YAML only
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
            ),
        )
        cfg = load_domain_config(self.root)
        self.assertTrue(cfg.chemical_guardrail_enabled)
        self.assertIsNone(cfg.chemical_vocab)

        # Enabled with preset but fallback_extraction: false
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    preset: chemical-composition\n"
                "    fallback_extraction: false\n"
            ),
        )
        cfg2 = load_domain_config(self.root)
        self.assertTrue(cfg2.chemical_guardrail_enabled)
        self.assertIsNone(cfg2.chemical_vocab)
        self.assertEqual(len(cfg2.chemical_composition.vocab.elements), 118)

    def test_boolean_shorthand(self):
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            "version: 1\nextensions:\n  chemical_composition: true\n",
        )
        cfg_on = load_domain_config(self.root)
        self.assertTrue(cfg_on.chemical_guardrail_enabled)
        self.assertIsNone(cfg_on.chemical_vocab)

        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            "version: 1\nextensions:\n  chemical_composition: false\n",
        )
        cfg_off = load_domain_config(self.root)
        self.assertFalse(cfg_off.chemical_guardrail_enabled)
        self.assertIsNone(cfg_off.chemical_vocab)

    def test_custom_vocab_file_and_inline_merge(self):
        _write(
            self.root,
            "vocab/custom.yaml",
            (
                "version: 1\n"
                "elements:\n"
                "  - Fe\n"
                "  - Si\n"
                "jp_element_names:\n"
                "  - name: '鉄'\n"
                "    symbol: Fe\n"
                "process_negation_patterns:\n"
                "  - '無磁場'\n"
            ),
        )
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    vocab_file: vocab/custom.yaml\n"
                "    elements: [B, Nb]\n"
                "    jp_element_names:\n"
                "      - name: 'コバルト'\n"
                "        symbol: Co\n"
                "    process_negation_patterns:\n"
                "      - field-free\n"
                "      - '無磁場'\n"
            ),
        )
        cfg = load_domain_config(self.root)
        self.assertTrue(cfg.chemical_guardrail_enabled)
        vocab = cfg.chemical_vocab
        self.assertIsNotNone(vocab)
        self.assertEqual(vocab.elements, frozenset({"Fe", "Si", "B", "Nb"}))
        self.assertEqual(dict(vocab.jp_element_names), {"鉄": "Fe", "コバルト": "Co"})
        self.assertEqual(vocab.process_negation_patterns, ("無磁場", "field-free"))
        self.assertEqual(cfg.diagnostics, [])

        # Merge order: preset -> vocab_file -> inline (later overrides same name)
        _write(
            self.root,
            "vocab/override.yaml",
            (
                "version: 1\n"
                "jp_element_names:\n"
                "  - name: '鉄'\n"
                "    symbol: Xf\n"
            ),
        )
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    preset: chemical-composition\n"
                "    vocab_file: vocab/override.yaml\n"
                "    jp_element_names:\n"
                "      - name: '鉄'\n"
                "        symbol: Fe\n"
            ),
        )
        cfg_merged = load_domain_config(self.root)
        self.assertEqual(dict(cfg_merged.chemical_vocab.jp_element_names)["鉄"], "Fe")

    def test_fail_closed_diagnostics_d1_and_d2(self):
        # Syntax error -> D1, fail-closed
        _write(self.root, DOMAIN_CONFIG_FILENAME, "version: [\n")
        cfg = load_domain_config(self.root)
        self.assertFalse(cfg.chemical_guardrail_enabled)
        self.assertTrue(any(d.code == "D1" and d.severity == "error" for d in cfg.diagnostics))

        # Wrong version -> D1, fail-closed
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            "version: 2\nextensions:\n  chemical_composition: true\n",
        )
        cfg = load_domain_config(self.root)
        self.assertFalse(cfg.chemical_guardrail_enabled)
        self.assertTrue(any(d.code == "D1" and d.severity == "error" for d in cfg.diagnostics))

        # Invalid field type -> D1, fail-closed
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: 'yes'\n"
            ),
        )
        cfg = load_domain_config(self.root)
        self.assertFalse(cfg.chemical_guardrail_enabled)
        self.assertTrue(any(d.code == "D1" and d.severity == "error" for d in cfg.diagnostics))

        # Unknown preset -> D2, fail-closed
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    preset: nonexistent\n"
            ),
        )
        cfg = load_domain_config(self.root)
        self.assertFalse(cfg.chemical_guardrail_enabled)
        self.assertTrue(any(d.code == "D2" and d.severity == "error" for d in cfg.diagnostics))

        # Missing vocab_file -> D2, fail-closed
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    vocab_file: vocab/missing.yaml\n"
            ),
        )
        cfg = load_domain_config(self.root)
        self.assertFalse(cfg.chemical_guardrail_enabled)
        self.assertTrue(any(d.code == "D2" and d.severity == "error" for d in cfg.diagnostics))

        # Path traversal escaping wiki root -> D2, fail-closed
        outside = self.root.parent / "outside.yaml"
        outside.write_text("version: 1\nelements: [Fe]\n", encoding="utf-8")
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    vocab_file: ../outside.yaml\n"
            ),
        )
        cfg = load_domain_config(self.root)
        self.assertFalse(cfg.chemical_guardrail_enabled)
        self.assertTrue(any(d.code == "D2" and "escapes" in d.message for d in cfg.diagnostics))

        # Absolute path -> D2, fail-closed
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "extensions:\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                f"    vocab_file: {outside}\n"
            ),
        )
        cfg = load_domain_config(self.root)
        self.assertFalse(cfg.chemical_guardrail_enabled)
        self.assertTrue(any(d.code == "D2" and "relative" in d.message for d in cfg.diagnostics))

    def test_unknown_extension_is_d2_warning_and_keeps_valid_extension_active(self):
        _write(
            self.root,
            DOMAIN_CONFIG_FILENAME,
            (
                "version: 1\n"
                "extensions:\n"
                "  future_domain: true\n"
                "  chemical_composition:\n"
                "    enabled: true\n"
                "    preset: chemical-composition\n"
            ),
        )
        cfg = load_domain_config(self.root)
        self.assertTrue(cfg.chemical_guardrail_enabled)
        self.assertEqual(cfg.errors(), [])
        self.assertEqual(len(cfg.warnings()), 1)
        self.assertEqual(cfg.warnings()[0].code, "D2")

        rep = validate_wiki(self.root)
        self.assertTrue(rep.ok, rep.errors)
        self.assertTrue(any("[D2]" in w for w in rep.warnings))

        rep_fail = validate_wiki(self.root, fail_on="D2")
        self.assertFalse(rep_fail.ok)
        self.assertTrue(any("[D2]" in e for e in rep_fail.errors))


if __name__ == "__main__":
    unittest.main()
