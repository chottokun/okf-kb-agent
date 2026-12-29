"""Search backends for the wiki.

Pattern A ships a deterministic, stdlib-only scorer. The backend interface is
kept deliberately small so a Gemma-embedding + Qdrant adapter can be dropped in
later without touching callers (reversible search adapter).
"""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .._common import OkfError
from ._search_scoring import (
    _CODE_BLOCK_RE,
    _HEADING_RE,
    _clip,
    _count_stem_in_body,
    _count_wildcard_in_body,
    _extract_lead,
    _field_has_stem,
    _field_has_wildcard,
    _is_cjk_or_katakana_bigram,
    _phrase_matches,
    _round_floats,
    _score,
    _snippet,
    strip_suffix,
)
from .model import Concept, iter_concepts, load_concept
from .tokenize import tokenize

__all__ = [
    "ADMIN_BASENAMES",
    "BackendUnavailable",
    "LocalSearchBackend",
    "SearchHit",
    "attach_link_counts",
    "get_backend",
    "is_admin_file",
    "pattern_for",
    "strip_suffix",
]

ADMIN_BASENAMES = frozenset({
    "buildlog.md",
    "summary.md",
    "index.md",
    "log.md",
})


def is_admin_file(rel: str) -> bool:
    """Return True if rel is an admin/aggregate note."""
    basename = rel.lower().split("/")[-1]
    return basename in ADMIN_BASENAMES or basename.startswith("index-")


class BackendUnavailable(OkfError, RuntimeError):
    """Raised when an optional backend (Qdrant/Gemma) is not installed."""


@dataclass(frozen=True)
class SearchHit:
    node: str
    score: float
    title: str
    snippet: str
    matched_terms: int
    is_fallback: bool = False
    query_corrections: dict[str, str] | None = None
    breakdown: dict | None = None
    outgoing_links: int | None = None
    backlinks: int | None = None

    def as_dict(self) -> dict:
        d = {
            "node": self.node,
            "score": round(self.score, 3),
            "title": self.title,
            "snippet": self.snippet,
            "matched_terms": self.matched_terms,
            "is_fallback": self.is_fallback,
        }
        if self.query_corrections is not None:
            d["query_corrections"] = self.query_corrections
        if self.breakdown is not None:
            bd = _round_floats(self.breakdown, 3)
            bd["total"] = d["score"]
            d["breakdown"] = bd
        if self.outgoing_links is not None:
            d["outgoing_links"] = self.outgoing_links
        if self.backlinks is not None:
            d["backlinks"] = self.backlinks
        return d


def attach_link_counts(hits: list[SearchHit], root: str | Path) -> list[SearchHit]:
    """Attach graph link counts to search hits without altering ranking or score.

    Link counts are informational properties of the whole KB:
    - outgoing_links: number of distinct notes in the KB that this note links to
    - backlinks: number of distinct notes in the KB that link to this note
    Hits whose node is absent from the graph retain None (omitted in as_dict()).
    """
    from .graph import build_graph

    graph = build_graph(root)
    result: list[SearchHit] = []
    for hit in hits:
        if hit.node in graph.nodes:
            result.append(
                replace(
                    hit,
                    outgoing_links=len(graph.edges.get(hit.node, [])),
                    backlinks=len(graph.backlinks.get(hit.node, [])),
                )
            )
        else:
            result.append(hit)
    return result


