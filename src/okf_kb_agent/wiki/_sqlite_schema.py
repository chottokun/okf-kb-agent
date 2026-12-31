"""Derived SQLite schema definitions for time-axis, explicit relations, and rules.

All derived tables are idempotently rebuildable from canonical Markdown sources
and contain no weight/confidence/score columns.
"""
from __future__ import annotations

__all__ = [
    "DERIVED_SCHEMA_VERSION",
    "DERIVED_TABLES_SQL",
    "CLAIMS_FTS_SQL",
    "BASE_SCHEMA_SQL",
]

DERIVED_SCHEMA_VERSION = "1"

BASE_SCHEMA_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS okf_fts USING fts5(
    path UNINDEXED,
    type,
    title,
    description,
    tags,
    body,
    tokenize = 'trigram'
);
CREATE TABLE IF NOT EXISTS okf_edges(
    source_path TEXT NOT NULL,
    target_path TEXT NOT NULL,
    heading_scope TEXT NOT NULL,
    anchor_text TEXT NOT NULL,
    heading TEXT NOT NULL DEFAULT '',
    context TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS okf_edges_source
    ON okf_edges(source_path);
CREATE INDEX IF NOT EXISTS okf_edges_target
    ON okf_edges(target_path);
CREATE TABLE IF NOT EXISTS okf_files(
    path TEXT PRIMARY KEY,
    sha1 TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL
);
"""

DERIVED_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS okf_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS okf_nodes (
    node_key        TEXT PRIMARY KEY,
    display_path    TEXT NOT NULL,
    node_kind       TEXT NOT NULL CHECK(node_kind IN ('real', 'virtual_stub')),
    is_virtual_stub INTEGER NOT NULL DEFAULT 0 CHECK(is_virtual_stub IN (0, 1)),
    doc_type        TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL DEFAULT '',
    event_at        TEXT,
    event_precision TEXT CHECK(event_precision IN ('year','month','day','datetime')),
    recorded_at     TEXT,
    in_degree       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_okf_nodes_stub
    ON okf_nodes(is_virtual_stub, in_degree DESC);

CREATE TABLE IF NOT EXISTS claims (
    claim_id            TEXT PRIMARY KEY,
    note_path           TEXT NOT NULL,
    claim_key           TEXT NOT NULL,
    section             TEXT,
    text                TEXT NOT NULL,
    recorded_at         TEXT NOT NULL,
    valid_from          TEXT NOT NULL,
    valid_to            TEXT,
    event_at            TEXT,
    event_precision     TEXT CHECK(event_precision IN ('year','month','day','datetime')),
    replace_reason      TEXT NOT NULL DEFAULT 'initial'
                            CHECK(replace_reason IN ('initial','revision','correction')),
    supersedes_claim_id TEXT,
    evidence_ref        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_claims_note_valid
    ON claims(note_path, valid_from, valid_to);
CREATE INDEX IF NOT EXISTS idx_claims_valid
    ON claims(valid_from, valid_to);
CREATE INDEX IF NOT EXISTS idx_claims_event
    ON claims(event_at, event_precision);
CREATE INDEX IF NOT EXISTS idx_claims_supersedes
    ON claims(supersedes_claim_id);

CREATE TABLE IF NOT EXISTS explicit_relations (
    edge_id         TEXT PRIMARY KEY,
    src_note        TEXT NOT NULL,
    rel             TEXT NOT NULL,
    canonical_rel   TEXT NOT NULL,
    dst_node        TEXT NOT NULL,
    dst_is_stub     INTEGER NOT NULL DEFAULT 0 CHECK(dst_is_stub IN (0, 1)),
    event_at        TEXT,
    event_precision TEXT CHECK(event_precision IN ('year','month','day','datetime')),
    event_inherited INTEGER NOT NULL DEFAULT 0 CHECK(event_inherited IN (0, 1)),
    tags_json       TEXT NOT NULL DEFAULT '[]',
    recorded_at     TEXT NOT NULL,
    valid_from      TEXT NOT NULL,
    valid_to        TEXT,
    source_file     TEXT NOT NULL,
    evidence_ref    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exprel_src
    ON explicit_relations(src_note, canonical_rel);
CREATE INDEX IF NOT EXISTS idx_exprel_dst
    ON explicit_relations(dst_node, canonical_rel);
CREATE INDEX IF NOT EXISTS idx_exprel_rel
    ON explicit_relations(canonical_rel);
CREATE INDEX IF NOT EXISTS idx_exprel_event
    ON explicit_relations(event_at, event_precision);

CREATE TABLE IF NOT EXISTS relation_rules_cache (
    rel            TEXT PRIMARY KEY,
    canonical_rel  TEXT NOT NULL,
    parent         TEXT,
    inverse        TEXT,
    transitive     INTEGER NOT NULL DEFAULT 0 CHECK(transitive IN (0, 1)),
    symmetric      INTEGER NOT NULL DEFAULT 0 CHECK(symmetric IN (0, 1)),
    aliases_json   TEXT NOT NULL DEFAULT '[]',
    disabled       INTEGER NOT NULL DEFAULT 0 CHECK(disabled IN (0, 1)),
    disable_reason TEXT
);

CREATE TABLE IF NOT EXISTS relation_candidates (
    candidate_id    TEXT PRIMARY KEY,
    src_id          TEXT NOT NULL,
    dst_id          TEXT NOT NULL,
    inferred_type   TEXT NOT NULL CHECK(inferred_type IN ('inverse','transitive','symmetric','parent_rollup')),
    resolved_rel    TEXT NOT NULL,
    source_relation TEXT NOT NULL,
    derivation_kind TEXT NOT NULL DEFAULT 'inferred' CHECK(derivation_kind IN ('explicit_link','inferred')),
    rule_id         TEXT NOT NULL,
    path_json       TEXT NOT NULL,
    evidence_ref    TEXT NOT NULL,
    hop_count       INTEGER NOT NULL DEFAULT 1,
    status          TEXT NOT NULL DEFAULT 'candidate' CHECK(status IN ('candidate'))
);
CREATE INDEX IF NOT EXISTS idx_relcand_src
    ON relation_candidates(src_id, resolved_rel);
CREATE INDEX IF NOT EXISTS idx_relcand_dst
    ON relation_candidates(dst_id, resolved_rel);
CREATE INDEX IF NOT EXISTS idx_relcand_type
    ON relation_candidates(inferred_type);
"""

CLAIMS_FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS claims_fts USING fts5(
    claim_id UNINDEXED,
    note_path UNINDEXED,
    text,
    tokenize = 'trigram'
);
"""
