"""OKF concept nodes: frontmatter, Markdown body and relative links."""
from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .._common import _atomic_write
from .frontmatter import FrontmatterError, dump_document, parse_frontmatter

__all__ = [
    "BASIS_VALUES",
    "EVENT_AT_PRECISIONS",
    "EXPORT_FORMAT_VERSIONS",
    "EXPORT_SCOPES",
    "GENRE_VALUES",
    "KNOWN_SOURCE_KINDS",
    "NEWS_SOURCE_KINDS",
    "OKF_FORMAT_VERSION",
    "SCOPE_WEIGHTS",
    "SOURCE_ATTR_KEYS",
    "SUPPORTED_OKF_VERSIONS",
    "SYNONYM_KEY_MAP",
    "ProvenanceEvent",
    "SourceEntry",
    "SourceRecord",
    "TRANSPARENT_HEADINGS",
    "WEB_SOURCE_KINDS",
    "Concept",
    "DomainSpec",
    "Link",
    "Section",
    "coerce_source_entry",
    "extract_links",
    "extract_sections",
    "find_wikilinks",
    "is_special",
    "is_transparent_heading",
    "iter_concepts",
    "load_concept",
    "parse_event_at",
    "parse_source_entry",
    "relevance",
    "resolve_relation_target",
    "resolve_source_genre",
    "scope_from_heading",
    "scope_of",
    "source_entry_from_mapping",
    "tokenize",
    "validate_meta",
    "validate_meta_warnings",
    "write_concept",
]

from ._model_sources import (
    BASIS_VALUES,
    EXPORT_FORMAT_VERSIONS,
    EXPORT_SCOPES,
    GENRE_VALUES,
    KNOWN_SOURCE_KINDS,
    NEWS_SOURCE_KINDS,
    OKF_FORMAT_VERSION,
    SCOPE_WEIGHTS,
    SOURCE_ATTR_KEYS,
    SUPPORTED_OKF_VERSIONS,
    TRANSPARENT_HEADINGS,
    WEB_SOURCE_KINDS,
    ProvenanceEvent,
    SourceEntry,
    SourceRecord,
    _ARXIV_RESOURCE_RE,
    _DOI_RESOURCE_RE,
    _ISO_DATE_STRICT_RE,
    _PATENT_RESOURCE_RE,
    _extract_provenance_events,
    _infer_kind_from_resource,
    _is_valid_iso_date,
    _parse_utc_timestamp,
    coerce_source_entry,
    is_transparent_heading,
    parse_source_entry,
    resolve_source_genre,
    source_entry_from_mapping,
    trust_tier,
)

SPECIAL_FILES = {"index.md", "log.md"}
_INDEX_RE = re.compile(r"^index(?:-\d+)?\.md$")

EVENT_AT_PRECISIONS: tuple[str, ...] = ("year", "month", "day", "datetime")
SYNONYM_KEY_MAP: dict[str, str] = {
    "date": "event_at",
    "event_date": "event_at",
    "occurred_at": "event_at",
    "happened_at": "event_at",
    "published_at": "event_at",
    "when": "event_at",
    "related": "relations",
    "links": "relations",
    "refs": "relations",
    "references": "relations",
    "edges": "relations",
}
_EVENT_YEAR_RE = re.compile(r"^(\d{4})$")
_EVENT_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_EVENT_DAY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_EVENT_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$"
)

_HEADING_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_ANY_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_TOKEN_RE = re.compile(r"[0-9A-Za-z_]+|[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+")
_LINK_RE = re.compile(
    r"(?<!!)\[([^\]]*)\]\(\s*(<[^>]*>|[^)\s]+)"
    r"(?:\s+[\"'][^\"']*[\"'])?\s*\)"
)
_WIKILINK_RE = re.compile(r"(!?)\[\[([^\]\n]+)\]\]")
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


