"""Deterministic, offline OKF knowledge base JSON exporter (``okf export``)."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .export_filter import filter_export_bundle
from .frontmatter import FrontmatterError, parse_frontmatter
from .model import (
    EXPORT_FORMAT_VERSIONS,
    EXPORT_SCOPES,
    SourceEntry,
    _extract_provenance_events,
    extract_links,
    is_special,
    parse_event_at,
    parse_source_entry,
    resolve_relation_target,
    resolve_source_genre,
    source_entry_from_mapping,
    trust_tier,
)
from .relations_rules import load_relation_rules
from .time_axis import extract_recorded_at

__all__ = [
    "EXPORT_FORMAT_VERSIONS",
    "EXPORT_SCOPES",
    "export_bundle",
    "export_kb",
    "write_export_bundle",
]

_ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_JST = timezone(timedelta(hours=9))
_EPOCH_SENTINEL = "1970-01-01T00:00:00.000000Z"


def _json_safe_copy(value: Any) -> Any:
    """Return a deterministic JSON-safe deep copy of frontmatter metadata."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "isoformat") and callable(value.isoformat):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _json_safe_copy(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe_copy(item) for item in value]
    return str(value)


def _extract_v3_event_at(
    raw_value: Any,
    slug: str,
    add_warning: Any,
    *,
    context: str | None = None,
) -> tuple[str | None, str | None]:
    if raw_value is None:
        return None, None
    try:
        norm, precision = parse_event_at(raw_value)
        return norm, precision
    except ValueError as exc:
        if context:
            add_warning(f"invalid event_at in {slug}: {context} {raw_value!r} ({exc})")
        else:
            add_warning(f"invalid event_at in {slug}: {raw_value!r} ({exc})")
        return None, None


def _extract_v3_relations(
    raw_relations: Any,
    slug: str,
    add_warning: Any,
) -> list[dict[str, Any]]:
    if raw_relations is None:
        return []
    if not isinstance(raw_relations, list):
        add_warning(f"invalid relations in {slug}: must be a list")
        return []
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_relations):
        if not isinstance(entry, Mapping):
            add_warning(f"invalid relation in {slug}: entry {idx} must be a mapping")
            continue
        rel_val = entry.get("rel")
        if not isinstance(rel_val, str) or not rel_val.strip():
            add_warning(f"invalid relation in {slug}: entry {idx} missing non-empty 'rel'")
            continue
        target_val = entry.get("target")
        if not isinstance(target_val, str) or not target_val.strip():
            add_warning(f"invalid relation in {slug}: entry {idx} missing non-empty 'target'")
            continue
        resolved = resolve_relation_target(target_val)
        if resolved is None:
            add_warning(f"invalid relation in {slug}: entry {idx} invalid target {target_val!r}")
            continue
        base = resolved.rsplit("/", 1)[-1]
        target_slug = base[:-3] if base.endswith(".md") else base
        rel_event_at: str | None = None
        if "event_at" in entry and entry["event_at"] is not None:
            rel_event_at, _ = _extract_v3_event_at(
                entry["event_at"],
                slug,
                add_warning,
                context=f"relation[{idx}]",
            )
        out.append({
            "rel": rel_val.strip(),
            "target": resolved,
            "target_slug": target_slug,
            "event_at": rel_event_at,
        })
    return out


def _extract_v3_attributes(
    raw_attrs: Any,
    slug: str,
    add_warning: Any,
) -> dict[str, Any]:
    if raw_attrs is None:
        return {}
    if not isinstance(raw_attrs, Mapping):
        add_warning(f"invalid attributes in {slug}: must be a mapping")
        return {}
    return _json_safe_copy(raw_attrs)


def _export_relation_rules(kb_path: Path, add_warning: Any) -> dict[str, dict[str, Any]]:
    ruleset = load_relation_rules(kb_path)
    if not ruleset.present:
        return {}
    for diag in ruleset.errors():
        add_warning(diag.message)
    return {
        rel: {
            "parent": rule.parent,
            "inverse": rule.inverse,
            "transitive": rule.transitive,
            "symmetric": rule.symmetric,
            "aliases": list(rule.aliases),
            "disabled": rule.disabled,
        }
        for rel, rule in sorted(ruleset.rules.items())
    }


