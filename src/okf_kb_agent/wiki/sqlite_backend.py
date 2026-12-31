"""Pattern B: SQLite FTS5 search plus adjacency-list, time-axis claims, and relation tables.

The Markdown files remain the source of truth.  ``SQLiteSearchBackend`` syncs
changed files incrementally into a single derived SQLite database, so the wiki
can be copied, versioned and rebuilt without a server process.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ._sqlite_schema import (
    BASE_SCHEMA_SQL,
    CLAIMS_FTS_SQL,
    DERIVED_SCHEMA_VERSION,
    DERIVED_TABLES_SQL,
)
from .model import (
    Concept,
    extract_sections,
    iter_concepts,
    load_concept,
    resolve_relation_target,
    scope_from_heading,
    scope_of,
)
from .relations_rules import RelationRuleSet, load_relation_rules
from .search import BackendUnavailable, SearchHit, is_admin_file
from .time_axis import extract_recorded_at, normalize_recorded_at, parse_event_time

__all__ = ["SQLiteSearchBackend", "fts5_available", "normalize_stub_key"]

_TERM_RE = re.compile(r"[0-9A-Za-z_\u0080-\u00ff\u0370-\u03ff\u3040-\u30ff\u4e00-\u9fff]+")


def normalize_stub_key(resolved_target: str) -> str:
    """Return the canonical lowercase POSIX key for a virtual stub node."""
    return resolved_target.strip().replace("\\", "/").lower()


def _build_fts_query(query: str) -> tuple[str, list[str]]:
    """Build an FTS5 MATCH expression and deduplicated term list.

    Splits on uppercase ``OR`` first, then uppercase ``AND`` within each
    disjunctive clause.  Clauses without ``AND`` retain Pattern B's implicit
    ``OR`` behaviour across their extracted terms; clauses with ``AND`` join
    their extracted terms with FTS5 ``AND``.  Standalone operator tokens are
    excluded from the returned term list.
    """
    def _quote(term: str) -> str:
        return '"' + term.replace('"', '""') + '"'

    clauses_fts: list[str] = []
    terms: list[str] = []
    seen: set[str] = set()

    def _add_term(term: str) -> None:
        key = term.casefold()
        if key not in seen:
            seen.add(key)
            terms.append(term)

    for raw_clause in re.split(r"\bOR\b", query or ""):
        clause = raw_clause.strip()
        if not clause:
            continue
        if re.search(r"\bAND\b", clause):
            clause_terms: list[str] = []
            for raw_part in re.split(r"\bAND\b", clause):
                part = raw_part.strip()
                if not part:
                    continue
                for term in _TERM_RE.findall(part):
                    _add_term(term)
                    clause_terms.append(_quote(term))
            if clause_terms:
                joined = " AND ".join(clause_terms)
                clauses_fts.append(f"({joined})" if len(clause_terms) > 1 else joined)
        else:
            clause_terms = []
            for term in _TERM_RE.findall(clause):
                _add_term(term)
                clause_terms.append(_quote(term))
            if clause_terms:
                joined = " OR ".join(clause_terms)
                clauses_fts.append(f"({joined})" if len(clause_terms) > 1 else joined)

    if not clauses_fts:
        return "", []
    if len(clauses_fts) == 1:
        inner = clauses_fts[0]
        if inner.startswith("(") and inner.endswith(")"):
            inner = inner[1:-1]
        return inner, terms
    return " OR ".join(clauses_fts), terms


def _normalize_filter(value: str | list[str] | None) -> set[str] | None:
    if not value:
        return None
    if isinstance(value, str):
        cleaned = value.strip().lower()
        return {cleaned} if cleaned else None
    cleaned = {str(item).strip().lower() for item in value if str(item).strip()}
    return cleaned or None


def fts5_available() -> bool:
    """Return True when the linked SQLite build includes FTS5."""
    try:
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute("CREATE VIRTUAL TABLE _fts_probe USING fts5(x)")
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    return True


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _short_hash(*parts: str) -> str:
    return hashlib.sha1("\0".join(parts).encode("utf-8")).hexdigest()[:16]


def _safe_event_at(value: Any) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    try:
        et = parse_event_time(value)
    except ValueError:
        return None, None
    if et is None:
        return None, None
    return et.raw, et.precision


def _extract_revisions(meta: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = meta.get("x-okfkb-revisions")
    if not isinstance(raw, list):
        return []
    revisions: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        reason = str(item.get("reason") or "revision").strip().lower()
        if reason != "revision":
            # Only revision history belongs in x-okfkb-revisions; corrections are overwritten in place.
            continue
        rec_at = normalize_recorded_at(item.get("recorded_at"))
        if not rec_at:
            continue
        summary = str(item.get("summary") or "").strip()
        if not summary:
            continue
        ev_at, ev_prec = _safe_event_at(item.get("event_at"))
        rev_id = item.get("id")
        if isinstance(rev_id, str) and rev_id.strip():
            claim_key = rev_id.strip()
        else:
            claim_key = "rev-" + _short_hash(rec_at, summary)[:12]
        revisions.append({
            "claim_key": claim_key,
            "recorded_at": rec_at,
            "event_at": ev_at,
            "event_precision": ev_prec,
            "summary": summary,
            "section": str(item.get("section")).strip() if item.get("section") else None,
        })
    revisions.sort(key=lambda r: (r["recorded_at"], r["claim_key"]))
    return revisions


class SQLiteSearchBackend:
    """Deterministic FTS5 + edge-table + time-axis + relations backend (Pattern B)."""

    def __init__(self, root: str | Path, *,
                 db_path: str | Path | None = None,
                 auto_sync: bool = True):
        self.root = Path(root)
        self.db_path = (Path(db_path) if db_path is not None
                        else self.root / ".okf" / "index.sqlite3")
        if not fts5_available():
            raise BackendUnavailable(
                "SQLite FTS5 is not available in this Python build")
        self._ensure_schema()
        if auto_sync:
            self.sync()

    # -- schema / sync -----------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.db_path)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _ensure_schema(self) -> None:
        base_and_derived = BASE_SCHEMA_SQL + "\n" + DERIVED_TABLES_SQL + "\n" + CLAIMS_FTS_SQL
        try:
            with self._connection() as connection:
                connection.executescript(base_and_derived)
        except sqlite3.OperationalError:
            fallback = base_and_derived.replace(
                "tokenize = 'trigram'", "tokenize = 'unicode61'"
            )
            with self._connection() as connection:
                connection.executescript(fallback)

    def sync(self, *, force: bool = False) -> dict[str, Any]:
        """Incrementally synchronise Markdown files and relation rules into SQLite."""
        concepts = {concept.rel: concept
                    for concept in iter_concepts(self.root)}
        ruleset = load_relation_rules(self.root)
        with self._connection() as connection:
            existing = {
                row[0]: row[1]
                for row in connection.execute(
                    "SELECT path, sha1 FROM okf_files")
            }
            meta = {
                row[0]: row[1]
                for row in connection.execute("SELECT key, value FROM okf_meta")
            }
            rules_changed = (
                meta.get("rules_sha1") != ruleset.rules_sha1
                or meta.get("schema_version") != DERIVED_SCHEMA_VERSION
            )
            existing_nodes = connection.execute(
                "SELECT COUNT(*) FROM okf_nodes WHERE is_virtual_stub = 0"
            ).fetchone()[0]
            if concepts and existing_nodes == 0:
                force = True

            indexed = removed = unchanged = 0
            for rel, concept in sorted(concepts.items()):
                path = concept.path
                stat = path.stat()
                digest = _sha1(path.read_bytes())
                if not force and existing.get(rel) == digest:
                    unchanged += 1
                    continue
                self._delete_document(connection, rel)
                self._insert_document(connection, rel, concept, concepts, ruleset, stat.st_mtime_ns)
                connection.execute(
                    "INSERT OR REPLACE INTO okf_files"
                    "(path, sha1, mtime_ns, size) VALUES (?, ?, ?, ?)",
                    (rel, digest, stat.st_mtime_ns, stat.st_size),
                )
                indexed += 1

            for rel in sorted(set(existing) - set(concepts)):
                self._delete_document(connection, rel)
                connection.execute(
                    "DELETE FROM okf_files WHERE path = ?", (rel,))
                removed += 1

            if force or rules_changed or indexed > 0 or removed > 0:
                self._sync_rules_cache(connection, ruleset)
                self._reconcile_relations_and_nodes(connection, concepts, ruleset)
                self._rebuild_relation_candidates(connection, ruleset)
                connection.execute(
                    "INSERT OR REPLACE INTO okf_meta(key, value) VALUES (?, ?)",
                    ("schema_version", DERIVED_SCHEMA_VERSION),
                )
                connection.execute(
                    "INSERT OR REPLACE INTO okf_meta(key, value) VALUES (?, ?)",
                    ("rules_sha1", ruleset.rules_sha1),
                )

        return {"indexed": indexed, "removed": removed,
                "unchanged": unchanged, "path": str(self.db_path)}

    def _insert_document(
        self,
        connection: sqlite3.Connection,
        rel: str,
        concept: Concept,
        concepts: Mapping[str, Concept],
        ruleset: RelationRuleSet,
        mtime_ns: int,
    ) -> None:
        connection.execute(
            "INSERT INTO okf_fts"
            "(path, type, title, description, tags, body) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (rel, concept.type, concept.title,
             concept.description, ", ".join(concept.tags),
             concept.body),
        )
        for link in concept.links:
            if link.external or link.resolved is None:
                continue
            target = concepts.get(link.resolved)
            scope = (link.section_scope
                     or (scope_of(target.meta) if target else "taxonomy"))
            connection.execute(
                "INSERT INTO okf_edges"
                "(source_path, target_path, heading_scope, "
                "anchor_text, heading, context) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (rel, link.resolved, scope, link.text,
                 link.heading, link.context),
            )

        recorded_at = extract_recorded_at(concept.meta, mtime_ns)
        note_ev_at, note_ev_prec = _safe_event_at(concept.meta.get("event_at"))

        connection.execute(
            "INSERT OR REPLACE INTO okf_nodes"
            "(node_key, display_path, node_kind, is_virtual_stub, doc_type, "
            "title, event_at, event_precision, recorded_at, in_degree) "
            "VALUES (?, ?, 'real', 0, ?, ?, ?, ?, ?, 0)",
            (rel, rel, concept.type, concept.title, note_ev_at, note_ev_prec, recorded_at),
        )

        # Claims: historical revisions (closed) + current note state (open)
        revisions = _extract_revisions(concept.meta)
        prev_claim_id: str | None = None
        for idx, rev in enumerate(revisions):
            claim_id = _short_hash(rel, rev["claim_key"], rev["recorded_at"])
            valid_from = rev["recorded_at"]
            valid_to = (
                revisions[idx + 1]["recorded_at"]
                if idx + 1 < len(revisions)
                else recorded_at
            )
            replace_reason = "initial" if idx == 0 else "revision"
            ev_ref = f"{rel}:frontmatter.x-okfkb-revisions[{idx}]"
            connection.execute(
                "INSERT OR REPLACE INTO claims"
                "(claim_id, note_path, claim_key, section, text, recorded_at, "
                "valid_from, valid_to, event_at, event_precision, replace_reason, "
                "supersedes_claim_id, evidence_ref) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    claim_id, rel, rev["claim_key"], rev["section"],
                    rev["summary"], rev["recorded_at"], valid_from, valid_to,
                    rev["event_at"], rev["event_precision"], replace_reason,
                    prev_claim_id, ev_ref,
                ),
            )
            connection.execute(
                "INSERT INTO claims_fts(claim_id, note_path, text) VALUES (?, ?, ?)",
                (claim_id, rel, rev["summary"]),
            )
            prev_claim_id = claim_id

        current_claim_id = _short_hash(rel, "__note__", recorded_at)
        current_text = "\n".join(
            part for part in (concept.title, concept.description, concept.body) if part
        )
        current_reason = "revision" if prev_claim_id is not None else "initial"
        connection.execute(
            "INSERT OR REPLACE INTO claims"
            "(claim_id, note_path, claim_key, section, text, recorded_at, "
            "valid_from, valid_to, event_at, event_precision, replace_reason, "
            "supersedes_claim_id, evidence_ref) "
            "VALUES (?, ?, '__note__', NULL, ?, ?, ?, NULL, ?, ?, ?, ?, ?)",
            (
                current_claim_id, rel, current_text, recorded_at, recorded_at,
                note_ev_at, note_ev_prec, current_reason, prev_claim_id, rel,
            ),
        )
        connection.execute(
            "INSERT INTO claims_fts(claim_id, note_path, text) VALUES (?, ?, ?)",
            (current_claim_id, rel, current_text),
        )

        # Explicit relations from frontmatter relations[]
        raw_relations = concept.meta.get("relations")
        if isinstance(raw_relations, list):
            for idx, item in enumerate(raw_relations):
                if not isinstance(item, Mapping):
                    continue
                rel_val = item.get("rel")
                target_val = item.get("target")
                if not isinstance(rel_val, str) or not rel_val.strip():
                    continue
                if not isinstance(target_val, str) or not target_val.strip():
                    continue
                resolved = resolve_relation_target(target_val)
                if resolved is None:
                    continue
                raw_rel = rel_val.strip()
                canonical_rel = ruleset.canonicalize(raw_rel)
                if resolved in concepts:
                    dst_node = resolved
                    dst_is_stub = 0
                else:
                    dst_node = normalize_stub_key(resolved)
                    dst_is_stub = 1

                if "event_at" in item and item["event_at"] is not None:
                    ev_at, ev_prec = _safe_event_at(item["event_at"])
                    ev_inherited = 0
                elif note_ev_at is not None:
                    ev_at, ev_prec = note_ev_at, note_ev_prec
                    ev_inherited = 1
                else:
                    ev_at, ev_prec, ev_inherited = None, None, 0

                tags_raw = item.get("tags")
                tags = (
                    [str(t).strip() for t in tags_raw if isinstance(t, str) and t.strip()]
                    if isinstance(tags_raw, list)
                    else []
                )
                edge_id = _short_hash(rel, raw_rel, dst_node, ev_at or "", str(idx))
                ev_ref = f"{rel}:frontmatter.relations[{idx}]"
                connection.execute(
                    "INSERT OR REPLACE INTO explicit_relations"
                    "(edge_id, src_note, rel, canonical_rel, dst_node, dst_is_stub, "
                    "event_at, event_precision, event_inherited, tags_json, "
                    "recorded_at, valid_from, valid_to, source_file, evidence_ref) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                    (
                        edge_id, rel, raw_rel, canonical_rel, dst_node, dst_is_stub,
                        ev_at, ev_prec, ev_inherited,
                        json.dumps(tags, ensure_ascii=False),
                        recorded_at, recorded_at, rel, ev_ref,
                    ),
                )

    @staticmethod
    def _sync_rules_cache(
        connection: sqlite3.Connection,
        ruleset: RelationRuleSet,
    ) -> None:
        connection.execute("DELETE FROM relation_rules_cache")
        for rel_name, rule in sorted(ruleset.rules.items()):
            connection.execute(
                "INSERT INTO relation_rules_cache"
                "(rel, canonical_rel, parent, inverse, transitive, symmetric, "
                "aliases_json, disabled, disable_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rel_name,
                    rule.canonical_rel,
                    rule.parent,
                    rule.inverse,
                    1 if rule.transitive else 0,
                    1 if rule.symmetric else 0,
                    json.dumps(list(rule.aliases), ensure_ascii=False),
                    1 if rule.disabled else 0,
                    rule.disable_reason,
                ),
            )

    @staticmethod
    def _reconcile_relations_and_nodes(
        connection: sqlite3.Connection,
        concepts: Mapping[str, Concept],
        ruleset: RelationRuleSet,
    ) -> None:
        """Promote newly realized stubs, canonicalize relations, and refresh in_degree."""
        real_lower = {k.lower(): k for k in concepts}
        rows = connection.execute(
            "SELECT edge_id, rel, dst_node, dst_is_stub FROM explicit_relations"
        ).fetchall()
        for edge_id, raw_rel, dst_node, dst_is_stub in rows:
            new_canonical = ruleset.canonicalize(raw_rel)
            if dst_node in concepts:
                new_dst, new_stub = dst_node, 0
            elif dst_node.lower() in real_lower:
                new_dst, new_stub = real_lower[dst_node.lower()], 0
            else:
                new_dst, new_stub = normalize_stub_key(dst_node), 1
            if (new_dst != dst_node) or (new_stub != dst_is_stub) or (new_canonical != raw_rel):
                connection.execute(
                    "UPDATE explicit_relations SET canonical_rel = ?, dst_node = ?, dst_is_stub = ? "
                    "WHERE edge_id = ?",
                    (new_canonical, new_dst, new_stub, edge_id),
                )

        # Rebuild virtual_stub rows from currently referenced explicit_relations targets
        connection.execute("DELETE FROM okf_nodes WHERE is_virtual_stub = 1")
        stub_rows = connection.execute(
            "SELECT dst_node, COUNT(*) FROM explicit_relations "
            "WHERE dst_is_stub = 1 GROUP BY dst_node ORDER BY dst_node"
        ).fetchall()
        for stub_key, in_deg in stub_rows:
            title = Path(stub_key).stem
            connection.execute(
                "INSERT OR REPLACE INTO okf_nodes"
                "(node_key, display_path, node_kind, is_virtual_stub, doc_type, "
                "title, event_at, event_precision, recorded_at, in_degree) "
                "VALUES (?, ?, 'virtual_stub', 1, 'stub', ?, NULL, NULL, NULL, ?)",
                (stub_key, stub_key, title, in_deg),
            )

        # Refresh in_degree on real nodes
        connection.execute(
            "UPDATE okf_nodes SET in_degree = 0 WHERE is_virtual_stub = 0"
        )
        real_deg_rows = connection.execute(
            "SELECT dst_node, COUNT(*) FROM explicit_relations "
            "WHERE dst_is_stub = 0 GROUP BY dst_node"
        ).fetchall()
        for node_key, in_deg in real_deg_rows:
            connection.execute(
                "UPDATE okf_nodes SET in_degree = ? "
                "WHERE node_key = ? AND is_virtual_stub = 0",
                (in_deg, node_key),
            )

    @staticmethod
    def _rebuild_relation_candidates(
        connection: sqlite3.Connection,
        ruleset: RelationRuleSet,
    ) -> None:
        """Populate 1-hop derived relation_candidates (inverse, symmetric, parent_rollup)."""
        connection.execute("DELETE FROM relation_candidates")
        if not ruleset.present:
            return
        rows = connection.execute(
            "SELECT src_note, rel, canonical_rel, dst_node, event_at, "
            "event_precision, evidence_ref FROM explicit_relations "
            "ORDER BY src_note, canonical_rel, dst_node, edge_id"
        ).fetchall()

        # Build parent map from active rules
        def _ancestors(rel_name: str) -> list[str]:
            anc: list[str] = []
            seen: set[str] = {rel_name}
            cur = ruleset.effective(rel_name)
            while cur is not None and not cur.disabled and cur.parent:
                if cur.parent in seen:
                    break
                parent_rule = ruleset.effective(cur.parent)
                if parent_rule is None or parent_rule.disabled:
                    break
                seen.add(parent_rule.rel)
                anc.append(parent_rule.rel)
                cur = parent_rule
            return anc

        inserted: set[str] = set()
        for src, raw_rel, can_rel, dst, ev_at, ev_prec, ev_ref in rows:
            rule = ruleset.effective(can_rel)
            if rule is None or rule.disabled:
                continue
            hop = [{
                "src": src,
                "rel": raw_rel,
                "dst": dst,
                "event_at": ev_at,
                "event_precision": ev_prec,
                "evidence_ref": ev_ref,
            }]
            path_json = json.dumps(hop, ensure_ascii=False, sort_keys=True)

            if rule.symmetric:
                cand_id = _short_hash(dst, src, "symmetric", can_rel, path_json)
                if cand_id not in inserted:
                    inserted.add(cand_id)
                    connection.execute(
                        "INSERT INTO relation_candidates"
                        "(candidate_id, src_id, dst_id, inferred_type, resolved_rel, "
                        "source_relation, derivation_kind, rule_id, path_json, "
                        "evidence_ref, hop_count, status) "
                        "VALUES (?, ?, ?, 'symmetric', ?, ?, 'inferred', ?, ?, ?, 1, 'candidate')",
                        (cand_id, dst, src, can_rel, raw_rel,
                         f"symmetric:{can_rel}", path_json, ev_ref),
                    )
            elif rule.inverse:
                inv_rel = rule.inverse
                cand_id = _short_hash(dst, src, "inverse", inv_rel, path_json)
                if cand_id not in inserted:
                    inserted.add(cand_id)
                    connection.execute(
                        "INSERT INTO relation_candidates"
                        "(candidate_id, src_id, dst_id, inferred_type, resolved_rel, "
                        "source_relation, derivation_kind, rule_id, path_json, "
                        "evidence_ref, hop_count, status) "
                        "VALUES (?, ?, ?, 'inverse', ?, ?, 'inferred', ?, ?, ?, 1, 'candidate')",
                        (cand_id, dst, src, inv_rel, raw_rel,
                         f"inverse:{can_rel}->{inv_rel}", path_json, ev_ref),
                    )

            for anc_rel in _ancestors(can_rel):
                cand_id = _short_hash(src, dst, "parent_rollup", anc_rel, path_json)
                if cand_id not in inserted:
                    inserted.add(cand_id)
                    connection.execute(
                        "INSERT INTO relation_candidates"
                        "(candidate_id, src_id, dst_id, inferred_type, resolved_rel, "
                        "source_relation, derivation_kind, rule_id, path_json, "
                        "evidence_ref, hop_count, status) "
                        "VALUES (?, ?, ?, 'parent_rollup', ?, ?, 'inferred', ?, ?, ?, 1, 'candidate')",
                        (cand_id, src, dst, anc_rel, raw_rel,
                         f"parent_rollup:{can_rel}->{anc_rel}", path_json, ev_ref),
                    )

    @staticmethod
    def _delete_document(connection: sqlite3.Connection, rel: str) -> None:
        connection.execute("DELETE FROM okf_fts WHERE path = ?", (rel,))
        connection.execute(
            "DELETE FROM okf_edges WHERE source_path = ?", (rel,))
        connection.execute("DELETE FROM claims WHERE note_path = ?", (rel,))
        connection.execute("DELETE FROM claims_fts WHERE note_path = ?", (rel,))
        connection.execute(
            "DELETE FROM explicit_relations WHERE src_note = ?", (rel,))
        connection.execute(
            "DELETE FROM okf_nodes WHERE node_key = ? AND is_virtual_stub = 0",
            (rel,),
        )

    # -- search ------------------------------------------------------------
    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        include_admin: bool = False,
        doc_type: str | list[str] | None = None,
        scope: str | list[str] | None = None,
    ) -> list[SearchHit]:
        """Search documents with SQLite FTS5 ``bm25()``.

        Supports explicit ``AND``/``OR`` boolean operators (with implicit ``OR``
        matching for plain multi-term queries) as well as ``include_admin``,
        ``doc_type``, and ``scope`` filters aligned with Pattern A
        (:class:`LocalSearchBackend`).  Trailing ``*`` wildcards, typo/stem
        fallback, and additive score ``breakdown`` remain Pattern A features.
        """
        expression, terms = _build_fts_query(query)
        if not terms or limit <= 0:
            return []
        types = _normalize_filter(doc_type)
        scopes = _normalize_filter(scope)
        base_sql = (
            "SELECT path, type, title, description, "
            "snippet(okf_fts, 5, '', '', '…', 20), "
            "bm25(okf_fts, 0.0, 1.0, 10.0, 4.0, 3.0, 1.0) AS rank "
            "FROM okf_fts WHERE okf_fts MATCH ? "
            "ORDER BY rank, path"
        )
        with self._connection() as connection:
            if include_admin and not types and not scopes:
                rows = connection.execute(
                    base_sql + " LIMIT ?",
                    (expression, limit),
                ).fetchall()
            else:
                rows = connection.execute(base_sql, (expression,)).fetchall()
        hits: list[SearchHit] = []
        for path, doc_type_col, title, description, snippet, rank in rows:
            if not include_admin and is_admin_file(path):
                continue
            if types:
                row_type = (doc_type_col or "").lower()
                path_lower = path.lower()
                if row_type not in types and not any(
                    path_lower.startswith(f"{t}s/") or path_lower.startswith(f"{t}/")
                    for t in types
                ):
                    continue
            if scopes:
                try:
                    concept = load_concept(self.root / path, self.root)
                except (OSError, ValueError):
                    continue
                if str(concept.meta.get("scope", "")).lower() not in scopes:
                    continue
            text = (title + " " + (snippet or "") + " " +
                    (description or "")).casefold()
            matched = sum(1 for term in terms if term.casefold() in text)
            # bm25 is lower-is-better (usually negative); expose higher-is-better.
            score = -float(rank) if rank is not None else 0.0
            hits.append(SearchHit(
                node=path, score=score, title=title or path,
                snippet=snippet or description or "", matched_terms=matched))
            if len(hits) >= limit:
                break
        if not hits and any(len(term) < 3 for term in terms):
            # Trigram indexes cannot match 1-2 character terms.
            from .search import LocalSearchBackend
            return LocalSearchBackend(
                self.root, use_ripgrep=False).search(
                    query,
                    limit=limit,
                    include_admin=include_admin,
                    doc_type=doc_type,
                    scope=scope,
                )
        return hits

    # -- virtual stubs -----------------------------------------------------
    def list_stubs(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List derived virtual stub nodes ordered by in-degree descending."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT node_key, display_path, title, in_degree "
                "FROM okf_nodes WHERE is_virtual_stub = 1 "
                "ORDER BY in_degree DESC, node_key ASC LIMIT ?",
                (limit,),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for node_key, display_path, title, in_degree in rows:
                prov_rows = connection.execute(
                    "SELECT src_note, rel, canonical_rel, evidence_ref "
                    "FROM explicit_relations "
                    "WHERE dst_node = ? AND dst_is_stub = 1 "
                    "ORDER BY src_note, canonical_rel, evidence_ref",
                    (node_key,),
                ).fetchall()
                result.append({
                    "node_key": node_key,
                    "display_path": display_path,
                    "title": title,
                    "node_kind": "virtual_stub",
                    "is_virtual_stub": True,
                    "in_degree": in_degree,
                    "provenance": [
                        {
                            "src_note": r[0],
                            "rel": r[1],
                            "canonical_rel": r[2],
                            "evidence_ref": r[3],
                        }
                        for r in prov_rows
                    ],
                })
        return result

    # -- graph driver interface -------------------------------------------
    def get_outgoing_edges(self, source_path: str) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT source_path, target_path, heading_scope, "
                "anchor_text, heading, context FROM okf_edges "
                "WHERE source_path = ? ORDER BY target_path, anchor_text",
                (source_path,),
            ).fetchall()
        keys = ("source_path", "target_path", "heading_scope",
                "anchor_text", "heading", "context")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def get_incoming_edges(self, target_path: str) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT source_path, target_path, heading_scope, "
                "anchor_text, heading, context FROM okf_edges "
                "WHERE target_path = ? ORDER BY source_path, anchor_text",
                (target_path,),
            ).fetchall()
        keys = ("source_path", "target_path", "heading_scope",
                "anchor_text", "heading", "context")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def search_keywords(self, query: str, top_k: int = 3) -> list[str]:
        return [hit.node for hit in self.search(query, limit=top_k)]

    def read_section(self, path: str, scope: str) -> str:
        concept = load_concept(self.root / path, self.root)
        raw = scope.strip()
        wanted = (scope_from_heading(raw.lstrip("# ").strip())
                  or raw.lstrip("# ").strip().casefold())
        for section in extract_sections(concept.body):
            if (section.scope and section.scope.casefold() == wanted) or (
                    section.heading.casefold() ==
                    raw.lstrip("# ").strip().casefold()):
                return section.text
        if concept.scope.casefold() == wanted:
            return concept.body
        return ""

    def stats(self) -> dict:
        with self._connection() as connection:
            documents = connection.execute(
                "SELECT COUNT(*) FROM okf_fts").fetchone()[0]
            edges = connection.execute(
                "SELECT COUNT(*) FROM okf_edges").fetchone()[0]
            files = connection.execute(
                "SELECT COUNT(*) FROM okf_files").fetchone()[0]
            nodes = connection.execute(
                "SELECT COUNT(*) FROM okf_nodes WHERE is_virtual_stub = 0").fetchone()[0]
            virtual_stubs = connection.execute(
                "SELECT COUNT(*) FROM okf_nodes WHERE is_virtual_stub = 1").fetchone()[0]
            claims = connection.execute(
                "SELECT COUNT(*) FROM claims").fetchone()[0]
            explicit_relations = connection.execute(
                "SELECT COUNT(*) FROM explicit_relations").fetchone()[0]
            relation_candidates = connection.execute(
                "SELECT COUNT(*) FROM relation_candidates").fetchone()[0]
        return {
            "backend": "sqlite",
            "db": str(self.db_path),
            "documents": documents,
            "edges": edges,
            "files": files,
            "nodes": nodes,
            "virtual_stubs": virtual_stubs,
            "claims": claims,
            "explicit_relations": explicit_relations,
            "relation_candidates": relation_candidates,
        }

    def close(self) -> None:
        # Connections are short-lived; retained for adapter symmetry.
        return None
