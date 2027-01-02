"""KB-side domain declaration gate and external vocabulary loader.

Reads ``<KB_ROOT>/okfkb-domain.yaml`` via the dependency-free
:func:`okf_kb_agent.wiki.frontmatter.parse_yaml_mapping`. When the file is
absent, returns an inactive :class:`DomainConfig` so domain-specific checks
(chemical composition guardrails, text fallback extraction, and ``[S2]``) stay
completely disabled without errors.

Syntax or schema errors fail closed for the affected extension while emitting
structured ``D1`` / ``D2`` diagnostics.
"""
from __future__ import annotations

import functools
import hashlib
import importlib.resources
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .frontmatter import FrontmatterError, parse_yaml_mapping

__all__ = [
    "BUILTIN_VOCAB_PRESETS",
    "DOMAIN_CONFIG_FILENAME",
    "DOMAIN_RULE_CODES",
    "ChemicalCompositionExtension",
    "ChemicalVocab",
    "DomainConfig",
    "DomainDiagnostic",
    "list_builtin_vocab_presets",
    "load_builtin_chemical_vocab",
    "load_domain_config",
    "parse_chemical_vocab_mapping",
]

DOMAIN_CONFIG_FILENAME = "okfkb-domain.yaml"
DOMAIN_RULE_CODES = frozenset({"D1", "D2"})

BUILTIN_VOCAB_PRESETS: dict[str, str] = {
    "chemical-composition": "chemical_composition.yaml",
    "chemical_composition": "chemical_composition.yaml",
}

_INLINE_VOCAB_KEYS = (
    "elements",
    "alloy_anchor_elements",
    "jp_element_names",
    "jp_non_element_exclusions",
    "process_negation_patterns",
)


@dataclass(frozen=True)
class DomainDiagnostic:
    """One diagnostic emitted while loading ``okfkb-domain.yaml``."""

    code: str
    severity: str  # "error" | "warning"
    extension: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "extension": self.extension,
            "message": self.message,
        }


@dataclass(frozen=True)
class ChemicalVocab:
    """Externalized vocabulary used for optional chemical text fallback."""

    elements: frozenset[str] = field(default_factory=frozenset)
    alloy_anchor_elements: frozenset[str] = field(default_factory=frozenset)
    jp_element_names: tuple[tuple[str, str], ...] = ()
    jp_non_element_exclusions: tuple[tuple[str, str], ...] = ()
    process_negation_patterns: tuple[str, ...] = ()
    element_by_lower: dict[str, str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "element_by_lower",
            {sym.casefold(): sym for sym in self.elements},
        )

    @property
    def is_empty(self) -> bool:
        return not (
            self.elements
            or self.alloy_anchor_elements
            or self.jp_element_names
            or self.jp_non_element_exclusions
            or self.process_negation_patterns
        )

    def merge(self, other: ChemicalVocab) -> ChemicalVocab:
        """Merge ``other`` onto ``self`` (later entries override same name)."""
        jp_elems: dict[str, str] = dict(self.jp_element_names)
        jp_elems.update(other.jp_element_names)
        jp_non_elems: dict[str, str] = dict(self.jp_non_element_exclusions)
        jp_non_elems.update(other.jp_non_element_exclusions)

        patterns: list[str] = []
        seen: set[str] = set()
        for pat in (*self.process_negation_patterns, *other.process_negation_patterns):
            if pat not in seen:
                seen.add(pat)
                patterns.append(pat)

        return ChemicalVocab(
            elements=self.elements | other.elements,
            alloy_anchor_elements=self.alloy_anchor_elements | other.alloy_anchor_elements,
            jp_element_names=tuple(sorted(jp_elems.items())),
            jp_non_element_exclusions=tuple(sorted(jp_non_elems.items())),
            process_negation_patterns=tuple(patterns),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "elements": sorted(self.elements),
            "alloy_anchor_elements": sorted(self.alloy_anchor_elements),
            "jp_element_names": [
                {"name": name, "symbol": sym} for name, sym in self.jp_element_names
            ],
            "jp_non_element_exclusions": [
                {"name": name, "tag": tag} for name, tag in self.jp_non_element_exclusions
            ],
            "process_negation_patterns": list(self.process_negation_patterns),
        }