# Heading -> relationship scope.  The edge weight belongs to the section in
# which the link appears (not merely to the target node type).
_SCOPE_HEADING_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("gotchas", ("gotcha", "anti-pitfall", "antipattern", "pitfall",
                 "trade-off", "tradeoff", "comparative",
                 "落とし穴", "失敗", "アンチパターン", "トレードオフ", "比較例")),
    ("synergistic", ("synerg", "combination", "working example",
                     "相乗", "組み合わせ", "実施例")),
    ("workflow", ("workflow", "implementation", "procedure", "手順", "実装")),
    ("taxonomy", ("taxonomy", "classification", "definition", "synonym",
                  "分類", "定義", "同義語")),
)


@dataclass(frozen=True)
class DomainSpec:
    """Structured domain metadata loaded from ``x-okfkb-domain``."""

    category: str = ""
    chemical_symbols: tuple[str, ...] = ()
    excluded_elements: tuple[str, ...] = ()
    is_negated: bool = False
    negated_conditions: tuple[str, ...] = ()
    quantitative_specs: tuple[dict[str, str], ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> "DomainSpec":
        """Build a :class:`DomainSpec` from a parsed ``x-okfkb-domain`` mapping."""
        raw_cat = mapping.get("category")
        category = raw_cat.strip() if isinstance(raw_cat, str) else ""

        def _str_tuple(key: str) -> tuple[str, ...]:
            val = mapping.get(key)
            if not isinstance(val, list):
                return ()
            return tuple(
                item.strip() for item in val
                if isinstance(item, str) and item.strip()
            )

        is_negated = mapping.get("is_negated") is True

        specs: list[dict[str, str]] = []
        raw_specs = mapping.get("quantitative_specs")
        if isinstance(raw_specs, list):
            for entry in raw_specs:
                if isinstance(entry, Mapping):
                    metric = entry.get("metric")
                    condition = entry.get("condition")
                    if isinstance(metric, str) and isinstance(condition, str):
                        item_dict = {
                            k: str(v) for k, v in entry.items()
                        }
                        item_dict["metric"] = metric.strip()
                        item_dict["condition"] = condition.strip()
                        specs.append(item_dict)

        return cls(
            category=category,
            chemical_symbols=_str_tuple("chemical_symbols"),
            excluded_elements=_str_tuple("excluded_elements"),
            is_negated=is_negated,
            negated_conditions=_str_tuple("negated_conditions"),
            quantitative_specs=tuple(specs),
            raw=dict(mapping),
        )


@dataclass
class Link:
    """A Markdown link with its resolved, wiki-root-relative target."""

    text: str
    target: str
    line: int
    resolved: str | None = None
    external: bool = False
    heading: str = ""
    section_scope: str | None = None
    context: str = ""


@dataclass
class Section:
    """One Markdown heading section (text excludes the heading line)."""

    heading: str
    level: int
    text: str
    scope: str | None = None


@dataclass
class Concept:
    """One OKF topic (one file)."""

    path: Path
    rel: str
    meta: dict[str, Any] = field(default_factory=dict)
    body: str = ""
    links: list[Link] = field(default_factory=list)

    @property
    def type(self) -> str:
        value = self.meta.get("type")
        return value if isinstance(value, str) else ""

    @property
    def title(self) -> str:
        value = self.meta.get("title")
        if isinstance(value, str) and value.strip():
            return value.strip()
        heading = _HEADING_RE.search(self.body)
        if heading:
            return heading.group(1).strip()
        return self.path.stem

    @property
    def description(self) -> str:
        value = self.meta.get("description")
        return value.strip() if isinstance(value, str) else ""

    @property
    def tags(self) -> list[str]:
        value = self.meta.get("tags")
        if not isinstance(value, list):
            return []
        return [str(item) for item in value]

    @property
    def timestamp(self) -> str | None:
        value = self.meta.get("timestamp")
        return value if isinstance(value, str) else None

    @property
    def event_at(self) -> str | None:
        """Return normalized ISO ``event_at`` string if present and valid."""
        value = self.meta.get("event_at")
        if value is None:
            return None
        try:
            return parse_event_at(value)[0]
        except ValueError:
            return None

    @property
    def relations(self) -> list[dict[str, Any]]:
        """Return raw ``relations`` mappings (empty list if omitted/invalid)."""
        value = self.meta.get("relations")
        if not isinstance(value, list):
            return []
        return [dict(item) for item in value if isinstance(item, Mapping)]

    @property
    def resource(self) -> str | None:
        value = self.meta.get("resource")
        return value if isinstance(value, str) else None

    @property
    def scope(self) -> str:
        return scope_of(self.meta)

    @property
    def basis(self) -> str | None:
        value = self.meta.get("basis")
        return value if isinstance(value, str) and value else None

    @property
    def sources(self) -> list[str | dict[str, Any]]:
        value = self.meta.get("sources")
        if not isinstance(value, list):
            return []
        result: list[str | dict[str, Any]] = []
        for item in value:
            if isinstance(item, Mapping):
                res = item.get("resource")
                if isinstance(res, str) and res.strip():
                    result.append(dict(item))
            else:
                result.append(str(item))
        return result

    @property
    def source_records(self) -> list[SourceRecord]:
        """Return structured v0.3 ``sources`` entries as :class:`SourceRecord` objects."""
        value = self.meta.get("sources")
        if not isinstance(value, list):
            return []
        records: list[SourceRecord] = []
        for item in value:
            if isinstance(item, Mapping):
                try:
                    records.append(SourceRecord.from_mapping(item))
                except ValueError:
                    continue
        return records

    @property
    def generated(self) -> ProvenanceEvent | None:
        """Return the ``generated`` event if present and valid."""
        value = self.meta.get("generated")
        if not isinstance(value, Mapping):
            return None
        try:
            return ProvenanceEvent.from_mapping(value)
        except ValueError:
            return None

    @property
    def verified(self) -> list[ProvenanceEvent]:
        """Return ``verified`` events (accepting a single bare mapping per §5.2)."""
        value = self.meta.get("verified")
        if isinstance(value, Mapping):
            items: list[Any] = [value]
        elif isinstance(value, list):
            items = value
        else:
            return []
        events: list[ProvenanceEvent] = []
        for item in items:
            if isinstance(item, Mapping):
                try:
                    events.append(ProvenanceEvent.from_mapping(item))
                except ValueError:
                    continue
        return events

    @property
    def verified_at(self) -> str | None:
        value = self.meta.get("verified_at")
        return value if isinstance(value, str) and value else None

    @property
    def domain_spec(self) -> DomainSpec | None:
        """Return structured ``x-okfkb-domain`` metadata if present."""
        value = self.meta.get("x-okfkb-domain")
        if not isinstance(value, Mapping):
            return None
        return DomainSpec.from_mapping(value)

    @property
    def reaudit_records(self) -> list[dict[str, Any]]:
        """Return normalized ``x-okfkb-needs-reaudit`` entries."""
        value = self.meta.get("x-okfkb-needs-reaudit")
        if isinstance(value, list):
            return [dict(item) for item in value if isinstance(item, Mapping)]
        if value is True:
            return [{"parent": "", "reason": "flagged", "at": ""}]
        if value is None and self.meta.get("needs_reaudit") is True:
            return [{"parent": "", "reason": "flagged", "at": ""}]
        return []

    @property
    def needs_reaudit(self) -> bool:
        """Return True when this concept carries a pending re-audit flag."""
        return bool(self.reaudit_records)

    def as_dict(self) -> dict[str, Any]:
        return {
            "node": self.rel,
            "type": self.type,
            "title": self.title,
            "description": self.description,
            "tags": self.tags,
            "scope": self.scope,
            "timestamp": self.timestamp,
            "resource": self.resource,
            "basis": self.basis,
            "generated": self.generated.to_dict() if self.generated else None,
            "sources": self.sources,
            "verified": [event.to_dict() for event in self.verified],
            "verified_at": self.verified_at,
            "trust_tier": trust_tier(self),
        }


def scope_from_heading(heading: str) -> str | None:
    """Map a section heading such as ``## Gotchas / Anti-Pitfalls`` to a scope."""
    value = heading.casefold()
    if not value:
        return None
    for scope, needles in _SCOPE_HEADING_PATTERNS:
        if any(needle in value for needle in needles):
            return scope
    return None


def tokenize(text: str) -> list[str]:
    """Deterministic, dependency-free tokenizer for relevance scoring."""
    return _TOKEN_RE.findall(text.casefold())


def relevance(query_tokens: set[str] | list[str] | tuple[str, ...],
              text: str) -> float:
    """``|Q ∩ Tokens(text)| / |Q|``; 1.0 for an empty query."""
    wanted = set(query_tokens)
    if not wanted:
        return 1.0
    return len(wanted & set(tokenize(text))) / len(wanted)


def scope_of(meta: dict[str, Any]) -> str:
    """Classify a node into one of the traversal scope weights."""
    explicit = meta.get("scope")
    if isinstance(explicit, str) and explicit.casefold() in SCOPE_WEIGHTS:
        return explicit.casefold()

    type_name = str(meta.get("type") or "").casefold()
    tags = {str(tag).casefold() for tag in (meta.get("tags") or [])
            if isinstance(meta.get("tags"), list)}
    haystack = type_name + " " + " ".join(tags)

    if "gotcha" in haystack:
        return "gotchas"
    if "synerg" in haystack:
        return "synergistic"
    if "workflow" in haystack or "procedure" in haystack:
        return "workflow"
    return "taxonomy"


def parse_event_at(value: Any) -> tuple[str, str]:
    """Validate and normalize an ``event_at`` value to ``(iso_str, precision)``.

    Accepted precisions are ``year``, ``month``, ``day``, and timezone-aware
    ``datetime``. Precision is never padded or inferred.
    """
    if isinstance(value, bool):
        raise ValueError("event_at must be a string or null, not bool")
    if isinstance(value, int):
        if 1000 <= value <= 9999:
            return f"{value:04d}", "year"
        raise ValueError(
            f"invalid event_at integer: {value!r} "
            "(expected a quoted 4-digit year string)"
        )
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(
                f"event_at datetime must include timezone: {value!r}"
            )
        return value.isoformat(), "datetime"
    if isinstance(value, date):
        return value.isoformat(), "day"
    if not isinstance(value, str):
        raise ValueError(
            f"event_at must be a string or null, got {type(value).__name__}"
        )
    if not value or not value.strip():
        raise ValueError(
            "event_at cannot be empty (omit the key or use null if unknown)"
        )
    cleaned = value.strip()
    match = _EVENT_YEAR_RE.match(cleaned)
    if match:
        if int(match.group(1)) == 0:
            raise ValueError(f"invalid event_at year: {value!r}")
        return cleaned, "year"
    match = _EVENT_MONTH_RE.match(cleaned)
    if match:
        year_num, month_num = int(match.group(1)), int(match.group(2))
        if year_num == 0 or not (1 <= month_num <= 12):
            raise ValueError(f"invalid event_at month: {value!r}")
        return cleaned, "month"
    if _EVENT_DAY_RE.match(cleaned):
        try:
            date.fromisoformat(cleaned)
        except ValueError as exc:
            raise ValueError(f"invalid event_at date: {value!r}") from exc
        return cleaned, "day"
    if _EVENT_DATETIME_RE.match(cleaned):
        try:
            parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid event_at datetime: {value!r}") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(
                f"event_at datetime must include timezone: {value!r}"
            )
        return cleaned, "datetime"
    raise ValueError(f"invalid event_at value: {value!r}")