def _source_entry_from_mapping(raw: Mapping[str, Any]) -> SourceEntry:
    """Convert a v0.3 ``sources`` entry mapping into a legacy-keyed :class:`SourceEntry`."""
    return source_entry_from_mapping(raw, normalize_id=True)


def _safe_cache_stem(raw_id: str) -> str:
    return _SAFE_NAME_RE.sub("_", raw_id.strip())


_INDEX_PAGE_RE = re.compile(r"^index(?:-(\d+))?\.md$")


def _iter_index_pages(folder_dir: Path) -> list[Path]:
    """Return ``index.md``, ``index-2.md``, ``index-3.md``, ... in page order."""
    if not folder_dir.is_dir():
        return []
    pages: list[tuple[int, Path]] = []
    for path in folder_dir.glob("index*.md"):
        match = _INDEX_PAGE_RE.match(path.name)
        if not match:
            continue
        page_num = int(match.group(1)) if match.group(1) else 1
        pages.append((page_num, path))
    pages.sort(key=lambda item: item[0])
    return [path for _, path in pages]


def _ordered_markdown_files(folder_dir: Path, *, exclude_index: bool = True) -> list[Path]:
    """Return markdown files ordered by first link appearance in ``index*.md``, then filename."""
    if not folder_dir.is_dir():
        return []
    candidates = {
        p.name: p
        for p in sorted(folder_dir.glob("*.md"))
        if not (exclude_index and is_special(p.name))
    }
    ordered: list[Path] = []
    seen: set[str] = set()
    for index_path in _iter_index_pages(folder_dir):
        index_rel = f"{folder_dir.name}/{index_path.name}"
        index_text = index_path.read_text(encoding="utf-8", errors="replace")
        for link in extract_links(index_text, index_rel):
            target = (link.resolved or link.target).split("#", 1)[0].split("?", 1)[0]
            name = target.rsplit("/", 1)[-1]
            if name in candidates and name not in seen:
                ordered.append(candidates[name])
                seen.add(name)
    for name, path in candidates.items():
        if name not in seen:
            ordered.append(path)
    return ordered


def _collect_kb_notes(
    kb_path: Path,
) -> tuple[list[tuple[Path, str, str]], list[Path]]:
    """Collect all non-special Markdown notes grouped into concept entries and patent files.

    Preserves ``concepts/`` first (ordered by ``concepts/index*.md``), followed by
    other non-``patents`` sections in sorted order, and finally root-level notes.
    Nested notes under any section are included deterministically by relative path.
    """
    if not kb_path.is_dir():
        return [], []

    by_section: dict[str, dict[str, Path]] = {}
    for path in sorted(kb_path.rglob("*.md")):
        rel = path.relative_to(kb_path).as_posix()
        if is_special(rel):
            continue
        section = rel.split("/", 1)[0] if "/" in rel else ""
        by_section.setdefault(section, {})[rel] = path

    def _order_section(section: str, items: dict[str, Path]) -> list[tuple[Path, str, str]]:
        ordered: list[tuple[Path, str, str]] = []
        seen: set[str] = set()
        folder_dir = kb_path / section if section else kb_path
        for index_path in _iter_index_pages(folder_dir):
            index_rel = f"{section}/{index_path.name}" if section else index_path.name
            index_text = index_path.read_text(encoding="utf-8", errors="replace")
            for link in extract_links(index_text, index_rel):
                target = (link.resolved or link.target).split("#", 1)[0].split("?", 1)[0]
                if target in items and target not in seen:
                    ordered.append((items[target], target, section))
                    seen.add(target)
        for rel, path in sorted(items.items()):
            if rel not in seen:
                ordered.append((path, rel, section))
        return ordered

    concept_entries: list[tuple[Path, str, str]] = []
    if "concepts" in by_section:
        concept_entries.extend(_order_section("concepts", by_section["concepts"]))
    for section in sorted(by_section):
        if section in ("concepts", "patents", ""):
            continue
        concept_entries.extend(_order_section(section, by_section[section]))
    if "" in by_section:
        concept_entries.extend(_order_section("", by_section[""]))

    patent_files = [
        path for path, _, _ in _order_section("patents", by_section.get("patents", {}))
    ]
    return concept_entries, patent_files


