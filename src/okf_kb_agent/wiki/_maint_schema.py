"""Sidecar SQLite schema definitions for Phase 4 maintenance state.

Stores suppressions and correction audit records in
``<KB_ROOT>/.okf/maintenance.sqlite3`` (separate from the rebuildable
``index.sqlite3`` so ``rm .okf/index.sqlite3`` never drops operator history).

No weight, confidence, or score columns are permitted in any table.
"""
from __future__ import annotations

import os
from pathlib import Path

__all__ = [
    "CANDIDATE_KINDS",
    "CORRECTION_STATUSES",
    "DEFAULT_MAINT_DB_RELPATH",
    "MAINT_DB_ENV_VAR",
    "MAINT_SCHEMA_SQL",
    "MAINT_SCHEMA_VERSION",
    "TTL_MODES",
    "resolve_maint_db_path",
]

MAINT_SCHEMA_VERSION = "1"
DEFAULT_MAINT_DB_RELPATH = ".okf/maintenance.sqlite3"
MAINT_DB_ENV_VAR = "OKF_MAINT_DB"

CANDIDATE_KINDS: tuple[str, ...] = (
    "relation_fold",
    "stub_merge",
    "unregistered_relation",
    "relation_candidate",
    "relation_conflict",
    "correction",
)

TTL_MODES: tuple[str, ...] = (
    "ttl",
    "permanent",
    "conditional",
)

CORRECTION_STATUSES: tuple[str, ...] = (
    "applied",
    "dry_run_ok",
    "needs_owner_review",
    "validation_failed",
    "ambiguous_target",
    "target_not_found",
    "apply_failed_rolled_back",
)

MAINT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS maint_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS suppressions (
    candidate_key      TEXT PRIMARY KEY,
    candidate_kind     TEXT NOT NULL CHECK(candidate_kind IN (
        'relation_fold',
        'stub_merge',
        'unregistered_relation',
        'relation_candidate',
        'relation_conflict',
        'correction'
    )),
    reason             TEXT NOT NULL CHECK(length(trim(reason)) > 0),
    rejected_at        TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    ttl_mode           TEXT NOT NULL CHECK(ttl_mode IN ('ttl', 'permanent', 'conditional')),
    expires_at         TEXT,
    reeval_rules_json  TEXT,
    reeval_note        TEXT,
    evidence_hash      TEXT NOT NULL,
    evidence_json      TEXT NOT NULL,
    reject_count       INTEGER NOT NULL DEFAULT 1 CHECK(reject_count >= 1),
    last_resurfaced_at TEXT,
    actor              TEXT NOT NULL DEFAULT 'operator'
);
CREATE INDEX IF NOT EXISTS idx_suppressions_kind
    ON suppressions(candidate_kind);
CREATE INDEX IF NOT EXISTS idx_suppressions_expires
    ON suppressions(expires_at);
CREATE INDEX IF NOT EXISTS idx_suppressions_reject_count
    ON suppressions(reject_count DESC);

CREATE TABLE IF NOT EXISTS correction_records (
    record_id              TEXT PRIMARY KEY,
    created_at             TEXT NOT NULL,
    status                 TEXT NOT NULL CHECK(status IN (
        'applied',
        'dry_run_ok',
        'needs_owner_review',
        'validation_failed',
        'ambiguous_target',
        'target_not_found',
        'apply_failed_rolled_back'
    )),
    reason                 TEXT NOT NULL CHECK(length(trim(reason)) > 0),
    actor                  TEXT NOT NULL DEFAULT 'operator',
    target_files_json      TEXT NOT NULL,
    patch_diff             TEXT NOT NULL,
    patch_sha256           TEXT NOT NULL,
    high_impact            INTEGER NOT NULL DEFAULT 0 CHECK(high_impact IN (0, 1)),
    impact_reasons_json    TEXT NOT NULL DEFAULT '[]',
    forced_high_impact     INTEGER NOT NULL DEFAULT 0 CHECK(forced_high_impact IN (0, 1)),
    git_apply_check        TEXT NOT NULL CHECK(git_apply_check IN (
        'passed', 'failed', 'skipped_non_git', 'not_run'
    )),
    patch_check            TEXT NOT NULL CHECK(patch_check IN ('passed', 'failed', 'not_run')),
    frontmatter_check      TEXT NOT NULL CHECK(frontmatter_check IN ('passed', 'failed', 'not_run')),
    validate_check         TEXT NOT NULL CHECK(validate_check IN ('passed', 'failed', 'not_run')),
    validation_errors_json TEXT NOT NULL DEFAULT '[]',
    db_rebuilt             INTEGER NOT NULL DEFAULT 0 CHECK(db_rebuilt IN (0, 1)),
    commit_status          TEXT NOT NULL DEFAULT 'not_requested' CHECK(commit_status IN (
        'not_requested', 'committed', 'failed', 'skipped_non_git'
    )),
    commit_sha             TEXT
);
CREATE INDEX IF NOT EXISTS idx_correction_created
    ON correction_records(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_correction_status
    ON correction_records(status, created_at DESC);
"""


def resolve_maint_db_path(
    root: str | Path,
    maint_db: str | Path | None = None,
) -> Path:
    """Resolve the maintenance sidecar SQLite path.

    Precedence: explicit ``maint_db`` > ``OKF_MAINT_DB`` env var >
    ``<root>/.okf/maintenance.sqlite3``.
    """
    if maint_db is not None and str(maint_db).strip():
        return Path(maint_db)
    env_val = os.environ.get(MAINT_DB_ENV_VAR, "").strip()
    if env_val:
        return Path(env_val)
    return Path(root) / DEFAULT_MAINT_DB_RELPATH