def resolve_relation_target(target: str) -> str | None:
    """Validate and normalize a ``relations[].target`` reference.

    Accepts a KB-root-relative POSIX path (e.g. ``concepts/note.md``) or a
    bare note ID. Rejects external URLs, absolute paths, and parent escapes.
    The target does not need to exist on disk.
    """
    if not isinstance(target, str):
        return None
    raw = target.strip()
    if not raw:
        return None
    if bool(_SCHEME_RE.match(raw)) or raw.startswith("//"):
        return None
    clean = unquote(raw.split("#", 1)[0].split("?", 1)[0]).strip()
    if not clean:
        return None
    if bool(_SCHEME_RE.match(clean)) or clean.startswith("//"):
        return None
    if clean.startswith("/") or clean.startswith("\\") or re.match(
        r"^[A-Za-z]:", clean
    ):
        return None
    candidate = posixpath.normpath(clean)
    if candidate in ("", ".", "..") or candidate.startswith("../"):
        return None
    if candidate.startswith("/") or re.match(r"^[A-Za-z]:", candidate):
        return None
    return candidate


def _validate_event_at_field(value: Any, label: str, errors: list[str]) -> None:
    if value is None:
        return
    try:
        parse_event_at(value)
    except ValueError as exc:
        errors.append(f"invalid {label}: {exc}")


