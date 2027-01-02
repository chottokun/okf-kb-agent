"""Deterministic 4-way symbolic guardrail for synonym merging and dedup.

Prevents embedding/lexical similarity from merging distinct alloy/chemical
systems, conflating parent/child compositions, or overriding explicit element
exclusions and process polarity negations.

``is_negated`` represents process/property polarity negation (e.g. field-free
vs field-annealed) and is strictly decoupled from ``excluded_elements``.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

GuardrailDecision = Literal[
    "ALLOW_MERGE",
    "SPLIT_CHILD",
    "SPLIT_SIBLING",
    "BLOCK_CONFLICT",
]

IUPAC_ELEMENTS: frozenset[str] = frozenset({
    # Period 1
    "H", "He",
    # Period 2
    "Li", "Be", "B", "C", "N", "O", "F", "Ne",
    # Period 3
    "Na", "Mg", "Al", "Si", "P", "S", "Cl", "Ar",
    # Period 4
    "K", "Ca", "Sc", "Ti", "V", "Cr", "Mn", "Fe", "Co", "Ni",
    "Cu", "Zn", "Ga", "Ge", "As", "Se", "Br", "Kr",
    # Period 5
    "Rb", "Sr", "Y", "Zr", "Nb", "Mo", "Tc", "Ru", "Rh", "Pd",
    "Ag", "Cd", "In", "Sn", "Sb", "Te", "I", "Xe",
    # Period 6
    "Cs", "Ba", "La", "Ce", "Pr", "Nd", "Pm", "Sm", "Eu", "Gd",
    "Tb", "Dy", "Ho", "Er", "Tm", "Yb", "Lu",
    "Hf", "Ta", "W", "Re", "Os", "Ir", "Pt", "Au", "Hg", "Tl",
    "Pb", "Bi", "Po", "At", "Rn",
    # Period 7
    "Fr", "Ra", "Ac", "Th", "Pa", "U", "Np", "Pu", "Am", "Cm",
    "Bk", "Cf", "Es", "Fm", "Md", "No", "Lr",
    "Rf", "Db", "Sg", "Bh", "Hs", "Mt", "Ds", "Rg", "Cn", "Nh",
    "Fl", "Mc", "Lv", "Ts", "Og",
})

_ELEMENT_BY_LOWER: dict[str, str] = {sym.casefold(): sym for sym in IUPAC_ELEMENTS}

_ALLOY_ANCHOR_ELEMENTS: frozenset[str] = frozenset({
    "Fe", "Co", "Ni", "Al", "Ti", "Cu", "Si", "Nb", "Zr", "Cr", "Mn", "Mo",
    "Mg", "Zn", "Nd", "Sm", "Dy", "Tb", "Pr", "Gd", "Pt", "Pd", "Au", "Ag",
    "Li", "Na", "Ga", "Ge", "Sn", "Pb", "Bi", "Ta", "Hf", "W", "V", "Y",
    "La", "Ce", "B", "P", "C", "N",
})

_JP_ELEMENT_NAMES: tuple[tuple[str, str], ...] = (
    ("コバルト", "Co"),
    ("ニッケル", "Ni"),
    ("ニオブ", "Nb"),
    ("ホウ素", "B"),
    ("ケイ素", "Si"),
    ("クロム", "Cr"),
    ("リン", "P"),
    ("鉛", "Pb"),
    ("銅", "Cu"),
    ("鉄", "Fe"),
)

_JP_NON_ELEMENT_EXCLUSIONS: tuple[tuple[str, str], ...] = (
    ("希土類", "rare-earth-free"),
)

_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_URL_RE = re.compile(r"https?://\S+")
_PATENT_PUB_RE = re.compile(r"\b[A-Z]{2}\d+[A-Z0-9]*\b")

_HYPHEN_CHAIN_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"([A-Z][a-z]?(?:\d+(?:\.\d+)?)?(?:[\-\u2013\u2014][A-Z][a-z]?(?:\d+(?:\.\d+)?)?)+)"
    r"(?![A-Za-z0-9])"
)
_LOWER_SLUG_CHAIN_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"([a-z]{1,2}(?:-[a-z]{1,2}){2,})"
    r"(?![A-Za-z0-9])"
)
_TOKEN_SYM_RE = re.compile(r"^([A-Za-z]{1,2})(?:\d+(?:\.\d+)?)?$")

_EXCL_SUFFIX_RE = re.compile(
    r"(?<![A-Za-z])([A-Z][a-z]?)(?:\s*(?:フリー|を含まない|不含|非含有|無添加)|[- ][Ff]ree(?![A-Za-z]))"
)
_EXCL_LOWER_FREE_RE = re.compile(
    r"(?<![A-Za-z0-9])([a-z]{1,2})-free(?![A-Za-z0-9])"
)
_EXCL_MU_PREFIX_RE = re.compile(r"無([A-Z][a-z]?)(?![A-Za-z])")

_EXCL_JP_CONTEXT_SUFFIX = r"\s*(?:フリー|を含まない|不含|非含有|無添加)"

_PROCESS_NEGATION_PATTERNS: tuple[str, ...] = (
    "無磁場",
    "非磁場",
    "磁場なし",
    "無加圧",
    "無焼鈍",
    "無電解",
    "non-magnetic-field",
    "field-free",
    "zero-field",
    "without magnetic field",
    "without annealing",
)


@dataclass(frozen=True)
class SymbolProfile:
    """Symbolic chemical and polarity profile for deterministic comparisons."""

    chemical_symbols: frozenset[str] = field(default_factory=frozenset)
    excluded_elements: frozenset[str] = field(default_factory=frozenset)
    is_negated: bool = False
    negated_conditions: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class GuardrailResult:
    """4-way deterministic guardrail decision."""

    decision: GuardrailDecision
    reason: str
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "details": dict(self.details),
        }


def check_synonym_guardrail(
    src: SymbolProfile,
    dst: SymbolProfile,
) -> GuardrailResult:
    """Deterministically evaluate whether two candidate profiles may merge."""
    # 1. Exclusion vs required element conflict -> BLOCK_CONFLICT
    src_in_dst_excl = src.chemical_symbols & dst.excluded_elements
    if src_in_dst_excl:
        conflict = sorted(src_in_dst_excl)
        return GuardrailResult(
            "BLOCK_CONFLICT",
            f"Source contains elements excluded by target: {conflict}",
            {"conflict_elements": conflict, "side": "src_in_dst_excluded"},
        )
    dst_in_src_excl = dst.chemical_symbols & src.excluded_elements
    if dst_in_src_excl:
        conflict = sorted(dst_in_src_excl)
        return GuardrailResult(
            "BLOCK_CONFLICT",
            f"Target contains elements excluded by source: {conflict}",
            {"conflict_elements": conflict, "side": "dst_in_src_excluded"},
        )

    # 2. Process/property polarity negation mismatch -> BLOCK_CONFLICT
    if src.is_negated != dst.is_negated:
        return GuardrailResult(
            "BLOCK_CONFLICT",
            "Process/property negation polarity mismatch between source and target.",
            {"src_is_negated": src.is_negated, "dst_is_negated": dst.is_negated},
        )
    if (
        src.is_negated
        and dst.is_negated
        and src.negated_conditions
        and dst.negated_conditions
        and src.negated_conditions != dst.negated_conditions
    ):
        if src.negated_conditions < dst.negated_conditions:
            return GuardrailResult(
                "SPLIT_CHILD",
                "Target narrows process negation conditions relative to source.",
                {
                    "parent_side": "src",
                    "extra_negated_conditions": sorted(
                        dst.negated_conditions - src.negated_conditions
                    ),
                },
            )
        if dst.negated_conditions < src.negated_conditions:
            return GuardrailResult(
                "SPLIT_CHILD",
                "Source narrows process negation conditions relative to target.",
                {
                    "parent_side": "dst",
                    "extra_negated_conditions": sorted(
                        src.negated_conditions - dst.negated_conditions
                    ),
                },
            )
        return GuardrailResult(
            "SPLIT_SIBLING",
            "Distinct negated condition sets between source and target.",
            {
                "src_negated_conditions": sorted(src.negated_conditions),
                "dst_negated_conditions": sorted(dst.negated_conditions),
            },
        )

    # 3. Chemical composition comparison (when both are non-empty)
    if src.chemical_symbols and dst.chemical_symbols:
        if src.chemical_symbols != dst.chemical_symbols:
            shared = sorted(src.chemical_symbols & dst.chemical_symbols)
            if src.chemical_symbols < dst.chemical_symbols:
                extra = sorted(dst.chemical_symbols - src.chemical_symbols)
                return GuardrailResult(
                    "SPLIT_CHILD",
                    (
                        f"Target composition {sorted(dst.chemical_symbols)} is a "
                        f"specialization of source {sorted(src.chemical_symbols)}; "
                        "link as child concept instead of merging."
                    ),
                    {
                        "parent_side": "src",
                        "shared_elements": shared,
                        "extra_elements": extra,
                    },
                )
            if dst.chemical_symbols < src.chemical_symbols:
                extra = sorted(src.chemical_symbols - dst.chemical_symbols)
                return GuardrailResult(
                    "SPLIT_CHILD",
                    (
                        f"Source composition {sorted(src.chemical_symbols)} is a "
                        f"specialization of target {sorted(dst.chemical_symbols)}; "
                        "link as child concept instead of merging."
                    ),
                    {
                        "parent_side": "dst",
                        "shared_elements": shared,
                        "extra_elements": extra,
                    },
                )
            src_only = sorted(src.chemical_symbols - dst.chemical_symbols)
            dst_only = sorted(dst.chemical_symbols - src.chemical_symbols)
            return GuardrailResult(
                "SPLIT_SIBLING",
                (
                    f"Distinct alloy/chemical systems: "
                    f"{sorted(src.chemical_symbols)} vs {sorted(dst.chemical_symbols)}. "
                    "Create a sibling concept under a shared parent instead of merging."
                ),
                {
                    "shared_elements": shared,
                    "src_only": src_only,
                    "dst_only": dst_only,
                },
            )

    # 4. Excluded-element constraint asymmetry
    if src.excluded_elements != dst.excluded_elements:
        if src.excluded_elements < dst.excluded_elements:
            extra_excl = sorted(dst.excluded_elements - src.excluded_elements)
            return GuardrailResult(
                "SPLIT_CHILD",
                (
                    f"Target adds excluded-element constraint(s) {extra_excl}; "
                    "link as child concept instead of merging."
                ),
                {"parent_side": "src", "extra_excluded": extra_excl},
            )
        if dst.excluded_elements < src.excluded_elements:
            extra_excl = sorted(src.excluded_elements - dst.excluded_elements)
            return GuardrailResult(
                "SPLIT_CHILD",
                (
                    f"Source adds excluded-element constraint(s) {extra_excl}; "
                    "link as child concept instead of merging."
                ),
                {"parent_side": "dst", "extra_excluded": extra_excl},
            )
        return GuardrailResult(
            "SPLIT_SIBLING",
            (
                f"Distinct excluded-element constraints: "
                f"{sorted(src.excluded_elements)} vs {sorted(dst.excluded_elements)}."
            ),
            {
                "src_excluded": sorted(src.excluded_elements),
                "dst_excluded": sorted(dst.excluded_elements),
            },
        )

    return GuardrailResult("ALLOW_MERGE", "No symbolic conflict detected.")


def _clean_text_for_fallback(text: str) -> str:
    cleaned = _FENCED_CODE_RE.sub(" ", text)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _PATENT_PUB_RE.sub(" ", cleaned)
    return cleaned


def _extract_fallback_symbols(
    text: str,
) -> tuple[frozenset[str], frozenset[str], bool, frozenset[str]]:
    cleaned = _clean_text_for_fallback(text)
    chem: set[str] = set()
    excl: set[str] = set()
    neg_conds: set[str] = set()

    # Case-sensitive hyphenated composition chains (e.g. Fe-Si-B-Nb-Cu)
    for match in _HYPHEN_CHAIN_RE.finditer(cleaned):
        raw_parts = re.split(r"[\-\u2013\u2014]", match.group(1))
        parsed_syms: list[str] = []
        valid = True
        for part in raw_parts:
            tm = _TOKEN_SYM_RE.match(part)
            if not tm or tm.group(1) not in IUPAC_ELEMENTS:
                valid = False
                break
            parsed_syms.append(tm.group(1))
        if valid and len(parsed_syms) >= 2:
            chem.update(parsed_syms)

    # Lowercase slug composition chains (e.g. fe-si-b-nb-cu)
    for match in _LOWER_SLUG_CHAIN_RE.finditer(cleaned):
        raw_parts = match.group(1).split("-")
        parsed_syms = []
        valid = True
        for part in raw_parts:
            sym = _ELEMENT_BY_LOWER.get(part)
            if sym is None:
                valid = False
                break
            parsed_syms.append(sym)
        if valid and len(parsed_syms) >= 3 and (set(parsed_syms) & _ALLOY_ANCHOR_ELEMENTS):
            chem.update(parsed_syms)

    # Exclusion patterns: case-sensitive symbol + JP/EN exclusion phrase
    for match in _EXCL_SUFFIX_RE.finditer(cleaned):
        sym = match.group(1)
        if sym in IUPAC_ELEMENTS:
            excl.add(sym)

    for match in _EXCL_LOWER_FREE_RE.finditer(cleaned):
        sym = _ELEMENT_BY_LOWER.get(match.group(1))
        if sym is not None and sym in _ALLOY_ANCHOR_ELEMENTS:
            excl.add(sym)

    for match in _EXCL_MU_PREFIX_RE.finditer(cleaned):
        sym = match.group(1)
        if sym in IUPAC_ELEMENTS:
            excl.add(sym)

    for jp_name, sym in _JP_ELEMENT_NAMES:
        if re.search(rf"{re.escape(jp_name)}{_EXCL_JP_CONTEXT_SUFFIX}", cleaned):
            excl.add(sym)

    for jp_name, tag in _JP_NON_ELEMENT_EXCLUSIONS:
        if re.search(rf"{re.escape(jp_name)}{_EXCL_JP_CONTEXT_SUFFIX}", cleaned):
            neg_conds.add(tag)

    # Process/property negation polarity (never derived from excluded_elements)
    folded = cleaned.casefold()
    is_negated = False
    for phrase in _PROCESS_NEGATION_PATTERNS:
        if phrase.casefold() in folded:
            is_negated = True
            neg_conds.add(phrase)

    return frozenset(chem), frozenset(excl), is_negated, frozenset(neg_conds)


def _normalize_element_set(raw: Any) -> frozenset[str]:
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset()
    out: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            val = item.strip()
            if val:
                out.add(val)
    return frozenset(out)


def extract_symbol_profile(
    meta: Mapping[str, Any] | None = None,
    *,
    title: str = "",
    body: str = "",
    text: str = "",
) -> SymbolProfile:
    """Build a :class:`SymbolProfile` from ``x-okfkb-domain`` with text fallback."""
    domain = meta.get("x-okfkb-domain") if isinstance(meta, Mapping) else None
    has_chem_key = False
    has_excl_key = False
    has_neg_key = False
    has_neg_cond_key = False

    chem: frozenset[str] = frozenset()
    excl: frozenset[str] = frozenset()
    is_negated = False
    neg_conds: frozenset[str] = frozenset()

    if isinstance(domain, Mapping):
        if "chemical_symbols" in domain and domain["chemical_symbols"] is not None:
            has_chem_key = True
            chem = _normalize_element_set(domain["chemical_symbols"])
        if "excluded_elements" in domain and domain["excluded_elements"] is not None:
            has_excl_key = True
            excl = _normalize_element_set(domain["excluded_elements"])
        if "is_negated" in domain and domain["is_negated"] is not None:
            has_neg_key = True
            is_negated = domain["is_negated"] is True
        if "negated_conditions" in domain and domain["negated_conditions"] is not None:
            has_neg_cond_key = True
            neg_conds = _normalize_element_set(domain["negated_conditions"])

    if not (has_chem_key and has_excl_key and has_neg_key):
        combined = "\n".join(part for part in (title, text, body) if part)
        fb_chem, fb_excl, fb_neg, fb_neg_conds = _extract_fallback_symbols(combined)
        if not has_chem_key:
            chem = fb_chem
        if not has_excl_key:
            excl = fb_excl
        if not has_neg_key:
            is_negated = fb_neg
        if not has_neg_cond_key and not has_neg_key:
            neg_conds = fb_neg_conds

    return SymbolProfile(
        chemical_symbols=chem,
        excluded_elements=excl,
        is_negated=is_negated,
        negated_conditions=neg_conds,
    )


def extract_symbol_profile_from_concept(concept: Any) -> SymbolProfile:
    """Extract a :class:`SymbolProfile` from a :class:`Concept` instance."""
    meta = getattr(concept, "meta", None)
    title = getattr(concept, "title", "")
    body = getattr(concept, "body", "")
    path = getattr(concept, "path", None)
    stem = path.stem if path is not None else ""
    return extract_symbol_profile(meta, title=title, body=body, text=stem)


def extract_symbol_profile_from_term(term: str) -> SymbolProfile:
    """Extract a :class:`SymbolProfile` from a bare term, tag, or slug."""
    return extract_symbol_profile(None, text=term)
