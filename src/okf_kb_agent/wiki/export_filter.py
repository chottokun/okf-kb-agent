"""Generic tag exclusion and term/path scrubbing for ``okf export`` bundles."""
from __future__ import annotations

import copy
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "EXCLUDED_NOTE_LABEL",
    "EXCLUDED_TAG_LABEL",
    "check_export_bundle",
    "filter_export_bundle",
]

EXCLUDED_NOTE_LABEL = "[excluded note]"
EXCLUDED_TAG_LABEL = "[excluded tag]"

_USER_SEG = r"[^/\\\s\"'`,;:\)\]\.?!]+(?:\.[^/\\\s\"'`,;:\)\]\.?!]+)*"
_UNIX_HOME_RE = re.compile(
    rf"(?<![A-Za-z0-9]:)/(?:home|Users)/{_USER_SEG}(?P<sep>/)?(?=(?<=/)|$|[\s\"'`,;:\)\]\.?!])"
)
_WIN_HOME_RE = re.compile(
    rf"[A-Za-z]:(?P<slash>[\\/])Users(?P=slash){_USER_SEG}(?P<sep>[\\/])?(?=(?<=[\\/])|$|[\s\"'`,;:\)\]\.?!])",
    re.IGNORECASE,
)
_EXTERNAL_URL_RE = re.compile(r"(?:https?://[^\s\)\]>\"']+|mailto:[^\s\)\]>\"']+)", re.IGNORECASE)
_EXTERNAL_SCHEME_RE = re.compile(r"^\s*(?:https?://|mailto:)", re.IGNORECASE)
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
_CONCEPT_WARNING_RE = re.compile(
    r"^(?:\[[^\]]+\]\s+)?(?:unparseable source|invalid (?:event_at|relations|relation|attributes)) in ([^:\s]+):"
)
_SlugPatterns = tuple[tuple[str, re.Pattern[str]], ...]


def _normalize_exclude_tags(exclude_tags: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(t for raw in exclude_tags if (t := raw.strip())))


def _normalize_scrub_terms(scrub_terms: Mapping[str, str] | None) -> dict[str, str]:
    if not scrub_terms:
        return {}
    out: dict[str, str] = {}
    for old, new in scrub_terms.items():
        if not old:
            raise ValueError("scrub term key must be non-empty")
        out[str(old)] = str(new)
    return out


def _compile_slug_patterns(slugs: Iterable[str]) -> _SlugPatterns:
    return tuple(
        (s, re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(s)}(?:\.md)?(?![A-Za-z0-9_-])"))
        for s in sorted({s for s in slugs if s}, key=len, reverse=True)
    )


@dataclass(frozen=True)
class _FilterConfig:
    excluded_tags: tuple[str, ...]
    excluded_set: frozenset[str]
    tag_patterns: tuple[tuple[str, re.Pattern[str]], ...]
    scrub_order: tuple[tuple[str, str], ...]
    scrub_home_paths: bool

    @classmethod
    def build(
        cls,
        exclude_tags: Iterable[str],
        scrub_terms: Mapping[str, str] | None,
        *,
        scrub_home_paths: bool,
    ) -> _FilterConfig:
        norm_tags = _normalize_exclude_tags(exclude_tags)
        norm_scrub = _normalize_scrub_terms(scrub_terms)
        tag_pats = tuple(
            (t, re.compile(rf"(?<![A-Za-z0-9_/-]){re.escape(t)}(?![A-Za-z0-9_/-])"))
            for t in sorted(norm_tags, key=len, reverse=True)
        )
        return cls(
            excluded_tags=norm_tags,
            excluded_set=frozenset(norm_tags),
            tag_patterns=tag_pats,
            scrub_order=tuple(sorted(norm_scrub.items(), key=lambda i: len(i[0]), reverse=True)),
            scrub_home_paths=scrub_home_paths,
        )

    @property
    def is_noop(self) -> bool:
        return not self.excluded_tags and not self.scrub_order and not self.scrub_home_paths


