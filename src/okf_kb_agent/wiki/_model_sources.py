"""OKF source entries, provenance events, format constants, and trust-tier derivation."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .model import Concept

__all__ = [
    "BASIS_VALUES",
    "EXPORT_FORMAT_VERSIONS",
    "EXPORT_SCOPES",
    "GENRE_VALUES",
    "KNOWN_SOURCE_KINDS",
    "NEWS_SOURCE_KINDS",
    "OKF_FORMAT_VERSION",
    "SCOPE_WEIGHTS",
    "SOURCE_ATTR_KEYS",
    "SUPPORTED_OKF_VERSIONS",
    "TRANSPARENT_HEADINGS",
    "WEB_SOURCE_KINDS",
    "ProvenanceEvent",
    "SourceEntry",
    "SourceRecord",
    "coerce_source_entry",
    "is_transparent_heading",
    "parse_source_entry",
    "resolve_source_genre",
    "source_entry_from_mapping",
    "trust_tier",
]

OKF_FORMAT_VERSION = "0.3"
SUPPORTED_OKF_VERSIONS: tuple[str, ...] = ("0.2", "0.3")

# Legacy/opt-in heuristic weights for weighted graph traversal (WikiGraph.traverse).
# Unweighted structural traversal (`okf neighbors`) does not use these weights.
SCOPE_WEIGHTS: dict[str, float] = {
    "taxonomy": 1.0,
    "workflow": 1.2,
    "synergistic": 1.5,
    "gotchas": 2.0,
}

BASIS_VALUES: tuple[str, ...] = ("external", "model", "mixed", "ops-record")

KNOWN_SOURCE_KINDS: tuple[str, ...] = (
    "patent-biblio",
    "patent-claims",
    "patent-legal",
    "patent-family",
    "paper",
    "preprint",
    "datasheet",
    "product-page",
    "press-release",
    "standard",
    "news",
    "web",
    "manual",
    "ops-record",
    "local-file",
    "computational-screening",
)

WEB_SOURCE_KINDS: tuple[str, ...] = (
    "datasheet",
    "product-page",
    "press-release",
    "standard",
    "news",
    "web",
    "manual",
)

NEWS_SOURCE_KINDS: tuple[str, ...] = (
    "press-release",
    "news",
)

GENRE_VALUES: tuple[str, ...] = ("paper", "patent", "web", "other")

EXPORT_FORMAT_VERSIONS: tuple[int, ...] = (1, 2, 3)
EXPORT_SCOPES: tuple[str, ...] = ("all", "concepts", "patents")

SOURCE_ATTR_KEYS: tuple[str, ...] = (
    "issued",
    "retrieved",
    "via",
    "snapshot",
    "genre",
)

TRANSPARENT_HEADINGS: tuple[str, ...] = (
    "一般知識（未検証）",
    "general knowledge (unverified)",
    "出典に基づく整理",
    "based on sources",
)

_ISO_DATE_STRICT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ARXIV_RESOURCE_RE = re.compile(
    r"^https?://arxiv\.org/(?:abs|pdf)/([^\s/?#]+?)(?:\.pdf)?(?:[?#].*)?$",
    re.IGNORECASE,
)
_DOI_RESOURCE_RE = re.compile(
    r"^https?://(?:dx\.)?doi\.org/(.+)$",
    re.IGNORECASE,
)
_PATENT_RESOURCE_RE = re.compile(
    r"^https?://patents\.google\.com/patent/([^/?#]+)",
    re.IGNORECASE,
)


def _infer_kind_from_resource(resource: str, item: Mapping[str, Any]) -> str:
    """Infer a source ``kind`` from a v0.3 ``resource`` string and extensions."""
    if "x-okfkb-snapshot" in item and not resource.startswith(("http://", "https://")):
        return "ops-record"
    if _ARXIV_RESOURCE_RE.match(resource):
        return "preprint"
    if _DOI_RESOURCE_RE.match(resource):
        return "paper"
    if _PATENT_RESOURCE_RE.match(resource):
        return "patent-biblio"
    if resource.startswith(("http://", "https://")):
        return "web"
    return "ops-record"


def source_entry_from_mapping(
    raw: Mapping[str, Any],
    *,
    normalize_id: bool = False,
) -> SourceEntry:
    """Convert a v0.3 ``sources`` entry mapping into a :class:`SourceEntry`.

    When ``normalize_id`` is ``False`` (validation/evidence lookup), ``id`` and
    ``raw`` preserve the verbatim ``resource`` string and empty
    ``x-okfkb-snapshot`` values are retained so validation can report invalid
    keys. When ``normalize_id`` is ``True`` (legacy-keyed export), ``id`` is
    normalized to ``arXiv:<id>``, bare DOI, or patent publication number.
    """
    if not isinstance(raw, Mapping):
        raise ValueError("source entry mapping must be a mapping")
    resource = raw.get("resource")
    if not isinstance(resource, str) or not resource.strip():
        raise ValueError("structured source entry missing required 'resource'")
    res = resource.strip()

    raw_kind = raw.get("x-okfkb-kind")
    kind = (
        raw_kind.strip()
        if isinstance(raw_kind, str) and raw_kind.strip()
        else _infer_kind_from_resource(res, raw)
    )

    if normalize_id:
        m_arx = _ARXIV_RESOURCE_RE.match(res)
        m_doi = _DOI_RESOURCE_RE.match(res)
        m_pat = _PATENT_RESOURCE_RE.match(res)
        if m_arx:
            entry_id = f"arXiv:{m_arx.group(1)}"
        elif m_doi:
            entry_id = m_doi.group(1)
        elif m_pat:
            entry_id = m_pat.group(1)
        else:
            entry_id = res
    else:
        entry_id = res

    attrs: dict[str, str] = {}
    for key in SOURCE_ATTR_KEYS:
        ext_val = raw.get(f"x-okfkb-{key}")
        if isinstance(ext_val, str):
            val = ext_val.strip()
            if val or (not normalize_id and key == "snapshot"):
                attrs[key] = val

    if normalize_id:
        raw_str = raw.get("x-okfkb-raw")
        raw_repr = (
            raw_str
            if isinstance(raw_str, str) and raw_str
            else f"{kind}:{entry_id}"
        )
    else:
        raw_repr = res

    return SourceEntry(kind=kind, id=entry_id, attrs=attrs, raw=raw_repr)


def coerce_source_entry(
    item: Any,
    *,
    normalize_id: bool = False,
) -> SourceEntry | None:
    """Convert a legacy string or v0.3 mapping source into a :class:`SourceEntry`."""
    if isinstance(item, str):
        try:
            return parse_source_entry(item)
        except ValueError:
            return None
    if isinstance(item, Mapping):
        try:
            return source_entry_from_mapping(item, normalize_id=normalize_id)
        except ValueError:
            return None
    return None


def is_transparent_heading(heading: str) -> bool:
    """Return True when ``heading`` is an epistemic modifier heading."""
    cleaned = heading.strip().casefold()
    return cleaned in TRANSPARENT_HEADINGS


@dataclass(frozen=True)
class SourceEntry:
    kind: str
    id: str
    attrs: dict[str, str]
    raw: str


@dataclass(frozen=True)
class SourceRecord:
    """Structured OKF v0.3 ``sources`` entry preserving all keys verbatim."""

    resource: str
    id: str | None = None
    title: str | None = None
    extensions: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> SourceRecord:
        """Build a :class:`SourceRecord` from a frontmatter mapping."""
        if not isinstance(data, Mapping):
            raise ValueError("source entry mapping must be a mapping")
        raw = dict(data)
        resource = raw.get("resource")
        if not isinstance(resource, str) or not resource.strip():
            raise ValueError(
                "structured source entry missing required 'resource' string")
        entry_id = raw.get("id")
        if entry_id is not None and not isinstance(entry_id, str):
            raise ValueError("source entry 'id' must be a string")
        title = raw.get("title")
        if title is not None and not isinstance(title, str):
            raise ValueError("source entry 'title' must be a string")
        known = {"resource", "id", "title"}
        extensions = {k: v for k, v in raw.items() if k not in known}
        return cls(
            resource=resource,
            id=entry_id,
            title=title,
            extensions=extensions,
            raw=raw,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a dict preserving all keys of this entry verbatim."""
        if self.raw:
            return dict(self.raw)
        out: dict[str, Any] = {}
        if self.id is not None:
            out["id"] = self.id
        out["resource"] = self.resource
        if self.title is not None:
            out["title"] = self.title
        out.update(self.extensions)
        return out