def _parse_year(issued: str | None) -> int | None:
    if not issued or len(issued) < 4:
        return None
    try:
        return int(issued[:4])
    except ValueError:
        return None


def _strip_arxiv_prefix(raw_id: str) -> str:
    if raw_id.lower().startswith("arxiv:"):
        return raw_id.split(":", 1)[1].strip()
    return raw_id.strip()


def _resolve_arxiv_metadata(
    bare_id: str,
    search_caches: list[Path],
    fallback_issued: str | None,
) -> dict[str, Any] | None:
    versionless = re.sub(r"v\d+$", "", bare_id)
    stems = [_safe_cache_stem(bare_id)]
    if versionless != bare_id:
        stems.append(_safe_cache_stem(versionless))

    for cache in search_caches:
        arxiv_dir = cache / "arxiv"
        if not arxiv_dir.is_dir():
            continue
        for stem in stems:
            xml_path = arxiv_dir / f"{stem}.xml"
            if xml_path.is_file():
                try:
                    root = ET.fromstring(xml_path.read_text(encoding="utf-8", errors="replace"))
                    entry = root.find("atom:entry", _ATOM_NS)
                    if entry is not None:
                        title_el = entry.find("atom:title", _ATOM_NS)
                        title = " ".join(title_el.text.split()) if title_el is not None and title_el.text else None
                        authors = [
                            " ".join(name_el.text.split())
                            for name_el in entry.findall("atom:author/atom:name", _ATOM_NS)
                            if name_el.text and name_el.text.strip()
                        ]
                        pub_el = entry.find("atom:published", _ATOM_NS)
                        issued = pub_el.text.strip()[:10] if pub_el is not None and pub_el.text else fallback_issued
                        jref_el = entry.find("arxiv:journal_ref", _ATOM_NS)
                        venue = " ".join(jref_el.text.split()) if jref_el is not None and jref_el.text else "arXiv"
                        return {
                            "title": title,
                            "authors": authors,
                            "issued": issued,
                            "year": _parse_year(issued),
                            "venue": venue,
                            "url": f"https://arxiv.org/abs/{bare_id}",
                            "metadata_cached": True,
                        }
                except ET.ParseError:
                    pass
            meta_path = arxiv_dir / f"{stem}.meta.json"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    issued = meta.get("issued") or fallback_issued
                    return {
                        "title": meta.get("title"),
                        "authors": [],
                        "issued": issued,
                        "year": _parse_year(issued),
                        "venue": "arXiv",
                        "url": f"https://arxiv.org/abs/{bare_id}",
                        "metadata_cached": True,
                    }
                except (OSError, json.JSONDecodeError):
                    pass
    return None


def _extract_crossref_issued(msg: dict[str, Any], fallback_issued: str | None) -> tuple[str | None, int | None]:
    for field in ("published-print", "published-online", "issued", "created"):
        part_obj = msg.get(field)
        if isinstance(part_obj, dict):
            parts = part_obj.get("date-parts")
            if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
                dp = parts[0]
                year = dp[0] if isinstance(dp[0], int) else None
                if len(dp) >= 3 and all(isinstance(x, int) for x in dp[:3]):
                    return f"{dp[0]:04d}-{dp[1]:02d}-{dp[2]:02d}", year
                if len(dp) >= 2 and all(isinstance(x, int) for x in dp[:2]):
                    return f"{dp[0]:04d}-{dp[1]:02d}", year
                if year is not None:
                    return str(year), year
    return fallback_issued, _parse_year(fallback_issued)


