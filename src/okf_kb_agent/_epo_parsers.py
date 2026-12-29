"""Exceptions, data models, and JSON/XML response parsers for EPO OPS."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ._common import OkfError

__all__ = [
    "EpoApiError",
    "EpoCredentialsError",
    "EpoError",
    "EpoOfflineError",
    "PublicationRef",
    "SearchResult",
    "parse_biblio",
    "parse_family",
    "parse_ops_claims",
    "parse_search",
    "publication_from_ref",
    "walk",
]

class EpoError(OkfError):
    """Base class for EPO client errors."""


class EpoCredentialsError(EpoError):
    """OPS credentials are missing or unusable."""


class EpoOfflineError(EpoError):
    """A network request was required but the client is in offline mode."""


class EpoApiError(EpoError):
    """An EPO endpoint returned an error or an unparsable response."""

    def __init__(self, message: str, *, status: int | None = None,
                 url: str | None = None, body: str | None = None):
        super().__init__(message)
        self.status = status
        self.url = url
        self.body = body


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _text(value: Any) -> str | None:
    """Return the ``$`` text of an OPS/EPO exchange node, recursively if needed."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if isinstance(value.get("$"), str):
            return value["$"]
        for key in ("name", "text", "doc-number", "country", "kind", "date"):
            if key in value:
                got = _text(value[key])
                if got:
                    return got
    return None