@dataclass(frozen=True)
class ProvenanceEvent:
    """OKF v0.3 ``generated`` or ``verified`` event (``{by, at}``)."""

    by: str
    at: str
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ProvenanceEvent:
        """Build a :class:`ProvenanceEvent` from a ``{by, at}`` mapping."""
        if not isinstance(data, Mapping):
            raise ValueError("provenance event must be a mapping")
        by = data.get("by")
        at = data.get("at")
        if not isinstance(by, str) or not by.strip():
            raise ValueError("provenance event missing required 'by' string")
        if not isinstance(at, str) or not at.strip():
            raise ValueError("provenance event missing required 'at' string")
        extra = {k: v for k, v in data.items() if k not in ("by", "at")}
        return cls(by=by, at=at, extra=extra)

    def to_dict(self) -> dict[str, Any]:
        """Return a dict representation preserving any extra keys."""
        out: dict[str, Any] = {"by": self.by, "at": self.at}
        out.update(self.extra)
        return out


def _is_valid_iso_date(value: str) -> bool:
    if not isinstance(value, str) or not _ISO_DATE_STRICT_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def parse_source_entry(entry: str) -> SourceEntry:
    """Parse and syntax-check one ``sources`` item (raises ValueError)."""
    if not isinstance(entry, str) or not entry.strip():
        raise ValueError("source entry must be a non-empty string")
    tokens = entry.strip().split()
    head = tokens[0]
    if ":" not in head:
        raise ValueError(f"source entry missing '<kind>:<id>': {entry!r}")
    kind, source_id = head.split(":", 1)
    if not kind or not source_id:
        raise ValueError(
            f"source entry must have non-empty kind and id: {entry!r}")
    attrs: dict[str, str] = {}
    for token in tokens[1:]:
        if "=" not in token:
            raise ValueError(
                f"invalid source attribute (expected key=value): {token!r}")
        key, val = token.split("=", 1)
        if key not in SOURCE_ATTR_KEYS:
            raise ValueError(f"unknown source attribute key: {key!r}")
        if key in attrs:
            raise ValueError(f"duplicate source attribute key: {key!r}")
        if not val:
            raise ValueError(
                f"empty value for source attribute {key!r}: {entry!r}")
        if key in ("issued", "retrieved") and not _is_valid_iso_date(val):
            raise ValueError(
                f"invalid ISO date for {key}={val!r} in {entry!r}")
        if key == "genre" and val not in GENRE_VALUES:
            raise ValueError(
                f"invalid source genre {val!r} (expected one of {GENRE_VALUES}) in {entry!r}")
        attrs[key] = val
    return SourceEntry(kind=kind, id=source_id, attrs=attrs,
                       raw=entry.strip())