def _target_matches_dropped(target: str, slug_patterns: _SlugPatterns) -> bool:
    if _EXTERNAL_SCHEME_RE.match(target):
        return False
    clean = target.split("#", 1)[0].split("?", 1)[0].strip()
    return any(pat.search(clean) for _slug, pat in slug_patterns)


def _split_external_urls(text: str) -> list[tuple[bool, str]]:
    parts: list[tuple[bool, str]] = []
    pos = 0
    for m in _EXTERNAL_URL_RE.finditer(text):
        if m.start() > pos:
            parts.append((False, text[pos:m.start()]))
        parts.append((True, m.group(0)))
        pos = m.end()
    if pos < len(text) or not parts:
        parts.append((False, text[pos:]))
    return parts


def _scrub_string(
    text: str, cfg: _FilterConfig, slug_patterns: _SlugPatterns, *, scrub_tags: bool = True
) -> str:
    result = text
    # Neutralise dropped slug references and excluded tags BEFORE literal scrub_terms.
    if slug_patterns:
        result = _WIKILINK_RE.sub(
            lambda m: EXCLUDED_NOTE_LABEL if _target_matches_dropped(m.group(1), slug_patterns) else m.group(0),
            result,
        )
        result = _MD_LINK_RE.sub(
            lambda m: EXCLUDED_NOTE_LABEL if _target_matches_dropped(m.group(2), slug_patterns) else m.group(0),
            result,
        )
        rebuilt: list[str] = []
        for is_url, seg in _split_external_urls(result):
            if not is_url:
                for _slug, pat in slug_patterns:
                    seg = pat.sub(EXCLUDED_NOTE_LABEL, seg)
            rebuilt.append(seg)
        result = "".join(rebuilt)

    if scrub_tags:
        for _tag, pat in cfg.tag_patterns:
            result = pat.sub(EXCLUDED_TAG_LABEL, result)

    for old, new in cfg.scrub_order:
        if old in result:
            result = result.replace(old, new)

    # Windows before Unix so c:/Users/... is replaced as a single path.  # public-guard: allow
    if cfg.scrub_home_paths:
        result = _WIN_HOME_RE.sub(lambda m: f"~{m.group('sep')}" if m.group("sep") else "~", result)
        result = _UNIX_HOME_RE.sub(lambda m: "~/" if m.group("sep") else "~", result)
    return result