class LocalSearchBackend:
    """Pattern A: scan Markdown, score title/description/tags/body."""

    def __init__(self, root: str | Path, *, use_ripgrep: bool = True):
        self.root = Path(root)
        self.use_ripgrep = use_ripgrep
        self._vocab: set[str] | None = None
        self.last_parse_errors: list[tuple[str, str]] = []
        self.skipped_files: int = 0

    def _get_vocab(self) -> set[str]:
        if self._vocab is None:
            from .vocab import build_vocab
            self._vocab = build_vocab(self.root)
        return self._vocab

    def _execute_search(
        self,
        query: str,
        *,
        terms: list[str],
        aux_terms: list[str] | None = None,
        limit: int = 10,
        include_admin: bool = False,
        doc_type: str | list[str] | None = None,
        scope: str | list[str] | None = None,
        is_fallback: bool = False,
        query_corrections: dict[str, str] | None = None,
        relaxed_and: bool = False,
        raw_phrase_override: str | None = None,
        wildcards: set[str] | None = None,
    ) -> list[SearchHit]:
        tokenized_aux: list[str] = []
        if aux_terms:
            for item in aux_terms:
                for t in tokenize(item):
                    if t not in terms and t not in tokenized_aux:
                        tokenized_aux.append(t)

        if not terms and not tokenized_aux:
            return []
        if limit <= 0:
            return []

        all_terms = terms + tokenized_aux
        rg_terms = list(all_terms)
        for t in all_terms:
            st = strip_suffix(t)
            if st and st not in rg_terms:
                rg_terms.append(st)
        candidates = self._ripgrep_candidates(rg_terms, include_admin=include_admin)
        parse_errors: list[tuple[str, str]] = []
        concepts = iter_concepts(self.root, errors=parse_errors)
        self.last_parse_errors = parse_errors
        self.skipped_files = len(parse_errors)

        if not include_admin:
            concepts = [c for c in concepts if not is_admin_file(c.rel)]
        if doc_type:
            types = {doc_type.lower()} if isinstance(doc_type, str) else {t.lower() for t in doc_type}
            concepts = [c for c in concepts
                        if (str(c.meta.get("type", "")).lower() in types or
                            any(c.rel.lower().startswith(f"{t}s/") or c.rel.lower().startswith(f"{t}/") for t in types))]
        if scope:
            scopes = {scope.lower()} if isinstance(scope, str) else {s.lower() for s in scope}
            concepts = [c for c in concepts if str(c.meta.get("scope", "")).lower() in scopes]

        if candidates is not None:
            concepts = [concept for concept in concepts
                        if concept.rel in candidates]

        hits: list[SearchHit] = []
        for concept in concepts:
            hit = _score(
                concept,
                terms,
                raw_query=query,
                aux_terms=tokenized_aux,
                is_fallback=is_fallback,
                query_corrections=query_corrections,
                relaxed_and=relaxed_and,
                raw_phrase_override=raw_phrase_override,
                wildcards=wildcards,
            )
            if hit:
                hits.append(hit)
        hits.sort(key=lambda hit: (-hit.score, -hit.matched_terms, hit.node))
        return hits[:limit]

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        include_admin: bool = False,
        aux_terms: list[str] | None = None,
        doc_type: str | list[str] | None = None,
        scope: str | list[str] | None = None,
    ) -> list[SearchHit]:
        if not query:
            return []

        # 1. Boolean OR operator (disjunctive normal form clauses)
        if re.search(r"\bOR\b", query):
            or_parts = [p.strip() for p in re.split(r"\bOR\b", query) if p.strip()]
            if len(or_parts) > 1:
                combined_hits: dict[str, SearchHit] = {}
                for part in or_parts:
                    part_hits = self.search(
                        part,
                        limit=limit,
                        include_admin=include_admin,
                        aux_terms=aux_terms,
                        doc_type=doc_type,
                        scope=scope,
                    )
                    for hit in part_hits:
                        if hit.node not in combined_hits or hit.score > combined_hits[hit.node].score:
                            combined_hits[hit.node] = hit
                sorted_hits = sorted(
                    combined_hits.values(),
                    key=lambda h: (-h.score, -h.matched_terms, h.node),
                )
                return sorted_hits[:limit]

        # 2. Extract wildcard prefixes (ASCII alnum ending with *, prefix len >= 2)
        wildcards: set[str] = set()
        for m in re.finditer(r"\b([A-Za-z0-9]+)\*", query):
            prefix = m.group(1).casefold()
            if len(prefix) >= 2:
                wildcards.add(prefix)

        # 3. Boolean AND operator or implicit AND
        has_explicit_and = bool(re.search(r"\bAND\b", query))
        if has_explicit_and:
            and_parts = [p.strip() for p in re.split(r"\bAND\b", query) if p.strip()]
            terms: list[str] = []
            for part in and_parts:
                for t in tokenize(part):
                    if t not in terms:
                        terms.append(t)
        else:
            terms = tokenize(query or "")

        phrase_override = "" if (has_explicit_and or wildcards) else None

        hits = self._execute_search(
            query,
            terms=terms,
            aux_terms=aux_terms,
            limit=limit,
            include_admin=include_admin,
            doc_type=doc_type,
            scope=scope,
            raw_phrase_override=phrase_override,
            wildcards=wildcards if wildcards else None,
        )
        if hits:
            return hits

        # Zero-hit fallback for pure ASCII alphanumeric queries (when no aux_terms)
        clean_query = (query or "").strip().casefold()
        is_pure_ascii = clean_query.isascii() and bool(re.match(r"^[a-zA-Z0-9_\-\s*]+$", clean_query))
        if not is_pure_ascii or aux_terms:
            return []

        # 1. Try KB vocabulary typo correction
        from .vocab import suggest_correction
        vocab = self._get_vocab()
        raw_words = re.findall(r"[a-zA-Z0-9]+(?:[-_/.][a-zA-Z0-9]+)*", query or "")
        corrections: dict[str, str] = {}
        for w in raw_words:
            w_fold = w.casefold()
            corr = suggest_correction(w_fold, vocab)
            if corr and corr != w_fold:
                corrections[w_fold] = corr

        if corrections:
            # Reconstruct corrected query for phrase matching
            def _replace_word(m: re.Match[str]) -> str:
                w = m.group(0)
                return corrections.get(w.casefold(), w)

            corrected_query = re.sub(
                r"[a-zA-Z0-9]+(?:[-_/.][a-zA-Z0-9]+)*",
                _replace_word,
                query or "",
            )
            # Separate uncorrected terms from corrected terms (which act as aux_terms with 0.5x weight)
            normal_terms: list[str] = [t for t in terms if t not in corrections]
            corrected_terms: list[str] = []
            for _orig, corr in corrections.items():
                for ct in tokenize(corr):
                    if ct not in normal_terms and ct not in corrected_terms:
                        corrected_terms.append(ct)

            fallback_hits = self._execute_search(
                query,
                terms=normal_terms,
                aux_terms=corrected_terms,
                limit=limit,
                include_admin=include_admin,
                doc_type=doc_type,
                scope=scope,
                is_fallback=True,
                query_corrections=corrections,
                raw_phrase_override=corrected_query,
            )
            if fallback_hits:
                return fallback_hits

        # 2. Relaxed AND gate for multi-term queries (coverage >= 50%)
        if len(terms) > 1:
            relaxed_hits = self._execute_search(
                query,
                terms=terms,
                aux_terms=None,
                limit=limit,
                include_admin=include_admin,
                doc_type=doc_type,
                scope=scope,
                is_fallback=True,
                query_corrections=None,
                relaxed_and=True,
            )
            if relaxed_hits:
                return relaxed_hits

        return []

    def search_keywords(self, query: str, top_k: int = 3) -> list[str]:
        """Driver-style seed discovery used by the ContextResolver pseudocode."""
        return [hit.node for hit in self.search(query, limit=top_k)]

    def _ripgrep_candidates(
        self,
        terms: list[str],
        *,
        include_admin: bool = False,
    ) -> set[str] | None:
        """Use ripgrep for fast seed discovery, falling back to Python.

        ``None`` means "scan all Markdown files"; an empty set means ripgrep
        ran successfully and found no candidate files.
        """
        if not self.use_ripgrep or shutil.which("rg") is None:
            return None
        args = ["rg", "-i", "-l", "--type", "md", "--no-messages",
                "--glob", "!index*.md", "--glob", "!log.md",
                "--fixed-strings"]
        if not include_admin:
            args.extend([
                "--glob", "!buildlog.md", "--glob", "!BUILDLOG.md",
                "--glob", "!summary.md", "--glob", "!SUMMARY.md",
            ])
        for term in terms:
            args.extend(["-e", term])
        args.append(".")
        try:
            result = subprocess.run(
                args, cwd=self.root, capture_output=True, text=True,
                timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode not in (0, 1):
            return None
        candidates: set[str] = set()
        for line in result.stdout.splitlines():
            rel = line.strip()
            if rel.startswith("./"):
                rel = rel[2:]
            if rel.endswith(".md"):
                candidates.add(rel)
        return candidates


def pattern_for(node_count: int,
                synonym_failure_rate: float | None = None) -> str:
    """Recommend Pattern A, B or C for a wiki and retrieval quality.

    Legacy heuristic recommendation: a known synonym-expansion failure rate
    above 15% suggests Pattern C even for a small wiki; otherwise size
    thresholds (500 / 2000 nodes) provide a predictable guideline rather than
    a hard requirement.
    """
    if synonym_failure_rate is not None:
        if not 0.0 <= synonym_failure_rate <= 1.0:
            raise ValueError("synonym_failure_rate must be between 0 and 1")
        if synonym_failure_rate > 0.15:
            return "C"
    if node_count <= 500:
        return "A"
    if node_count <= 2000:
        return "B"
    return "C"


def get_backend(name: str, root: str | Path, **kwargs):
    """Create a search backend by name (reversible adapter seam).

    ``auto`` follows the plan's growth trigger: Pattern A below 500 nodes,
    Pattern B (SQLite-FTS5) at 500 or more.  Pattern C is explicit
    (``onnx``/``qdrant``) because it requires optional infrastructure; use
    ``pattern_for(..., synonym_failure_rate=...)`` for the quality signal.
    """
    if name == "auto":
        node_count = kwargs.pop("node_count", None)
        if node_count is None:
            node_count = len(iter_concepts(root))
        name = "sqlite" if node_count > 500 else "local"
    if name == "local":
        kwargs.pop("db_path", None)
        return LocalSearchBackend(root, **kwargs)
    if name == "sqlite":
        from .sqlite_backend import SQLiteSearchBackend
        return SQLiteSearchBackend(root, **kwargs)
    if name == "onnx":
        from .onnx_backend import MicroOnnxBackend
        return MicroOnnxBackend(root, **kwargs)
    if name == "qdrant":
        from .qdrant_backend import QdrantBackend
        return QdrantBackend(root, **kwargs)
    raise ValueError(f"unknown backend: {name!r}")