def _flatten_text(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        if isinstance(value.get("$"), str):
            out.append(value["$"])
        for key, v in value.items():
            if key != "$":
                out.extend(_flatten_text(v))
    elif isinstance(value, list):
        for v in value:
            out.extend(_flatten_text(v))
    return out


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _clean_space(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def walk(node: Any, key: str = "ops:publication-reference") -> list[Any]:
    """Recursively collect values stored under a (namespaced) tag name."""
    out: list[Any] = []
    if isinstance(node, Mapping):
        if key in node:
            out.append(node[key])
        for value in node.values():
            out.extend(walk(value, key))
    elif isinstance(node, list):
        for value in node:
            out.extend(walk(value, key))
    return out






@dataclass(frozen=True)
class PublicationRef:
    country: str
    number: str
    kind: str | None = None
    date: str | None = None
    family_id: str | None = None

    @property
    def docdb(self) -> str:
        if self.kind:
            return f"{self.country}.{self.number}.{self.kind}"
        return f"{self.country}.{self.number}"

    @property
    def epodoc(self) -> str:
        return f"{self.country}{self.number}"

    def as_dict(self) -> dict[str, Any]:
        return {"country": self.country, "number": self.number,
                "kind": self.kind, "date": self.date,
                "family_id": self.family_id, "docdb": self.docdb,
                "epodoc": self.epodoc}


@dataclass
class SearchResult:
    query: str
    total_count: int | None
    publications: list[PublicationRef]
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def docdbs(self) -> list[str]:
        return [p.docdb for p in self.publications]

    def as_dict(self) -> dict[str, Any]:
        return {"query": self.query, "total_count": self.total_count,
                "publications": [p.as_dict() for p in self.publications]}


def _world(data: Mapping[str, Any]) -> Mapping[str, Any]:
    node = data.get("ops:world-patent-data")
    return node if isinstance(node, Mapping) else data


def _first_docid(ref: Mapping[str, Any]) -> tuple[Mapping[str, Any], str | None]:
    docids = _as_list(ref.get("document-id"))
    if not docids:
        return {}, None
    for docid in docids:
        if isinstance(docid, Mapping) and docid.get("@document-id-type") == "docdb":
            return docid, "docdb"
    docid = docids[0]
    return (docid, docid.get("@document-id-type")) if isinstance(docid, Mapping) else ({}, None)


def publication_from_ref(ref: Mapping[str, Any]) -> PublicationRef | None:
    """Convert an OPS ``publication-reference``/family member into a ref."""
    docid, _ = _first_docid(ref)
    country = _text(docid.get("country"))
    number = _text(docid.get("doc-number"))
    if not country or not number:
        return None
    return PublicationRef(
        country=country.upper(),
        number=number,
        kind=_text(docid.get("kind")),
        date=_text(docid.get("date")),
        family_id=ref.get("@family-id"),
    )


def _search_block(world: Mapping[str, Any]) -> Mapping[str, Any]:
    for key in ("ops:biblio-search", "ops:search-result", "ops:patent-family"):
        block = world.get(key)
        if isinstance(block, Mapping):
            return block
    return world


def parse_search(data: Mapping[str, Any], query: str = "") -> SearchResult:
    """Parse an OPS search/family response into a stable result object."""
    if not isinstance(data, Mapping):
        raise EpoApiError("OPS search response is not a JSON object")
    world = _world(data)
    block = _search_block(world)

    total: int | None = None
    for node in (block, world):
        if isinstance(node, Mapping) and node.get("@total-result-count") is not None:
            try:
                total = int(str(node["@total-result-count"]))
            except ValueError:
                total = None
            break

    containers: list[Mapping[str, Any]] = [block, world]
    results: list[Mapping[str, Any]] = []
    for container in containers:
        sr = container.get("ops:search-result")
        if isinstance(sr, Mapping):
            results.extend(_as_list(sr.get("ops:publication-reference")))
        results.extend(_as_list(container.get("ops:publication-reference")))
        results.extend(_as_list(container.get("ops:family-member")))
    pubs: list[PublicationRef] = []
    seen: set[str] = set()
    for ref in results:
        if not isinstance(ref, Mapping):
            continue
        pub = publication_from_ref(ref)
        if pub and pub.docdb not in seen:
            seen.add(pub.docdb)
            pubs.append(pub)
    return SearchResult(query=query, total_count=total, publications=pubs, raw=dict(data))


def _party_names(parties: Mapping[str, Any], group: str, item: str) -> list[str]:
    container = parties.get(group) if isinstance(parties, Mapping) else None
    if not isinstance(container, Mapping):
        return []
    names: list[str] = []
    for entry in _as_list(container.get(item)):
        if not isinstance(entry, Mapping):
            continue
        raw = entry.get(f"{item}-name") or entry.get("name")
        name = _text(raw)
        if name:
            names.append(_clean_space(name))
    return list(dict.fromkeys(names))


def parse_biblio(data: Mapping[str, Any], *, include_raw: bool = False) -> dict[str, Any]:
    """Normalise an OPS ``biblio`` response.

    Backwards-compatible keys used by the original iteration scripts:
    ``title``, ``applicants``, ``inventors``, ``priority``. Extra keys are
    ``family_id``, ``country``, ``number``, ``kind`` and ``publication_date``.
    """
    if not isinstance(data, Mapping):
        return {}
    world = _world(data)
    docs = _as_list(world.get("exchange-documents"))
    ex: Mapping[str, Any] = {}
    if docs:
        first = docs[0]
        if isinstance(first, Mapping):
            exs = _as_list(first.get("exchange-document"))
            ex = exs[0] if exs and isinstance(exs[0], Mapping) else first
    if not ex:
        return {}

    bd = ex.get("bibliographic-data")
    bd = bd if isinstance(bd, Mapping) else {}
    title_node = bd.get("invention-title") or ex.get("invention-title")
    titles = [t for t in (_text(x) for x in _as_list(title_node)) if t]
    if titles:
        # Prefer English when multiple languages are returned.
        english = [t for x in _as_list(title_node) if isinstance(x, Mapping)
                   and str(x.get("@lang", "")).lower() == "en"
                   for t in [_text(x)] if t]
        title = (english or titles)[0]
    else:
        title = ""

    parties = bd.get("parties") or ex.get("parties")
    parties = parties if isinstance(parties, Mapping) else {}
    pub_ref = bd.get("publication-reference") or ex.get("publication-reference")
    pub_ref = pub_ref if isinstance(pub_ref, Mapping) else {}
    pub_docid, _ = _first_docid(pub_ref)
    country = _text(pub_docid.get("country")) or ex.get("@country")
    number = _text(pub_docid.get("doc-number")) or ex.get("@doc-number")
    kind = _text(pub_docid.get("kind")) or ex.get("@kind")
    pub_date = _text(pub_docid.get("date"))

    priority_ids: list[str] = []
    prio = bd.get("priority-claims") or bd.get("priority-claim")
    if isinstance(prio, Mapping):
        prio = prio.get("priority-claim") or prio
    for claim in _as_list(prio):
        if not isinstance(claim, Mapping):
            continue
        docid, _ = _first_docid(claim)
        cc = _text(docid.get("country"))
        num = _text(docid.get("doc-number"))
        kd = _text(docid.get("kind"))
        dt = _text(docid.get("date"))
        if num:
            priority_ids.append("".join(x for x in (cc, num, kd, dt) if x))

    rec: dict[str, Any] = {
        "title": title,
        "applicants": _party_names(parties, "applicants", "applicant"),
        "inventors": _party_names(parties, "inventors", "inventor"),
        "priority": "; ".join(dict.fromkeys(priority_ids))[:500],
        "family_id": ex.get("@family-id"),
        "country": country,
        "number": number,
        "kind": kind,
        "publication_date": pub_date,
    }
    if include_raw:
        rec["raw"] = data
    return rec


def parse_family(data: Mapping[str, Any]) -> list[PublicationRef]:
    """Return the publication references of an OPS patent-family response."""
    if not isinstance(data, Mapping):
        return []
    world = _world(data)
    family = world.get("ops:patent-family")
    family = family if isinstance(family, Mapping) else world
    refs: list[Mapping[str, Any]] = []
    for member in _as_list(family.get("ops:family-member")):
        if not isinstance(member, Mapping):
            continue
        for pr in _as_list(member.get("publication-reference")):
            if isinstance(pr, Mapping):
                refs.append(pr)
    if not refs:
        for ref in _as_list(family.get("ops:publication-reference")):
            if isinstance(ref, Mapping):
                refs.append(ref)
    out: list[PublicationRef] = []
    seen: set[str] = set()
    for ref in refs:
        pub = publication_from_ref(ref)
        if pub and pub.docdb not in seen:
            seen.add(pub.docdb)
            out.append(pub)
    return out


def parse_ops_claims(data: Mapping[str, Any]) -> list[str]:
    """Extract claim texts from an OPS ``claims``/``fulltext`` JSON response."""
    if not isinstance(data, Mapping):
        return []
    world = _world(data)

    def claims_from_node(claims_node: Any) -> list[str]:
        out: list[str] = []
        for container in _as_list(claims_node):
            if not isinstance(container, Mapping):
                continue
            claim_nodes = container.get("claim")
            if claim_nodes is not None:
                for claim in _as_list(claim_nodes):
                    if not isinstance(claim, Mapping):
                        continue
                    fragments = _as_list(claim.get("claim-text"))
                    if fragments:
                        # OPS sometimes flattens every claim into one <claim>
                        # node, with one <claim-text> per claim. Start a new
                        # claim when a fragment begins with a claim number;
                        # otherwise treat it as a continuation.
                        claim_out: list[str] = []
                        for fragment in fragments:
                            text = _clean_space(" ".join(_flatten_text(fragment)))
                            if not text:
                                continue
                            if not claim_out or re.match(r"^\d+\s*[.)]", text):
                                claim_out.append(text)
                            else:
                                claim_out[-1] += " " + text
                        out.extend(claim_out)
                    else:
                        texts = _flatten_text(claim)
                        if texts:
                            out.append(_clean_space(" ".join(texts)))
            else:
                # Some responses expose claim-text directly under <claims>.
                texts = _flatten_text(container)
                if texts:
                    out.append(_clean_space(" ".join(texts)))
        return out

    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                if key.rsplit(":", 1)[-1] == "claims":
                    found.extend(claims_from_node(value))
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(world)
    return list(dict.fromkeys(c for c in found if c))