def _scrub_recursive(
    value: Any,
    cfg: _FilterConfig,
    slug_patterns: _SlugPatterns,
    *,
    allow_top_tags: bool = False,
) -> Any:
    if isinstance(value, str):
        return _scrub_string(value, cfg, slug_patterns, scrub_tags=True)
    if isinstance(value, list):
        return [_scrub_recursive(item, cfg, slug_patterns) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            new_k = (
                _scrub_string(k, cfg, slug_patterns, scrub_tags=True)
                if isinstance(k, str)
                else k
            )
            if new_k in out:
                raise ValueError(f"export filter key collision after scrubbing: {new_k!r}")
            if allow_top_tags and k == "tags" and isinstance(v, list):
                # Never tag-scrub the top-level concept/patent tags list so
                # exact-match self-verify catches surviving excluded tags while
                # leaving prefix-overlapping tags intact.
                out[new_k] = [
                    _scrub_string(t, cfg, slug_patterns, scrub_tags=False) if isinstance(t, str) else t
                    for t in v
                ]
            else:
                out[new_k] = _scrub_recursive(v, cfg, slug_patterns)
        return out
    return value


def _filter_str_list(
    items: list[Any],
    drop_set: set[str] | frozenset[str],
    cfg: _FilterConfig,
    slug_patterns: _SlugPatterns,
    *,
    casefold: bool = False,
    drop_placeholders: bool = False,
) -> list[Any]:
    out: list[Any] = []
    for item in items:
        if isinstance(item, str):
            key = item.strip().casefold() if casefold else item.strip()
            if key in drop_set:
                continue
            scrubbed = _scrub_string(item, cfg, slug_patterns)
            if drop_placeholders and (EXCLUDED_NOTE_LABEL in scrubbed or EXCLUDED_TAG_LABEL in scrubbed):
                continue
            out.append(scrubbed)
        else:
            out.append(_scrub_recursive(item, cfg, slug_patterns))
    return out


def _has_excluded_tag(item: Mapping[str, Any], excluded_set: frozenset[str]) -> list[str]:
    tags = item.get("tags")
    if not isinstance(tags, list):
        return []
    return [t for t in tags if isinstance(t, str) and t.strip() in excluded_set]


def _collect_dropped(kb: Mapping[str, Any], excluded_set: frozenset[str]) -> tuple[set[str], set[str]]:
    dropped_slugs: set[str] = set()
    dropped_patent_cf: set[str] = set()
    for coll, is_patent_coll in (("concepts", False), ("patents", True)):
        for entry in kb.get(coll) or []:
            if not isinstance(entry, Mapping) or not _has_excluded_tag(entry, excluded_set):
                continue
            is_pat = is_patent_coll or entry.get("type") == "Patent"
            slug = entry.get("slug")
            if isinstance(slug, str) and slug:
                dropped_slugs.add(slug)
                if is_pat:
                    dropped_patent_cf.add(slug.casefold())
            pub = entry.get("publication")
            if is_pat and isinstance(pub, str) and pub:
                dropped_patent_cf.add(pub.casefold())
    return dropped_slugs, dropped_patent_cf


def _filter_synonyms(
    synonyms: Any, cfg: _FilterConfig, dropped_slugs: set[str], slug_patterns: _SlugPatterns
) -> tuple[Any, int]:
    if not isinstance(synonyms, dict):
        return _scrub_recursive(synonyms, cfg, slug_patterns), 0
    out: dict[str, Any] = {k: _scrub_recursive(v, cfg, slug_patterns) for k, v in synonyms.items() if k != "groups"}
    raw_groups = synonyms.get("groups")
    if not isinstance(raw_groups, list):
        return out, 0
    drop_set = dropped_slugs | cfg.excluded_set
    new_groups: list[Any] = []
    for group in raw_groups:
        if not isinstance(group, list):
            new_groups.append(_scrub_recursive(group, cfg, slug_patterns))
            continue
        cleaned = _filter_str_list(group, drop_set, cfg, slug_patterns, drop_placeholders=True)
        if len(cleaned) >= 2:
            new_groups.append(cleaned)
    out["groups"] = new_groups
    return out, len(new_groups)


def _filter_warnings(
    warnings: Any, cfg: _FilterConfig, dropped_slugs: set[str], slug_patterns: _SlugPatterns
) -> Any:
    if not isinstance(warnings, list):
        return _scrub_recursive(warnings, cfg, slug_patterns)
    out: list[Any] = []
    for w in warnings:
        if isinstance(w, str):
            m = _CONCEPT_WARNING_RE.match(w)
            if m and m.group(1) in dropped_slugs:
                continue
            out.append(_scrub_string(w, cfg, slug_patterns))
        else:
            out.append(_scrub_recursive(w, cfg, slug_patterns))
    return out


def _filter_single_kb(
    kb: dict[str, Any],
    cfg: _FilterConfig,
    dropped_slugs: set[str],
    dropped_patent_cf: set[str],
    slug_patterns: _SlugPatterns,
) -> dict[str, Any]:
    out = copy.deepcopy(kb)

    raw_concepts = out.get("concepts")
    concepts: list[dict[str, Any]] = []
    if isinstance(raw_concepts, list):
        for concept in raw_concepts:
            if not isinstance(concept, dict) or _has_excluded_tag(concept, cfg.excluded_set):
                continue
            raw_relations = concept.get("relations")
            concept_body = (
                {k: v for k, v in concept.items() if k != "relations"}
                if isinstance(raw_relations, list)
                else concept
            )
            cleaned = _scrub_recursive(concept_body, cfg, slug_patterns, allow_top_tags=True)
            if isinstance(concept.get("links"), list):
                cleaned["links"] = _filter_str_list(concept["links"], dropped_slugs, cfg, slug_patterns)
            if isinstance(concept.get("patent_ids"), list):
                cleaned["patent_ids"] = _filter_str_list(
                    concept["patent_ids"], dropped_patent_cf, cfg, slug_patterns,
                    casefold=True, drop_placeholders=True,
                )
            if isinstance(raw_relations, list):
                new_relations: list[Any] = []
                for rel_item in raw_relations:
                    if isinstance(rel_item, dict):
                        ts = rel_item.get("target_slug")
                        target = rel_item.get("target")
                        if (
                            isinstance(ts, str)
                            and (ts in dropped_slugs or ts.casefold() in dropped_patent_cf)
                        ):
                            continue
                        if (
                            isinstance(target, str)
                            and (
                                _target_matches_dropped(target, slug_patterns)
                                or target.strip().casefold() in dropped_patent_cf
                            )
                        ):
                            continue
                        new_relations.append(_scrub_recursive(rel_item, cfg, slug_patterns))
                    else:
                        new_relations.append(_scrub_recursive(rel_item, cfg, slug_patterns))
                cleaned["relations"] = new_relations
            concepts.append(cleaned)
        out["concepts"] = concepts

    raw_patents = out.get("patents")
    patents: list[dict[str, Any]] = []
    if isinstance(raw_patents, list):
        for patent in raw_patents:
            if not isinstance(patent, dict) or _has_excluded_tag(patent, cfg.excluded_set):
                continue
            slug = patent.get("slug")
            if isinstance(slug, str) and (slug in dropped_slugs or slug.casefold() in dropped_patent_cf):
                continue
            cleaned = _scrub_recursive(patent, cfg, slug_patterns, allow_top_tags=True)
            if isinstance(patent.get("related_concepts"), list):
                cleaned["related_concepts"] = _filter_str_list(
                    patent["related_concepts"], dropped_slugs, cfg, slug_patterns
                )
            patents.append(cleaned)
        out["patents"] = patents

    raw_papers = out.get("papers")
    papers: list[dict[str, Any]] = []
    if isinstance(raw_papers, list):
        for paper in raw_papers:
            if not isinstance(paper, dict):
                continue
            raw_rc = paper.get("related_concepts")
            cleaned = _scrub_recursive(paper, cfg, slug_patterns)
            if isinstance(raw_rc, list):
                new_rc = _filter_str_list(raw_rc, dropped_slugs, cfg, slug_patterns)
                if raw_rc and not new_rc:
                    continue
                cleaned["related_concepts"] = new_rc
            papers.append(cleaned)
        out["papers"] = papers

    synonym_group_count = 0
    if "synonyms" in out:
        out["synonyms"], synonym_group_count = _filter_synonyms(out["synonyms"], cfg, dropped_slugs, slug_patterns)
    if "warnings" in out:
        out["warnings"] = _filter_warnings(out["warnings"], cfg, dropped_slugs, slug_patterns)
    for key in list(out.keys()):
        if key not in ("concepts", "patents", "papers", "synonyms", "warnings", "stats"):
            out[key] = _scrub_recursive(out[key], cfg, slug_patterns)

    stats = out.get("stats")
    if isinstance(stats, dict):
        stats = dict(stats)
        if isinstance(raw_concepts, list):
            stats["concepts"] = len(concepts)
            if "event_known" in stats:
                stats["event_known"] = sum(1 for c in concepts if c.get("event_at") is not None)
            if "relations" in stats:
                stats["relations"] = sum(len(c.get("relations") or []) for c in concepts)
        if isinstance(raw_patents, list):
            stats["patents"] = len(patents)
        if "synonyms" in out and isinstance(out["synonyms"], dict):
            stats["synonym_groups"] = synonym_group_count
        if isinstance(raw_papers, list) and "papers" in stats:
            stats["papers"] = len(papers)
        concept_slugs_cf = {c["slug"].casefold() for c in concepts if isinstance(c.get("slug"), str)}
        patent_only = sum(
            1 for p in patents if not (isinstance(p.get("slug"), str) and p["slug"].casefold() in concept_slugs_cf)
        )
        stats["total_notes"] = len(concepts) + patent_only
        out["stats"] = stats
    return out


def _check_string(
    value: str, path: str, cfg: _FilterConfig, slug_patterns: _SlugPatterns,
    *, check_tags: bool, leftovers: list[str],
) -> None:
    if check_tags:
        for tag, pat in cfg.tag_patterns:
            if pat.search(value):
                leftovers.append(f"{path}: contains excluded tag {tag!r}")
    if slug_patterns:
        for is_url, seg in _split_external_urls(value):
            if not is_url:
                for slug, pat in slug_patterns:
                    if pat.search(seg):
                        leftovers.append(f"{path}: contains dropped slug {slug!r}")
    for old, _new in cfg.scrub_order:
        if old in value:
            leftovers.append(f"{path}: contains scrub term {old!r}")
    if cfg.scrub_home_paths:
        if _UNIX_HOME_RE.search(value):
            leftovers.append(f"{path}: contains Unix home path")
        if _WIN_HOME_RE.search(value):
            leftovers.append(f"{path}: contains Windows home path")


def _check_recursive(
    value: Any,
    path: str,
    cfg: _FilterConfig,
    slug_patterns: _SlugPatterns,
    *,
    check_tags: bool = True,
    allow_top_tags: bool = False,
    leftovers: list[str],
) -> None:
    if isinstance(value, str):
        _check_string(value, path, cfg, slug_patterns, check_tags=check_tags, leftovers=leftovers)
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _check_recursive(item, f"{path}[{idx}]", cfg, slug_patterns, check_tags=check_tags, leftovers=leftovers)
    elif isinstance(value, dict):
        for k, v in value.items():
            child = f"{path}.{k}" if path else str(k)
            if isinstance(k, str):
                _check_string(k, f"{child} (key)", cfg, slug_patterns, check_tags=True, leftovers=leftovers)
            if allow_top_tags and k == "tags" and isinstance(v, list):
                for idx, tag in enumerate(v):
                    if isinstance(tag, str) and tag.strip() in cfg.excluded_set:
                        leftovers.append(f"{child}[{idx}]: carries excluded tag {tag!r}")
                    else:
                        _check_recursive(tag, f"{child}[{idx}]", cfg, slug_patterns, check_tags=False, leftovers=leftovers)
            else:
                _check_recursive(v, child, cfg, slug_patterns, check_tags=True, leftovers=leftovers)


def _check_kb_mapping(
    kb: Mapping[str, Any],
    path: str,
    cfg: _FilterConfig,
    slug_patterns: _SlugPatterns,
    leftovers: list[str],
) -> None:
    for k, v in kb.items():
        child = f"{path}.{k}" if path else str(k)
        if isinstance(k, str):
            _check_string(k, f"{child} (key)", cfg, slug_patterns, check_tags=True, leftovers=leftovers)
        if k in ("concepts", "patents") and isinstance(v, list):
            for idx, item in enumerate(v):
                _check_recursive(
                    item,
                    f"{child}[{idx}]",
                    cfg,
                    slug_patterns,
                    check_tags=True,
                    allow_top_tags=True,
                    leftovers=leftovers,
                )
        else:
            _check_recursive(v, child, cfg, slug_patterns, check_tags=True, leftovers=leftovers)


def _check_entry_tags(
    entries: Any, path_prefix: str, kind: str, excluded_set: frozenset[str], leftovers: list[str]
) -> None:
    if not isinstance(entries, list):
        return
    for idx, entry in enumerate(entries):
        if isinstance(entry, Mapping):
            for tag in _has_excluded_tag(entry, excluded_set):
                slug = entry.get("slug", f"index {idx}")
                leftovers.append(f"{path_prefix}[{idx}]({slug}): surviving {kind} carries excluded tag {tag!r}")


def _check_bundle_with_config(
    bundle: Mapping[str, Any], cfg: _FilterConfig,
    *, kb_dropped_slugs: Sequence[set[str]] | None = None, global_dropped_slugs: set[str] | None = None,
) -> list[str]:
    leftovers: list[str] = []
    if isinstance(bundle.get("kbs"), list):
        for idx, kb in enumerate(bundle["kbs"]):
            if not isinstance(kb, Mapping):
                continue
            _check_entry_tags(kb.get("concepts"), f"kbs[{idx}].concepts", "concept", cfg.excluded_set, leftovers)
            _check_entry_tags(kb.get("patents"), f"kbs[{idx}].patents", "patent", cfg.excluded_set, leftovers)
            slugs = kb_dropped_slugs[idx] if kb_dropped_slugs and idx < len(kb_dropped_slugs) else ()
            _check_kb_mapping(kb, f"kbs[{idx}]", cfg, _compile_slug_patterns(slugs), leftovers)
        first_pats = _compile_slug_patterns(kb_dropped_slugs[0] if kb_dropped_slugs else ())
        meta_pats = _compile_slug_patterns(global_dropped_slugs or ())
        mirrored = {"concepts", "patents", "synonyms", "papers", "stats"}
        for k, v in bundle.items():
            if k == "kbs":
                continue
            if isinstance(k, str):
                _check_string(k, f"{k} (key)", cfg, meta_pats, check_tags=True, leftovers=leftovers)
            if k in ("concepts", "patents"):
                _check_entry_tags(v, k, k[:-1], cfg.excluded_set, leftovers)
                if isinstance(v, list):
                    for idx, item in enumerate(v):
                        _check_recursive(
                            item,
                            f"{k}[{idx}]",
                            cfg,
                            first_pats,
                            check_tags=True,
                            allow_top_tags=True,
                            leftovers=leftovers,
                        )
                    continue
            _check_recursive(v, str(k), cfg, first_pats if k in mirrored else meta_pats, leftovers=leftovers)
    else:
        _check_entry_tags(bundle.get("concepts"), "concepts", "concept", cfg.excluded_set, leftovers)
        _check_entry_tags(bundle.get("patents"), "patents", "patent", cfg.excluded_set, leftovers)
        _check_kb_mapping(bundle, "", cfg, _compile_slug_patterns(global_dropped_slugs or ()), leftovers)
    return list(dict.fromkeys(leftovers))


def check_export_bundle(
    bundle: Mapping[str, Any], exclude_tags: Iterable[str] = (),
    scrub_terms: Mapping[str, str] | None = None, *, scrub_home_paths: bool | None = None,
) -> list[str]:
    """Return leftover descriptions found in ``bundle`` (empty = clean).

    ``scrub_home_paths`` defaults to ``True`` so unflagged checks catch leaked home paths.
    """
    cfg = _FilterConfig.build(
        exclude_tags, scrub_terms, scrub_home_paths=True if scrub_home_paths is None else bool(scrub_home_paths)
    )
    return [] if cfg.is_noop else _check_bundle_with_config(bundle, cfg)


def filter_export_bundle(
    bundle: dict[str, Any], exclude_tags: Iterable[str] = (),
    scrub_terms: Mapping[str, str] | None = None, *, scrub_home_paths: bool | None = None,
) -> dict[str, Any]:
    """Filter an export bundle (combined or single-KB), returning a new dict.

    No-op fast path when ``exclude_tags`` and ``scrub_terms`` are empty and
    ``scrub_home_paths`` is ``None``/``False``. In multi-KB bundles, dropped
    slugs are scoped per KB so surviving same-slug notes in other KBs are
    never rewritten or corrupted. Raises :class:`ValueError` on leftover leaks.
    """
    has_filters = bool(_normalize_exclude_tags(exclude_tags) or _normalize_scrub_terms(scrub_terms))
    cfg = _FilterConfig.build(
        exclude_tags, scrub_terms, scrub_home_paths=has_filters if scrub_home_paths is None else bool(scrub_home_paths)
    )
    if cfg.is_noop:
        return bundle

    kb_dropped_slugs: list[set[str]] | None = None
    if isinstance(bundle.get("kbs"), list):
        # Per-KB slug scoping avoids corrupting surviving same-slug notes in another KB.
        # Non-mirrored top-level metadata only scrubs slugs that do not survive anywhere.
        kb_dropped_slugs = []
        all_dropped: set[str] = set()
        all_surviving: set[str] = set()
        result = copy.deepcopy(bundle)
        filtered_kbs: list[Any] = []
        for kb in result["kbs"]:
            if not isinstance(kb, dict):
                kb_dropped_slugs.append(set())
                filtered_kbs.append(kb)
                continue
            dropped_slugs, dropped_patent_cf = _collect_dropped(kb, cfg.excluded_set)
            kb_dropped_slugs.append(dropped_slugs)
            all_dropped |= dropped_slugs
            filtered = _filter_single_kb(kb, cfg, dropped_slugs, dropped_patent_cf, _compile_slug_patterns(dropped_slugs))
            for coll in ("concepts", "patents"):
                for item in filtered.get(coll) or []:
                    if isinstance(item, Mapping) and isinstance(item.get("slug"), str):
                        all_surviving.add(item["slug"])
            filtered_kbs.append(filtered)
        result["kbs"] = filtered_kbs
        global_dropped_slugs = all_dropped - all_surviving
        meta_pats = _compile_slug_patterns(global_dropped_slugs)

        if filtered_kbs and isinstance(filtered_kbs[0], dict):
            first = filtered_kbs[0]
            if "kb" in result and "id" in first:
                result["kb"] = first["id"]
            for key in ("stats", "concepts", "patents", "synonyms", "papers"):
                if key in first:
                    result[key] = copy.deepcopy(first[key])
        if "warnings" in result:
            all_warnings: list[str] = []
            for kb in filtered_kbs:
                if isinstance(kb, dict):
                    kb_id = kb.get("id", "")
                    for w in kb.get("warnings") or []:
                        prefixed = f"[{kb_id}] {w}"
                        if prefixed not in all_warnings:
                            all_warnings.append(prefixed)
            result["warnings"] = _filter_warnings(all_warnings, cfg, global_dropped_slugs, meta_pats)
        mirrored = {"kbs", "kb", "stats", "concepts", "patents", "synonyms", "papers", "warnings"}
        for key in list(result.keys()):
            if key not in mirrored:
                result[key] = _scrub_recursive(result[key], cfg, meta_pats)
    else:
        dropped_slugs, dropped_patent_cf = _collect_dropped(bundle, cfg.excluded_set)
        global_dropped_slugs = dropped_slugs
        result = _filter_single_kb(bundle, cfg, dropped_slugs, dropped_patent_cf, _compile_slug_patterns(dropped_slugs))

    leftovers = _check_bundle_with_config(
        result, cfg, kb_dropped_slugs=kb_dropped_slugs, global_dropped_slugs=global_dropped_slugs
    )
    if leftovers:
        suffix = f" (+{len(leftovers) - 20} more)" if len(leftovers) > 20 else ""
        raise ValueError(f"export filter self-check failed: {'; '.join(leftovers[:20])}{suffix}")
    return result