@dataclass(frozen=True)
class ChemicalCompositionExtension:
    """Resolved settings for ``extensions.chemical_composition``."""

    enabled: bool = False
    fallback_extraction: bool = True
    preset: str | None = None
    vocab_file: str | None = None
    vocab: ChemicalVocab = field(default_factory=ChemicalVocab)
    disabled_reason: str | None = None

    @property
    def active(self) -> bool:
        return self.enabled and self.disabled_reason is None

    @property
    def effective_fallback_vocab(self) -> ChemicalVocab | None:
        if self.active and self.fallback_extraction and not self.vocab.is_empty:
            return self.vocab
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "active": self.active,
            "fallback_extraction": self.fallback_extraction,
            "preset": self.preset,
            "vocab_file": self.vocab_file,
            "vocab_loaded": not self.vocab.is_empty,
            "disabled_reason": self.disabled_reason,
        }


@dataclass
class DomainConfig:
    """Resolved ``okfkb-domain.yaml`` configuration snapshot for one KB root."""

    present: bool = False
    config_sha1: str = ""
    categories: tuple[str, ...] = ()
    chemical_composition: ChemicalCompositionExtension = field(
        default_factory=ChemicalCompositionExtension
    )
    diagnostics: list[DomainDiagnostic] = field(default_factory=list)

    @property
    def chemical_guardrail_enabled(self) -> bool:
        return self.chemical_composition.active

    @property
    def chemical_vocab(self) -> ChemicalVocab | None:
        return self.chemical_composition.effective_fallback_vocab

    def errors(self) -> list[DomainDiagnostic]:
        return [d for d in self.diagnostics if d.severity == "error"]

    def warnings(self) -> list[DomainDiagnostic]:
        return [d for d in self.diagnostics if d.severity == "warning"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "present": self.present,
            "config_sha1": self.config_sha1,
            "categories": list(self.categories),
            "extensions": {
                "chemical_composition": self.chemical_composition.as_dict(),
            },
            "diagnostics": [d.as_dict() for d in self.diagnostics],
        }


def list_builtin_vocab_presets() -> tuple[str, ...]:
    """Return canonical names of bundled vocabulary presets."""
    return ("chemical-composition",)


def _parse_string_list(
    raw: Any,
    field_name: str,
    *,
    source: str,
    extension: str,
    diagnostics: list[DomainDiagnostic],
) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(
        isinstance(item, str) and item.strip() for item in raw
    ):
        diagnostics.append(
            DomainDiagnostic(
                code="D1",
                severity="error",
                extension=extension,
                message=f"{source}: [D1] {field_name} must be a list of non-empty strings",
            )
        )
        return []
    return [item.strip() for item in raw]