def _resolve_doi_metadata(
    bare_doi: str,
    search_caches: list[Path],
    fallback_issued: str | None,
) -> dict[str, Any] | None:
    stem = _safe_cache_stem(bare_doi)
    for cache in search_caches:
        cr_path = cache / "crossref" / f"{stem}.json"
        if cr_path.is_file():
            try:
                data = json.loads(cr_path.read_text(encoding="utf-8"))
                msg = data.get("message") if isinstance(data, dict) else None
                if isinstance(msg, dict):
                    titles = msg.get("title") or []
                    title = titles[0] if isinstance(titles, list) and titles else (titles if isinstance(titles, str) else None)
                    authors = []
                    for a in msg.get("author") or []:
                        if isinstance(a, dict):
                            full = " ".join(x for x in (a.get("given"), a.get("family")) if x).strip()
                            if full:
                                authors.append(full)
                    containers = msg.get("container-title") or []
                    venue = containers[0] if isinstance(containers, list) and containers else (containers if isinstance(containers, str) else None)
                    issued, year = _extract_crossref_issued(msg, fallback_issued)
                    return {
                        "title": title,
                        "authors": authors,
                        "issued": issued,
                        "year": year,
                        "venue": venue,
                        "url": msg.get("URL") or f"https://doi.org/{bare_doi}",
                        "metadata_cached": True,
                    }
            except (OSError, json.JSONDecodeError):
                pass
        oa_path = cache / "openalex" / f"{stem}.json"
        if oa_path.is_file():
            try:
                oa = json.loads(oa_path.read_text(encoding="utf-8"))
                if isinstance(oa, dict):
                    year = oa.get("publication_year")
                    issued = oa.get("publication_date") or fallback_issued
                    authors = [
                        a.get("author", {}).get("display_name", "").strip()
                        for a in oa.get("authorships") or []
                        if isinstance(a, dict) and a.get("author", {}).get("display_name")
                    ]
                    loc = oa.get("primary_location") or {}
                    src = loc.get("source") or {}
                    venue = src.get("display_name") if isinstance(src, dict) else None
                    return {
                        "title": oa.get("title"),
                        "authors": authors,
                        "issued": issued,
                        "year": year if isinstance(year, int) else _parse_year(issued),
                        "venue": venue,
                        "url": oa.get("doi") or f"https://doi.org/{bare_doi}",
                        "metadata_cached": True,
                    }
            except (OSError, json.JSONDecodeError):
                pass
    return None


def _resolve_snapshot_metadata(
    entry: SourceEntry,
    search_caches: list[Path],
    fallback_issued: str | None,
) -> dict[str, Any] | None:
    snap_key = entry.attrs.get("snapshot")
    if not snap_key and entry.id.startswith(("http://", "https://")):
        from .verify import snapshot_key_for_url
        snap_key = snapshot_key_for_url(entry.id)
    if not snap_key:
        return None
    for cache in search_caches:
        meta_path = cache / "snapshots" / f"{snap_key}.meta.json"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                issued = meta.get("extracted_issued") or fallback_issued
                return {
                    "title": meta.get("title"),
                    "authors": [],
                    "issued": issued,
                    "year": _parse_year(issued),
                    "venue": meta.get("extracted_publisher"),
                    "url": meta.get("final_url") or meta.get("url") or (entry.id if entry.id.startswith(("http://", "https://")) else None),
                    "metadata_cached": True,
                }
            except (OSError, json.JSONDecodeError):
                pass
    return None


def _resolve_paper_record(
    entry: SourceEntry,
    search_caches: list[Path],
) -> tuple[dict[str, Any], str | None]:
    """Resolve bibliographic fields for a paper source purely from local caches."""
    fallback_issued = entry.attrs.get("issued")
    is_arxiv = entry.kind == "preprint" or entry.id.lower().startswith("arxiv:")
    resolved: dict[str, Any] | None = None
    default_url: str | None = None

    if is_arxiv:
        bare_id = _strip_arxiv_prefix(entry.id)
        default_url = f"https://arxiv.org/abs/{bare_id}"
        resolved = _resolve_arxiv_metadata(bare_id, search_caches, fallback_issued)
    elif entry.kind == "paper" or entry.id.startswith("10."):
        bare_doi = entry.id.strip()
        default_url = f"https://doi.org/{bare_doi}"
        resolved = _resolve_doi_metadata(bare_doi, search_caches, fallback_issued)
    else:
        if entry.id.startswith(("http://", "https://")):
            default_url = entry.id
        resolved = _resolve_snapshot_metadata(entry, search_caches, fallback_issued)

    if resolved is not None:
        title = resolved.get("title") or None
        warning = None
        if title is None:
            warning = f"missing bibliographic title in local cache for paper: {entry.id}"
        return {
            "id": entry.id,
            "kind": entry.kind,
            "genre": "paper",
            "title": title,
            "authors": resolved.get("authors", []),
            "year": resolved.get("year"),
            "issued": resolved.get("issued"),
            "venue": resolved.get("venue"),
            "url": resolved.get("url") or default_url,
            "metadata_cached": True,
        }, warning

    warning = f"missing local metadata cache for paper: {entry.id}"
    return {
        "id": entry.id,
        "kind": entry.kind,
        "genre": "paper",
        "title": None,
        "authors": [],
        "year": _parse_year(fallback_issued),
        "issued": fallback_issued,
        "venue": None,
        "url": default_url,
        "metadata_cached": False,
    }, warning