def resolve_source_genre(entry: SourceEntry) -> str:
    """Resolve effective source genre: explicit ``genre=`` wins over ``kind`` default."""
    explicit = entry.attrs.get("genre")
    if explicit in GENRE_VALUES:
        return explicit
    if entry.kind in ("paper", "preprint"):
        return "paper"
    if entry.kind.startswith("patent-"):
        return "patent"
    if entry.kind in WEB_SOURCE_KINDS:
        return "web"
    return "other"



def _parse_utc_timestamp(value: str) -> datetime | None:
    """Parse an ISO date (as UTC 00:00:00) or ISO timestamp to UTC datetime."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if _ISO_DATE_STRICT_RE.match(text):
        try:
            d = date.fromisoformat(text)
        except ValueError:
            return None
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_provenance_events(
    concept: Concept | Mapping[str, Any],
) -> tuple[ProvenanceEvent | None, list[ProvenanceEvent]]:
    from .model import Concept

    if isinstance(concept, Concept):
        return concept.generated, concept.verified
    gen_raw = concept.get("generated")
    gen: ProvenanceEvent | None = None
    if isinstance(gen_raw, Mapping):
        try:
            gen = ProvenanceEvent.from_mapping(gen_raw)
        except ValueError:
            gen = None
    ver_raw = concept.get("verified")
    if isinstance(ver_raw, Mapping):
        items: list[Any] = [ver_raw]
    elif isinstance(ver_raw, list):
        items = ver_raw
    else:
        items = []
    ver: list[ProvenanceEvent] = []
    for item in items:
        if isinstance(item, Mapping):
            try:
                ver.append(ProvenanceEvent.from_mapping(item))
            except ValueError:
                continue
    return gen, ver


def trust_tier(concept: Concept | Mapping[str, Any]) -> str:
    """Compute OKF v0.3 §5.3 consumer-side trust tier without storing it."""
    generated, verified_events = _extract_provenance_events(concept)
    if not verified_events:
        return "unverified"

    if generated is None:
        current_events = verified_events
    else:
        gen_ts = _parse_utc_timestamp(generated.at)
        if gen_ts is None:
            return "unverified"
        current_events = []
        for ev in verified_events:
            ev_ts = _parse_utc_timestamp(ev.at)
            if ev_ts is not None and ev_ts >= gen_ts:
                current_events.append(ev)

    if not current_events:
        return "unverified"
    if any(ev.by.startswith("human:") for ev in current_events):
        return "human-reviewed"
    return "machine-confirmed"