def _validate_relations_field(value: Any, errors: list[str]) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        errors.append("relations must be a list of mappings")
        return
    for idx, item in enumerate(value):
        prefix = f"relations[{idx}]"
        if not isinstance(item, Mapping):
            errors.append(f"{prefix} must be a mapping")
            continue
        rel_val = item.get("rel")
        if not isinstance(rel_val, str) or not rel_val.strip():
            errors.append(f"{prefix}.rel must be a non-empty string")
        target_val = item.get("target")
        if not isinstance(target_val, str) or not target_val.strip():
            errors.append(f"{prefix}.target must be a non-empty string")
        elif resolve_relation_target(target_val) is None:
            errors.append(f"{prefix}.target is invalid: {target_val!r}")
        if "event_at" in item and item["event_at"] is not None:
            _validate_event_at_field(item["event_at"], f"{prefix}.event_at", errors)
        if "tags" in item and item["tags"] is not None:
            tags_val = item["tags"]
            if (
                not isinstance(tags_val, list)
                or not all(isinstance(t, str) and t.strip() for t in tags_val)
            ):
                errors.append(f"{prefix}.tags must be a list of non-empty strings")


def validate_meta_warnings(meta: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Return non-fatal metadata warnings as ``(rule_id, message)`` pairs.

    Emits ``M1`` for known synonym keys of ``event_at`` / ``relations`` and
    ``M2`` for unquoted ``int`` / ``date`` / ``datetime`` values in
    ``event_at``.
    """
    if not isinstance(meta, Mapping):
        return []
    warnings: list[tuple[str, str]] = []
    for key in meta:
        canonical = SYNONYM_KEY_MAP.get(key)
        if canonical is not None:
            warnings.append((
                "M1",
                f"[M1] synonym key {key!r} should use canonical key {canonical!r}",
            ))
    _check_event_at_m2(meta.get("event_at"), "event_at", warnings)
    relations = meta.get("relations")
    if isinstance(relations, list):
        for idx, item in enumerate(relations):
            if isinstance(item, Mapping) and "event_at" in item:
                _check_event_at_m2(
                    item["event_at"], f"relations[{idx}].event_at", warnings
                )
    return warnings


def _check_event_at_m2(
    value: Any,
    label: str,
    warnings: list[tuple[str, str]],
) -> None:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, (int, date, datetime)):
        try:
            parse_event_at(value)
        except ValueError:
            return
        warnings.append((
            "M2",
            f"[M2] quote {label} as a string (got {type(value).__name__}: {value!r})",
        ))


def validate_meta(meta: dict[str, Any]) -> list[str]:
    """Return human-readable OKF metadata errors (empty when valid)."""
    errors: list[str] = []
    if not isinstance(meta, dict):
        return ["frontmatter must be a mapping"]

    type_value = meta.get("type")
    if not isinstance(type_value, str) or not type_value.strip():
        errors.append("missing required field: type")

    for key in ("title", "description", "resource", "timestamp"):
        value = meta.get(key)
        if value is not None and not isinstance(value, str):
            errors.append(f"{key} must be a string")

    tags = meta.get("tags")
    if tags is not None:
        if not isinstance(tags, list) or not all(
                isinstance(tag, str) for tag in tags):
            errors.append("tags must be a list of strings")

    timestamp = meta.get("timestamp")
    if isinstance(timestamp, str) and timestamp:
        try:
            datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            errors.append(f"invalid timestamp: {timestamp}")

    scope = meta.get("scope")
    if scope is not None:
        if not isinstance(scope, str) or scope.casefold() not in SCOPE_WEIGHTS:
            errors.append(f"unknown scope: {scope}")

    basis = meta.get("basis")
    if basis is not None:
        if not isinstance(basis, str):
            errors.append(f"invalid basis: {basis}")

    sources = meta.get("sources")
    if sources is not None:
        if not isinstance(sources, list):
            errors.append("sources must be a list of strings or mappings")
        else:
            for item in sources:
                if isinstance(item, str):
                    try:
                        parse_source_entry(item)
                    except ValueError as exc:
                        errors.append(f"invalid source entry: {exc}")
                elif isinstance(item, Mapping):
                    try:
                        SourceRecord.from_mapping(item)
                    except ValueError as exc:
                        errors.append(f"invalid source entry: {exc}")
                    else:
                        for ext_key in ("x-okfkb-issued", "x-okfkb-retrieved"):
                            if ext_key in item and item[ext_key] is not None:
                                ext_val = item[ext_key]
                                if (
                                    not isinstance(ext_val, str)
                                    or not _is_valid_iso_date(ext_val)
                                ):
                                    errors.append(f"invalid {ext_key}: {ext_val}")
                        if "x-okfkb-genre" in item and item["x-okfkb-genre"] is not None:
                            genre_val = item["x-okfkb-genre"]
                            if (
                                not isinstance(genre_val, str)
                                or genre_val not in GENRE_VALUES
                            ):
                                errors.append(
                                    f"invalid x-okfkb-genre: {genre_val} "
                                    f"(expected one of {GENRE_VALUES})"
                                )
                else:
                    errors.append("sources items must be strings or mappings")

    generated = meta.get("generated")
    if generated is not None:
        try:
            ProvenanceEvent.from_mapping(generated)
        except ValueError as exc:
            errors.append(f"invalid generated event: {exc}")

    verified = meta.get("verified")
    if verified is not None:
        if isinstance(verified, Mapping):
            verified_items: list[Any] = [verified]
        elif isinstance(verified, list):
            verified_items = verified
        else:
            errors.append("verified must be a mapping or list of mappings")
            verified_items = []
        for item in verified_items:
            try:
                ProvenanceEvent.from_mapping(item)
            except ValueError as exc:
                errors.append(f"invalid verified event: {exc}")

    verified_at = meta.get("verified_at")
    if verified_at is not None:
        if (not isinstance(verified_at, str)
                or not _is_valid_iso_date(verified_at)):
            errors.append(f"invalid verified_at: {verified_at}")

    x_verified_at = meta.get("x-okfkb-verified-at")
    if x_verified_at is not None:
        if (not isinstance(x_verified_at, str)
                or not _is_valid_iso_date(x_verified_at)):
            errors.append(f"invalid x-okfkb-verified-at: {x_verified_at}")

    _validate_event_at_field(meta.get("event_at"), "event_at", errors)
    _validate_relations_field(meta.get("relations"), errors)
    _validate_domain_field(meta.get("x-okfkb-domain"), errors)
    _validate_needs_reaudit_field(meta.get("x-okfkb-needs-reaudit"), errors)
    return errors


def _validate_domain_field(value: Any, errors: list[str]) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        errors.append("x-okfkb-domain must be a mapping")
        return
    category = value.get("category")
    if category is not None and not isinstance(category, str):
        errors.append("x-okfkb-domain.category must be a string")
    for list_key in ("chemical_symbols", "excluded_elements", "negated_conditions"):
        raw_list = value.get(list_key)
        if raw_list is not None:
            if (
                not isinstance(raw_list, list)
                or not all(isinstance(item, str) and item.strip() for item in raw_list)
            ):
                errors.append(
                    f"x-okfkb-domain.{list_key} must be a list of non-empty strings"
                )
    is_negated = value.get("is_negated")
    if is_negated is not None and not isinstance(is_negated, bool):
        errors.append("x-okfkb-domain.is_negated must be a boolean")
    specs = value.get("quantitative_specs")
    if specs is not None:
        if not isinstance(specs, list):
            errors.append("x-okfkb-domain.quantitative_specs must be a list of mappings")
        else:
            for idx, entry in enumerate(specs):
                prefix = f"x-okfkb-domain.quantitative_specs[{idx}]"
                if not isinstance(entry, Mapping):
                    errors.append(f"{prefix} must be a mapping")
                    continue
                metric = entry.get("metric")
                if not isinstance(metric, str) or not metric.strip():
                    errors.append(f"{prefix}.metric must be a non-empty string")
                condition = entry.get("condition")
                if not isinstance(condition, str) or not condition.strip():
                    errors.append(f"{prefix}.condition must be a non-empty string")


def _validate_needs_reaudit_field(value: Any, errors: list[str]) -> None:
    if value is None or isinstance(value, bool):
        return
    if not isinstance(value, list):
        errors.append("x-okfkb-needs-reaudit must be a boolean or list of mappings")
        return
    for idx, entry in enumerate(value):
        prefix = f"x-okfkb-needs-reaudit[{idx}]"
        if not isinstance(entry, Mapping):
            errors.append(f"{prefix} must be a mapping")
            continue
        for str_key in ("parent", "reason", "at"):
            if str_key in entry and entry[str_key] is not None:
                if not isinstance(entry[str_key], str):
                    errors.append(f"{prefix}.{str_key} must be a string")


def extract_links(body: str, source_rel: str) -> list[Link]:
    """Extract non-image Markdown links, ignoring fenced blocks and code.

    Each link remembers its nearest heading and the nearest recognised
    standard section scope (e.g. ``Gotchas / Anti-Pitfalls``).  Deeper
    subheadings inherit an outer recognised scope.
    """
    links: list[Link] = []
    fence: str | None = None
    stack: list[tuple[int, str, str | None]] = []
    for number, line in enumerate(body.splitlines(), start=1):
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence):
                fence = None
            continue
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = stripped[:3]
            continue

        heading = _ANY_HEADING_RE.match(stripped)
        if heading:
            level = len(heading.group(1))
            text = heading.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, text, scope_from_heading(text)))

        current_heading = next(
            (text for _, text, _ in reversed(stack)
             if not is_transparent_heading(text)),
            "",
        )
        section_scope = next(
            (scope for _, _, scope in reversed(stack) if scope), None)

        for match in _LINK_RE.finditer(_INLINE_CODE_RE.sub("", line)):
            target = match.group(2).strip()
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1].strip()
            if not target or target.startswith("#"):
                continue
            external = bool(_SCHEME_RE.match(target)) or target.startswith("//")
            if external:
                continue  # relative links only: they are the graph edges
            anchor = match.group(1)
            context = " ".join(part for part in
                               (anchor, current_heading, line.strip()) if part)
            links.append(Link(
                text=anchor, target=target, line=number,
                resolved=resolve_link(source_rel, target), external=False,
                heading=current_heading, section_scope=section_scope,
                context=context,
            ))
    return links


def find_wikilinks(body: str) -> list[tuple[int, str]]:
    """Find unsupported ``[[WikiLink]]`` / ``![[embed]]`` syntax.

    The canonical OKF link form is a relative Markdown link.  This helper lets
    validation warn instead of silently ignoring links written in Obsidian's
    vault-wide syntax (also inside fenced code blocks, which are skipped).
    """
    found: list[tuple[int, str]] = []
    fence: str | None = None
    for number, line in enumerate(body.splitlines(), start=1):
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence):
                fence = None
            continue
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = stripped[:3]
            continue
        for match in _WIKILINK_RE.finditer(_INLINE_CODE_RE.sub("", line)):
            found.append((number, match.group(0)))
    return found


def extract_sections(body: str) -> list[Section]:
    """Split Markdown into heading sections, ignoring fenced code blocks."""
    sections: list[Section] = []
    stack: list[tuple[int, str, str | None]] = []
    heading, level, scope = "", 0, None
    buffer: list[str] = []
    fence: str | None = None

    def flush() -> None:
        if heading or buffer:
            sections.append(Section(heading=heading, level=level,
                                    text="\n".join(buffer).strip("\n"),
                                    scope=scope))

    for line in body.splitlines():
        stripped = line.lstrip()
        if fence:
            buffer.append(line)
            if stripped.startswith(fence):
                fence = None
            continue
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = stripped[:3]
            buffer.append(line)
            continue
        match = _ANY_HEADING_RE.match(stripped)
        if match:
            flush()
            buffer = []
            level = len(match.group(1))
            heading = match.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading, scope_from_heading(heading)))
            scope = next((item[2] for item in reversed(stack) if item[2]), None)
        else:
            buffer.append(line)
    flush()
    return sections


def resolve_link(source_rel: str, target: str) -> str | None:
    """Resolve ``target`` relative to ``source_rel`` inside the wiki root.

    Returns a POSIX relative path, or ``None`` when the link escapes the root
    (or is absolute). The target file does not have to exist.
    """
    clean = unquote(target.split("#", 1)[0].split("?", 1)[0]).strip()
    if not clean:
        return None
    if clean.startswith("/"):
        candidate = posixpath.normpath(clean.lstrip("/"))
    else:
        candidate = posixpath.normpath(
            posixpath.join(posixpath.dirname(source_rel), clean))
    if candidate in ("", ".", "..") or candidate.startswith("../"):
        return None
    if candidate.startswith("/") or re.match(r"^[A-Za-z]:", candidate):
        return None
    return candidate


def load_concept(path: str | Path, root: str | Path) -> Concept:
    """Load and parse one Markdown file as an OKF concept."""
    path = Path(path)
    root = Path(root)
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise FrontmatterError(f"{path} is outside the wiki root") from exc
    text = path.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    return Concept(path=path, rel=rel, meta=meta, body=body,
                   links=extract_links(body, rel))


def iter_concepts(
    root: str | Path,
    *,
    errors: list[tuple[str, str]] | None = None,
) -> list[Concept]:
    """Return all concept nodes under ``root``, sorted by relative path.

    Files with malformed frontmatter are skipped; if ``errors`` is provided,
    ``(rel, message)`` pairs are appended to it.
    """
    root = Path(root)
    concepts: list[Concept] = []
    if not root.exists():
        return concepts
    for path in sorted(root.rglob("*.md")):
        rel = path.relative_to(root).as_posix()
        if is_special(rel):
            continue
        try:
            concepts.append(load_concept(path, root))
        except FrontmatterError as exc:
            if errors is not None:
                errors.append((rel, str(exc)))
    return concepts


def write_concept(path: str | Path, meta: dict[str, Any],
                  body: str = "") -> Path:
    """Atomically write a concept document (PID-scoped ``.tmp`` + ``os.replace``)."""
    target = Path(path)
    _atomic_write(target, dump_document(meta, body))
    return target


def is_special(rel: str) -> bool:
    parts = rel.split("/")
    if any(part.startswith(".") or part == "__pycache__" for part in parts):
        return True
    return parts[-1] in SPECIAL_FILES or bool(_INDEX_RE.match(parts[-1]))