def _parse_note(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        return parse_frontmatter(text)
    except FrontmatterError:
        return {}, text


def export_kb(
    kb_dir: str | Path,
    *,
    label: str | None = None,
    cache_dirs: list[Path] | None = None,
    format_version: int = 2,
    scope: str = "all",
) -> dict[str, Any]:
    """Export one OKF KB directory into a deterministic viewer-ready dictionary."""
    if format_version not in EXPORT_FORMAT_VERSIONS:
        raise ValueError(f"Unsupported format_version: {format_version!r}")
    if scope not in EXPORT_SCOPES:
        raise ValueError(f"Unsupported scope: {scope!r}")

    kb_path = Path(kb_dir)
    kb_id = kb_path.name
    effective_label = label or kb_id

    search_caches: list[Path] = []
    ev_dir = kb_path / "evidence"
    if ev_dir.is_dir():
        search_caches.append(ev_dir)
    if cache_dirs is None:
        from .verify import DEFAULT_CACHE_DIR
        resolved_caches: list[Path] | tuple[Path, ...] = [DEFAULT_CACHE_DIR]
    else:
        resolved_caches = cache_dirs
    for c in resolved_caches:
        c_path = Path(c)
        if c_path.is_dir() and c_path not in search_caches:
            search_caches.append(c_path)

    concept_entries, patent_files = _collect_kb_notes(kb_path)
    concept_rels = {rel for _, rel, _ in concept_entries}
    concept_slugs = {p.stem for p, _, _ in concept_entries}

    concepts: list[dict[str, Any]] = []
    concept_links: dict[str, list[str]] = {}
    concept_patents: list[dict[str, Any]] = []
    patent_to_concepts: dict[str, list[str]] = {}
    papers_by_id: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    seen_warnings: set[str] = set()

    def _add_warning(msg: str) -> None:
        if msg not in seen_warnings:
            seen_warnings.add(msg)
            warnings.append(msg)

    for p, rel_path, section in concept_entries:
        fm, body = _parse_note(p)
        slug = p.stem
        links: list[str] = []
        patent_links: list[str] = []
        for link in extract_links(body, rel_path):
            if link.external:
                continue
            target = (link.resolved or link.target).split("#", 1)[0].split("?", 1)[0]
            if not target.endswith(".md"):
                continue
            base = target.rsplit("/", 1)[-1][:-3]
            if target.startswith("patents/") or "/patents/" in target:
                lst = patent_to_concepts.setdefault(base, [])
                if slug not in lst:
                    lst.append(slug)
                if base not in patent_links:
                    patent_links.append(base)
            elif target in concept_rels:
                if target != rel_path and base not in links:
                    links.append(base)
            elif base in concept_slugs and base != slug and base not in links:
                links.append(base)

        raw_sources = fm.get("sources") or []
        if not isinstance(raw_sources, list):
            raw_sources = []

        structured_sources: list[dict[str, Any]] = []
        paper_ids: list[str] = []
        patent_source_ids: list[str] = list(patent_links)

        if format_version >= 2:
            seen_patent_cf = {p_id.casefold() for p_id in patent_source_ids}
            for raw in raw_sources:
                if isinstance(raw, str):
                    try:
                        entry = parse_source_entry(raw)
                    except ValueError as exc:
                        _add_warning(f"unparseable source in {slug}: {raw!r} ({exc})")
                        continue
                elif isinstance(raw, Mapping):
                    try:
                        entry = _source_entry_from_mapping(raw)
                    except ValueError as exc:
                        _add_warning(f"unparseable source in {slug}: {raw!r} ({exc})")
                        continue
                else:
                    continue
                genre = resolve_source_genre(entry)
                structured_sources.append({
                    "raw": entry.raw,
                    "kind": entry.kind,
                    "genre": genre,
                    "id": entry.id,
                    "issued": entry.attrs.get("issued"),
                    "retrieved": entry.attrs.get("retrieved"),
                    "via": entry.attrs.get("via"),
                    "snapshot": entry.attrs.get("snapshot"),
                })
                if genre == "paper":
                    if entry.id not in paper_ids:
                        paper_ids.append(entry.id)
                    if entry.id not in papers_by_id:
                        rec, warn = _resolve_paper_record(entry, search_caches)
                        rec["related_concepts"] = []
                        papers_by_id[entry.id] = rec
                        if warn:
                            _add_warning(warn)
                    rel = papers_by_id[entry.id]["related_concepts"]
                    if slug not in rel:
                        rel.append(slug)
                elif genre == "patent" and entry.id.casefold() not in seen_patent_cf:
                    seen_patent_cf.add(entry.id.casefold())
                    patent_source_ids.append(entry.id)

        concept_links[slug] = links
        if fm.get("type") == "Patent":
            # Patent notes may live under concepts/ (type: Patent) instead of
            # patents/; they belong in the patents list/stats as well.
            concept_patents.append({
                "slug": slug,
                "title": fm.get("title"),
                "tags": fm.get("tags") or [],
                "publication": fm.get("publication"),
                "related_concepts": [],  # filled after the loop
            })

        if scope == "patents":
            continue

        gen_event, ver_events = _extract_provenance_events(fm)
        concept_obj: dict[str, Any] = {
            "slug": slug,
            "rel": rel_path,
            "section": section,
            "type": fm.get("type"),
            "title": fm.get("title"),
            "description": fm.get("description"),
            "tags": fm.get("tags") or [],
            "scope": fm.get("scope"),
            "basis": fm.get("basis"),
            "sources_count": len(raw_sources),
            "generated": gen_event.to_dict() if gen_event else None,
            "verified": [ev.to_dict() for ev in ver_events],
            "verified_at": fm.get("verified_at"),
            "trust_tier": trust_tier(fm),
            "links": links,
            "body": body,
        }
        if format_version >= 2:
            concept_obj["sources"] = structured_sources
            concept_obj["paper_ids"] = paper_ids
            concept_obj["patent_ids"] = patent_source_ids
        if format_version >= 3:
            event_at, event_precision = _extract_v3_event_at(
                fm.get("event_at"), slug, _add_warning
            )
            recorded_at_raw = extract_recorded_at(fm)
            recorded_at = (
                None if not recorded_at_raw or recorded_at_raw == _EPOCH_SENTINEL else recorded_at_raw
            )
            concept_obj["event_at"] = event_at
            concept_obj["event_precision"] = event_precision
            concept_obj["recorded_at"] = recorded_at
            concept_obj["relations"] = _extract_v3_relations(
                fm.get("relations"), slug, _add_warning
            )
            concept_obj["attributes"] = _extract_v3_attributes(
                fm.get("attributes"), slug, _add_warning
            )
            concept_obj["extensions"] = {}
        concepts.append(concept_obj)

    patents: list[dict[str, Any]] = []
    dir_patent_count = 0
    if scope != "concepts":
        for p in patent_files:
            fm, _b = _parse_note(p)
            patents.append({
                "slug": p.stem,
                "title": fm.get("title"),
                "tags": fm.get("tags") or [],
                "publication": fm.get("publication"),
                "related_concepts": patent_to_concepts.get(p.stem, []),
            })
        dir_patent_count = len(patents)
        seen_slugs = {e["slug"].casefold() for e in patents}
        seen_pubs = {
            str(e["publication"]).casefold()
            for e in patents if e.get("publication")
        }
        for entry in concept_patents:
            pub = entry.get("publication")
            if entry["slug"].casefold() in seen_slugs:
                continue
            if pub and str(pub).casefold() in seen_pubs:
                continue
            entry["related_concepts"] = [
                src for src, targets in concept_links.items()
                if entry["slug"] in targets and src != entry["slug"]
            ]
            patents.append(entry)
            seen_slugs.add(entry["slug"].casefold())
            if pub:
                seen_pubs.add(str(pub).casefold())

    groups: list[Any] = []
    syn_path = kb_path / "synonyms.json"
    if scope != "patents" and syn_path.is_file():
        try:
            groups = json.loads(syn_path.read_text(encoding="utf-8")).get("groups") or []
        except (OSError, json.JSONDecodeError) as exc:
            _add_warning(f"failed to parse synonyms.json: {exc}")

    papers = list(papers_by_id.values()) if (format_version >= 2 and scope != "patents") else []
    relation_rules: dict[str, dict[str, Any]] = {}
    if format_version >= 3:
        relation_rules = _export_relation_rules(kb_path, _add_warning)

    stats: dict[str, Any] = {
        "concepts": len(concepts),
        "patents": len(patents),
        "total_notes": len(concepts) + dir_patent_count if scope == "all" else len(concepts) + len(patents),
        "synonym_groups": len(groups),
    }
    if format_version >= 2:
        stats["papers"] = len(papers)
    if format_version >= 3:
        stats["event_known"] = sum(1 for c in concepts if c.get("event_at") is not None)
        stats["relations"] = sum(len(c.get("relations") or []) for c in concepts)

    result: dict[str, Any] = {
        "id": kb_id,
        "label": effective_label,
        "export_scope": scope,
        "partial": scope != "all",
        "stats": stats,
        "concepts": concepts,
        "patents": patents,
        "synonyms": {"groups": groups},
    }
    if format_version >= 2:
        result["papers"] = papers
        result["warnings"] = warnings
    if format_version >= 3:
        result["relation_rules"] = relation_rules
    return result


def export_bundle(
    kb_specs: list[tuple[str | Path, str | None]],
    *,
    cache_dirs: list[Path] | None = None,
    format_version: int = 2,
    scope: str = "all",
    generated_at: str | None = None,
    exclude_tags: Iterable[str] = (),
    scrub_terms: Mapping[str, str] | None = None,
    scrub_home_paths: bool | None = None,
) -> dict[str, Any]:
    """Export one or more KBs into a single viewer JSON bundle."""
    if not kb_specs:
        raise ValueError("at least one KB directory is required")
    if format_version not in EXPORT_FORMAT_VERSIONS:
        raise ValueError(f"Unsupported format_version: {format_version!r}")
    if scope not in EXPORT_SCOPES:
        raise ValueError(f"Unsupported scope: {scope!r}")

    kbs = [
        export_kb(
            kb_dir,
            label=label,
            cache_dirs=cache_dirs,
            format_version=format_version,
            scope=scope,
        )
        for kb_dir, label in kb_specs
    ]
    first = kbs[0]
    ts = generated_at or datetime.now(_JST).isoformat(timespec="seconds")
    bundle: dict[str, Any] = {
        "format_version": format_version,
        "export_scope": scope,
        "partial": scope != "all",
        "generated_at": ts,
        "kb": first["id"],
        "stats": first["stats"],
        "concepts": first["concepts"],
        "patents": first["patents"],
        "synonyms": first["synonyms"],
        "kbs": kbs,
    }
    if format_version >= 2:
        bundle["papers"] = first.get("papers", [])
        all_warnings: list[str] = []
        for kb in kbs:
            for w in kb.get("warnings", []):
                prefixed = f"[{kb['id']}] {w}"
                if prefixed not in all_warnings:
                    all_warnings.append(prefixed)
        bundle["warnings"] = all_warnings
    return filter_export_bundle(
        bundle,
        exclude_tags=exclude_tags,
        scrub_terms=scrub_terms,
        scrub_home_paths=scrub_home_paths,
    )


def write_export_bundle(
    out_path: str | Path,
    kb_specs: list[tuple[str | Path, str | None]],
    *,
    cache_dirs: list[Path] | None = None,
    format_version: int = 2,
    scope: str = "all",
    generated_at: str | None = None,
    exclude_tags: Iterable[str] = (),
    scrub_terms: Mapping[str, str] | None = None,
    scrub_home_paths: bool | None = None,
) -> dict[str, Any]:
    """Export KB bundle and write JSON to ``out_path``."""
    bundle = export_bundle(
        kb_specs,
        cache_dirs=cache_dirs,
        format_version=format_version,
        scope=scope,
        generated_at=generated_at,
        exclude_tags=exclude_tags,
        scrub_terms=scrub_terms,
        scrub_home_paths=scrub_home_paths,
    )
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(bundle, ensure_ascii=False, indent=1, default=str),
        encoding="utf-8",
    )
    return bundle