def _parse_pair_list(
    raw: Any,
    field_name: str,
    value_key: str,
    *,
    source: str,
    extension: str,
    diagnostics: list[DomainDiagnostic],
) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        diagnostics.append(
            DomainDiagnostic(
                code="D1",
                severity="error",
                extension=extension,
                message=f"{source}: [D1] {field_name} must be a list of mappings",
            )
        )
        return ()
    pairs: list[tuple[str, str]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            diagnostics.append(
                DomainDiagnostic(
                    code="D1",
                    severity="error",
                    extension=extension,
                    message=f"{source}: [D1] {field_name}[{idx}] must be a mapping",
                )
            )
            continue
        name = entry.get("name")
        val = entry.get(value_key)
        if not isinstance(name, str) or not name.strip():
            diagnostics.append(
                DomainDiagnostic(
                    code="D1",
                    severity="error",
                    extension=extension,
                    message=f"{source}: [D1] {field_name}[{idx}].name must be a non-empty string",
                )
            )
            continue
        if not isinstance(val, str) or not val.strip():
            diagnostics.append(
                DomainDiagnostic(
                    code="D1",
                    severity="error",
                    extension=extension,
                    message=(
                        f"{source}: [D1] {field_name}[{idx}].{value_key} "
                        "must be a non-empty string"
                    ),
                )
            )
            continue
        pairs.append((name.strip(), val.strip()))
    return tuple(pairs)


def parse_chemical_vocab_mapping(
    data: Mapping[str, Any],
    *,
    source: str = "<vocab>",
    check_version: bool = False,
) -> tuple[ChemicalVocab, list[DomainDiagnostic]]:
    """Validate and convert a YAML mapping into a :class:`ChemicalVocab`."""
    diagnostics: list[DomainDiagnostic] = []
    ext = "chemical_composition"

    if check_version:
        version = data.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version != 1:
            diagnostics.append(
                DomainDiagnostic(
                    code="D1",
                    severity="error",
                    extension=ext,
                    message=f"{source}: [D1] version must be integer 1 (got {version!r})",
                )
            )

    elements = frozenset(
        _parse_string_list(
            data.get("elements"), "elements",
            source=source, extension=ext, diagnostics=diagnostics,
        )
    )
    anchors = frozenset(
        _parse_string_list(
            data.get("alloy_anchor_elements"), "alloy_anchor_elements",
            source=source, extension=ext, diagnostics=diagnostics,
        )
    )
    jp_elems = _parse_pair_list(
        data.get("jp_element_names"), "jp_element_names", "symbol",
        source=source, extension=ext, diagnostics=diagnostics,
    )
    jp_non_elems = _parse_pair_list(
        data.get("jp_non_element_exclusions"), "jp_non_element_exclusions", "tag",
        source=source, extension=ext, diagnostics=diagnostics,
    )
    patterns = tuple(
        _parse_string_list(
            data.get("process_negation_patterns"), "process_negation_patterns",
            source=source, extension=ext, diagnostics=diagnostics,
        )
    )
    vocab = ChemicalVocab(
        elements=elements,
        alloy_anchor_elements=anchors,
        jp_element_names=jp_elems,
        jp_non_element_exclusions=jp_non_elems,
        process_negation_patterns=patterns,
    )
    return vocab, diagnostics


@functools.lru_cache(maxsize=8)
def _load_builtin_vocab_by_filename(filename: str) -> ChemicalVocab:
    text = (
        importlib.resources.files("okf_kb_agent.wiki.extensions")
        .joinpath(filename)
        .read_text(encoding="utf-8")
    )
    data = parse_yaml_mapping(text)
    vocab, diagnostics = parse_chemical_vocab_mapping(
        data, source=f"extensions/{filename}", check_version=True,
    )
    errors = [d.message for d in diagnostics if d.severity == "error"]
    if errors:
        raise ValueError(f"invalid bundled vocabulary {filename}: {'; '.join(errors)}")
    return vocab


def load_builtin_chemical_vocab(preset: str = "chemical-composition") -> ChemicalVocab:
    """Load a bundled chemical vocabulary preset by name."""
    filename = BUILTIN_VOCAB_PRESETS.get(preset.strip())
    if filename is None:
        known = ", ".join(list_builtin_vocab_presets())
        raise ValueError(f"unknown vocabulary preset: {preset!r} (known: {known})")
    return _load_builtin_vocab_by_filename(filename)


def load_domain_config(root: str | Path) -> DomainConfig:
    """Load and validate optional ``<KB_ROOT>/okfkb-domain.yaml``.

    Never raises for missing files or config/schema errors. Missing file
    returns an inactive :class:`DomainConfig` with zero diagnostics.
    """
    root_path = Path(root)
    cfg_path = root_path / DOMAIN_CONFIG_FILENAME
    if not cfg_path.exists():
        return DomainConfig()

    hasher = hashlib.sha1()
    try:
        raw_bytes = cfg_path.read_bytes()
        hasher.update(raw_bytes)
        data = parse_yaml_mapping(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, FrontmatterError) as exc:
        return DomainConfig(
            present=True,
            config_sha1="",
            chemical_composition=ChemicalCompositionExtension(
                disabled_reason=f"D1: {exc}",
            ),
            diagnostics=[
                DomainDiagnostic(
                    code="D1",
                    severity="error",
                    extension="",
                    message=f"{DOMAIN_CONFIG_FILENAME}: [D1] {exc}",
                )
            ],
        )

    diagnostics: list[DomainDiagnostic] = []
    global_error: str | None = None

    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        msg = f"{DOMAIN_CONFIG_FILENAME}: [D1] version must be integer 1 (got {version!r})"
        diagnostics.append(
            DomainDiagnostic(code="D1", severity="error", extension="", message=msg)
        )
        global_error = f"D1: invalid version {version!r}"

    categories: tuple[str, ...] = ()
    if "categories" in data and data["categories"] is not None:
        categories = tuple(
            _parse_string_list(
                data["categories"], "categories",
                source=DOMAIN_CONFIG_FILENAME, extension="", diagnostics=diagnostics,
            )
        )

    extensions_raw = data.get("extensions")
    chem_ext = ChemicalCompositionExtension(disabled_reason=global_error)

    if extensions_raw is not None:
        if not isinstance(extensions_raw, Mapping):
            msg = f"{DOMAIN_CONFIG_FILENAME}: [D1] extensions must be a mapping"
            diagnostics.append(
                DomainDiagnostic(code="D1", severity="error", extension="", message=msg)
            )
            chem_ext = ChemicalCompositionExtension(
                disabled_reason=global_error or "D1: extensions must be a mapping",
            )
        else:
            for ext_name in sorted(extensions_raw):
                if ext_name != "chemical_composition":
                    diagnostics.append(
                        DomainDiagnostic(
                            code="D2",
                            severity="warning",
                            extension=str(ext_name),
                            message=(
                                f"{DOMAIN_CONFIG_FILENAME}: [D2] unknown extension "
                                f"{ext_name!r} ignored"
                            ),
                        )
                    )
            if "chemical_composition" in extensions_raw:
                chem_ext = _parse_chemical_extension(
                    extensions_raw["chemical_composition"],
                    root_path=root_path,
                    hasher=hasher,
                    diagnostics=diagnostics,
                    global_error=global_error,
                )

    return DomainConfig(
        present=True,
        config_sha1=hasher.hexdigest(),
        categories=categories,
        chemical_composition=chem_ext,
        diagnostics=diagnostics,
    )


def _parse_chemical_extension(
    raw: Any,
    *,
    root_path: Path,
    hasher: Any,
    diagnostics: list[DomainDiagnostic],
    global_error: str | None,
) -> ChemicalCompositionExtension:
    ext = "chemical_composition"
    prefix = f"{DOMAIN_CONFIG_FILENAME}: extensions.{ext}"

    if isinstance(raw, bool):
        return ChemicalCompositionExtension(
            enabled=raw,
            fallback_extraction=True,
            disabled_reason=global_error,
        )
    if not isinstance(raw, Mapping):
        diagnostics.append(
            DomainDiagnostic(
                code="D1",
                severity="error",
                extension=ext,
                message=f"{DOMAIN_CONFIG_FILENAME}: [D1] extensions.{ext} must be a boolean or mapping",
            )
        )
        return ChemicalCompositionExtension(
            disabled_reason=global_error or "D1: invalid chemical_composition extension type",
        )

    ext_error: str | None = global_error

    enabled = False
    if "enabled" in raw and raw["enabled"] is not None:
        if isinstance(raw["enabled"], bool):
            enabled = raw["enabled"]
        else:
            msg = f"{DOMAIN_CONFIG_FILENAME}: [D1] extensions.{ext}.enabled must be a boolean"
            diagnostics.append(
                DomainDiagnostic(code="D1", severity="error", extension=ext, message=msg)
            )
            ext_error = ext_error or "D1: invalid enabled flag"

    fallback_extraction = True
    if "fallback_extraction" in raw and raw["fallback_extraction"] is not None:
        if isinstance(raw["fallback_extraction"], bool):
            fallback_extraction = raw["fallback_extraction"]
        else:
            msg = (
                f"{DOMAIN_CONFIG_FILENAME}: [D1] "
                f"extensions.{ext}.fallback_extraction must be a boolean"
            )
            diagnostics.append(
                DomainDiagnostic(code="D1", severity="error", extension=ext, message=msg)
            )
            ext_error = ext_error or "D1: invalid fallback_extraction flag"

    preset_name: str | None = None
    preset_vocab = ChemicalVocab()
    if "preset" in raw and raw["preset"] is not None:
        raw_preset = raw["preset"]
        if not isinstance(raw_preset, str) or not raw_preset.strip():
            msg = f"{DOMAIN_CONFIG_FILENAME}: [D1] extensions.{ext}.preset must be a non-empty string"
            diagnostics.append(
                DomainDiagnostic(code="D1", severity="error", extension=ext, message=msg)
            )
            ext_error = ext_error or "D1: invalid preset"
        else:
            preset_name = raw_preset.strip()
            try:
                preset_vocab = load_builtin_chemical_vocab(preset_name)
            except ValueError as exc:
                msg = f"{DOMAIN_CONFIG_FILENAME}: [D2] extensions.{ext}.preset: {exc}"
                diagnostics.append(
                    DomainDiagnostic(code="D2", severity="error", extension=ext, message=msg)
                )
                ext_error = ext_error or f"D2: unknown preset {preset_name!r}"

    vocab_file_str: str | None = None
    file_vocab = ChemicalVocab()
    if "vocab_file" in raw and raw["vocab_file"] is not None:
        raw_vf = raw["vocab_file"]
        if not isinstance(raw_vf, str) or not raw_vf.strip():
            msg = (
                f"{DOMAIN_CONFIG_FILENAME}: [D1] "
                f"extensions.{ext}.vocab_file must be a non-empty string"
            )
            diagnostics.append(
                DomainDiagnostic(code="D1", severity="error", extension=ext, message=msg)
            )
            ext_error = ext_error or "D1: invalid vocab_file"
        else:
            vocab_file_str = raw_vf.strip()
            rel_path = Path(vocab_file_str)
            if rel_path.is_absolute():
                msg = (
                    f"{DOMAIN_CONFIG_FILENAME}: [D2] extensions.{ext}.vocab_file "
                    f"must be a relative path inside the wiki root: {vocab_file_str!r}"
                )
                diagnostics.append(
                    DomainDiagnostic(code="D2", severity="error", extension=ext, message=msg)
                )
                ext_error = ext_error or "D2: absolute vocab_file rejected"
            else:
                root_resolved = root_path.resolve()
                vf_resolved = (root_resolved / rel_path).resolve()
                if not vf_resolved.is_relative_to(root_resolved):
                    msg = (
                        f"{DOMAIN_CONFIG_FILENAME}: [D2] extensions.{ext}.vocab_file "
                        f"escapes the wiki root: {vocab_file_str!r}"
                    )
                    diagnostics.append(
                        DomainDiagnostic(code="D2", severity="error", extension=ext, message=msg)
                    )
                    ext_error = ext_error or "D2: vocab_file escapes wiki root"
                elif not vf_resolved.is_file():
                    msg = (
                        f"{DOMAIN_CONFIG_FILENAME}: [D2] extensions.{ext}.vocab_file "
                        f"not found: {vocab_file_str!r}"
                    )
                    diagnostics.append(
                        DomainDiagnostic(code="D2", severity="error", extension=ext, message=msg)
                    )
                    ext_error = ext_error or f"D2: missing vocab_file {vocab_file_str!r}"
                else:
                    try:
                        vf_bytes = vf_resolved.read_bytes()
                        hasher.update(b"\0")
                        hasher.update(vocab_file_str.encode("utf-8"))
                        hasher.update(b"\0")
                        hasher.update(vf_bytes)
                        vf_data = parse_yaml_mapping(vf_bytes.decode("utf-8"))
                    except (OSError, UnicodeDecodeError, FrontmatterError) as exc:
                        msg = (
                            f"{DOMAIN_CONFIG_FILENAME}: [D2] extensions.{ext}.vocab_file "
                            f"({vocab_file_str}): {exc}"
                        )
                        diagnostics.append(
                            DomainDiagnostic(code="D2", severity="error", extension=ext, message=msg)
                        )
                        ext_error = ext_error or f"D2: unreadable vocab_file {vocab_file_str!r}"
                    else:
                        parsed_vf, vf_diags = parse_chemical_vocab_mapping(
                            vf_data,
                            source=vocab_file_str,
                            check_version=("version" in vf_data),
                        )
                        diagnostics.extend(vf_diags)
                        if any(d.severity == "error" for d in vf_diags):
                            ext_error = ext_error or f"D1: invalid vocab_file {vocab_file_str!r}"
                        else:
                            file_vocab = parsed_vf

    inline_vocab = ChemicalVocab()
    if any(k in raw for k in _INLINE_VOCAB_KEYS):
        parsed_inline, inline_diags = parse_chemical_vocab_mapping(
            raw, source=prefix, check_version=False,
        )
        diagnostics.extend(inline_diags)
        if any(d.severity == "error" for d in inline_diags):
            ext_error = ext_error or "D1: invalid inline vocabulary"
        else:
            inline_vocab = parsed_inline

    merged_vocab = ChemicalVocab()
    if ext_error is None:
        merged_vocab = preset_vocab.merge(file_vocab).merge(inline_vocab)

    return ChemicalCompositionExtension(
        enabled=enabled,
        fallback_extraction=fallback_extraction,
        preset=preset_name,
        vocab_file=vocab_file_str,
        vocab=merged_vocab,
        disabled_reason=ext_error,
    )
