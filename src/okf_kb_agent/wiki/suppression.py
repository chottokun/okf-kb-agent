"""Suppression list persistence, candidate key normalization, and resurfacing logic.

Stored in the sidecar ``maintenance.sqlite3`` database so rebuilding
``index.sqlite3`` never discards operator rejections.

Read operations (``list``, ``get``, ``lookup_map``, ``prune(apply=False)``)
never create the sidecar database file when it does not exist. Only ``add``
(and ``prune(apply=True)`` / ``remove`` when the DB already exists) mutates it.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ._maint_schema import (
    CANDIDATE_KINDS,
    MAINT_SCHEMA_SQL,
    MAINT_SCHEMA_VERSION,
    TTL_MODES,
    resolve_maint_db_path,
)

__all__ = [
    "DEFAULT_TTL_DAYS",
    "SuppressionEntry",
    "SuppressionStore",
    "canonical_json",
    "compute_evidence_hash",
    "evaluate_suppression",
    "fold_norm",
    "key_token",
    "make_candidate_key",
    "parse_utc_timestamp",
    "usage_bucket",
    "utc_now_iso",
]

DEFAULT_TTL_DAYS = 90
_VALID_KINDS = frozenset(CANDIDATE_KINDS)
_VALID_TTL_MODES = frozenset(TTL_MODES)


def utc_now_iso(now: datetime | None = None) -> str:
    """Format a UTC datetime as ``YYYY-MM-DDTHH:MM:SS.ffffffZ``."""
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_utc_timestamp(value: str | datetime) -> datetime:
    """Parse an ISO-8601 UTC timestamp string (or normalize a datetime)."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def key_token(value: str) -> str:
    """Minimal normalization for candidate key identity (case and whitespace only)."""
    return re.sub(r"\s+", " ", value.strip()).casefold()


def fold_norm(value: str) -> str:
    """Stronger normalization for similarity checks (separators and conservative singular)."""
    s = re.sub(r"[\s\-_]+", "_", value.strip().casefold()).strip("_")
    if not s:
        return ""
    parts = s.split("_")
    last = parts[-1]
    if len(last) > 4 and last.endswith("ies"):
        parts[-1] = last[:-3] + "y"
    elif len(last) > 3 and last.endswith("s") and not last.endswith(("ss", "us", "is")):
        parts[-1] = last[:-1]
    return "_".join(parts)


def usage_bucket(count: int) -> str:
    """Coarse usage bucket so minor count fluctuations do not trigger resurfacing."""
    if count <= 0:
        return "0"
    if count <= 2:
        return "1-2"
    if count <= 9:
        return "3-9"
    if count <= 49:
        return "10-49"
    return "50+"


def canonical_json(payload: Any) -> str:
    """Serialize JSON deterministically for hashing and storage."""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def compute_evidence_hash(payload: Mapping[str, Any]) -> str:
    """Return the 64-char SHA-256 hex digest of a canonical evidence JSON payload."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def make_candidate_key(
    candidate_kind: str,
    *parts: str,
    inferred_type: str | None = None,
    mismatch_type: str | None = None,
    note_path: str | None = None,
) -> str:
    """Build a deterministic ``<candidate_kind>:<payload>`` key.

    Pair-based kinds (``relation_fold``, ``stub_merge``, ``correction``,
    symmetric ``relation_candidate``, ``relation_conflict``) are order-independent.
    Directed ``relation_candidate`` kinds preserve direction.
    """
    kind = candidate_kind.strip()
    if kind not in _VALID_KINDS:
        raise ValueError(f"unknown candidate_kind: {candidate_kind!r}")

    if kind in ("relation_fold", "stub_merge"):
        if len(parts) != 2:
            raise ValueError(f"{kind} requires exactly 2 items")
        a, b = sorted((key_token(parts[0]), key_token(parts[1])))
        return f"{kind}:{a}|{b}"

    if kind == "unregistered_relation":
        if len(parts) != 1:
            raise ValueError("unregistered_relation requires exactly 1 item")
        return f"unregistered_relation:{key_token(parts[0])}"

    if kind == "relation_candidate":
        if len(parts) != 3 or not inferred_type:
            raise ValueError("relation_candidate requires inferred_type and (src, rel, dst)")
        it = key_token(inferred_type)
        src, rel, dst = key_token(parts[0]), key_token(parts[1]), key_token(parts[2])
        if it == "symmetric":
            a, b = sorted((src, dst))
            return f"relation_candidate:symmetric:{a}|{rel}|{b}"
        return f"relation_candidate:{it}:{src}|{rel}|{dst}"

    if kind == "relation_conflict":
        if len(parts) != 4 or not mismatch_type:
            raise ValueError("relation_conflict requires mismatch_type and (src, r1, dst, r2)")
        mt = key_token(mismatch_type)
        src, r1, dst, r2 = (key_token(p) for p in parts)
        pair = sorted((f"{src}>{r1}>{dst}", f"{dst}>{r2}>{src}"))
        return f"relation_conflict:{mt}:{pair[0]}|{pair[1]}"

    # correction
    if len(parts) != 2 or not note_path:
        raise ValueError("correction requires note_path and 2 claim IDs")
    np_tok = key_token(note_path.replace("\\", "/"))
    a, b = sorted((key_token(parts[0]), key_token(parts[1])))
    return f"correction:{np_tok}|{a}|{b}"


@dataclass(frozen=True)
class SuppressionEntry:
    """One row from the ``suppressions`` table."""

    candidate_key: str
    candidate_kind: str
    reason: str
    rejected_at: str
    updated_at: str
    ttl_mode: str
    expires_at: str | None
    reeval_rules_json: str | None
    reeval_note: str | None
    evidence_hash: str
    evidence_json: str
    reject_count: int
    last_resurfaced_at: str | None
    actor: str

    def reeval_rules(self) -> dict[str, Any]:
        if not self.reeval_rules_json:
            return {}
        try:
            data = json.loads(self.reeval_rules_json)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def evidence(self) -> dict[str, Any]:
        try:
            data = json.loads(self.evidence_json)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def is_expired(self, now_utc: datetime | str | None = None) -> bool:
        if self.ttl_mode != "ttl" or self.expires_at is None:
            return False
        now_dt = parse_utc_timestamp(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        return now_dt >= parse_utc_timestamp(self.expires_at)

    def as_dict(self) -> dict[str, Any]:
        return {
            "candidate_key": self.candidate_key,
            "candidate_kind": self.candidate_kind,
            "reason": self.reason,
            "rejected_at": self.rejected_at,
            "updated_at": self.updated_at,
            "ttl_mode": self.ttl_mode,
            "expires_at": self.expires_at,
            "reeval_rules": self.reeval_rules(),
            "reeval_note": self.reeval_note,
            "evidence_hash": self.evidence_hash,
            "evidence": self.evidence(),
            "reject_count": self.reject_count,
            "last_resurfaced_at": self.last_resurfaced_at,
            "actor": self.actor,
        }


def _check_reeval_rules(
    entry: SuppressionEntry,
    current_metrics: Mapping[str, Any] | None,
) -> bool:
    if not current_metrics:
        return False
    rules = entry.reeval_rules()
    if not rules:
        return False

    min_usage = rules.get("min_usage_count")
    if isinstance(min_usage, (int, float)):
        cur_usage = current_metrics.get("usage_count")
        if isinstance(cur_usage, (int, float)) and cur_usage >= min_usage:
            return True

    if rules.get("on_rules_change"):
        stored_ev = entry.evidence()
        old_sha = stored_ev.get("rules_sha1")
        new_sha = current_metrics.get("rules_sha1")
        if old_sha is not None and new_sha is not None and str(old_sha) != str(new_sha):
            return True

    return False


def evaluate_suppression(
    entry: SuppressionEntry,
    current_evidence_hash: str,
    current_metrics: Mapping[str, Any] | None = None,
    now_utc: datetime | str | None = None,
) -> tuple[str, str | None]:
    """Evaluate whether a suppressed candidate stays suppressed or resurfaces.

    Priority rules:
    - ``permanent``: ALWAYS suppressed (only manual ``remove`` clears it).
    - ``ttl``: expired -> ``ttl_expired``; else evidence change ->
      ``evidence_changed``; else reeval trigger -> ``reeval_trigger``.
    - ``conditional``: evidence change -> ``evidence_changed``; else reeval
      trigger -> ``reeval_trigger``.
    """
    if entry.ttl_mode == "permanent":
        return ("suppressed", None)

    now_dt = parse_utc_timestamp(now_utc) if now_utc is not None else datetime.now(timezone.utc)

    if entry.ttl_mode == "ttl":
        if entry.expires_at is not None and now_dt >= parse_utc_timestamp(entry.expires_at):
            return ("resurfaced", "ttl_expired")

    if entry.evidence_hash != current_evidence_hash:
        return ("resurfaced", "evidence_changed")

    if _check_reeval_rules(entry, current_metrics):
        return ("resurfaced", "reeval_trigger")

    return ("suppressed", None)


def _row_to_entry(row: sqlite3.Row) -> SuppressionEntry:
    return SuppressionEntry(
        candidate_key=row["candidate_key"],
        candidate_kind=row["candidate_kind"],
        reason=row["reason"],
        rejected_at=row["rejected_at"],
        updated_at=row["updated_at"],
        ttl_mode=row["ttl_mode"],
        expires_at=row["expires_at"],
        reeval_rules_json=row["reeval_rules_json"],
        reeval_note=row["reeval_note"],
        evidence_hash=row["evidence_hash"],
        evidence_json=row["evidence_json"],
        reject_count=int(row["reject_count"]),
        last_resurfaced_at=row["last_resurfaced_at"],
        actor=row["actor"],
    )


class SuppressionStore:
    """SQLite-backed suppression list stored in ``maintenance.sqlite3``."""

    def __init__(
        self,
        root: str | Path,
        *,
        maint_db: str | Path | None = None,
    ):
        self.root = Path(root)
        self.db_path = resolve_maint_db_path(self.root, maint_db)

    def exists(self) -> bool:
        return self.db_path.is_file()

    def _ensure_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(MAINT_SCHEMA_SQL)
            conn.execute(
                "INSERT OR REPLACE INTO maint_meta(key, value) VALUES (?, ?)",
                ("schema_version", MAINT_SCHEMA_VERSION),
            )
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write:
            self._ensure_db()
            conn = sqlite3.connect(str(self.db_path))
        else:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            if write:
                conn.commit()
        except Exception:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()

    def add(
        self,
        candidate_key: str,
        candidate_kind: str,
        *,
        reason: str,
        evidence_hash: str,
        evidence_json: str | Mapping[str, Any] = "{}",
        ttl_mode: str = "ttl",
        ttl_days: int | None = DEFAULT_TTL_DAYS,
        reeval_rules: Mapping[str, Any] | None = None,
        reeval_note: str | None = None,
        actor: str = "operator",
        now_utc: datetime | str | None = None,
    ) -> SuppressionEntry:
        key = candidate_key.strip()
        kind = candidate_kind.strip()
        if not key:
            raise ValueError("candidate_key must not be empty")
        if kind not in _VALID_KINDS:
            raise ValueError(f"invalid candidate_kind: {candidate_kind!r}")
        if not key.startswith(f"{kind}:"):
            raise ValueError(
                f"candidate_key {key!r} does not match candidate_kind {kind!r} prefix"
            )
        reason_clean = reason.strip()
        if not reason_clean:
            raise ValueError("reason must not be empty")
        if ttl_mode not in _VALID_TTL_MODES:
            raise ValueError(f"invalid ttl_mode: {ttl_mode!r}")

        ev_hash = evidence_hash.strip()
        if not ev_hash:
            raise ValueError("evidence_hash must not be empty")
        if isinstance(evidence_json, Mapping):
            ev_json_str = canonical_json(evidence_json)
        else:
            ev_json_str = str(evidence_json or "{}")

        now_dt = parse_utc_timestamp(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        now_iso = utc_now_iso(now_dt)

        expires_at: str | None
        if ttl_mode == "permanent":
            expires_at = None
        elif ttl_mode == "conditional":
            expires_at = None
            if not reeval_rules:
                raise ValueError("ttl_mode='conditional' requires non-empty reeval_rules")
        else:
            days = DEFAULT_TTL_DAYS if ttl_days is None else int(ttl_days)
            if days <= 0:
                raise ValueError("ttl_days must be > 0")
            expires_at = utc_now_iso(now_dt + timedelta(days=days))

        rules_json_str = canonical_json(dict(reeval_rules)) if reeval_rules else None
        note_str = reeval_note.strip() if reeval_note and reeval_note.strip() else None
        actor_str = actor.strip() if actor and actor.strip() else "operator"

        with self._connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO suppressions (
                    candidate_key, candidate_kind, reason, rejected_at, updated_at,
                    ttl_mode, expires_at, reeval_rules_json, reeval_note,
                    evidence_hash, evidence_json, reject_count, last_resurfaced_at, actor
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?)
                ON CONFLICT(candidate_key) DO UPDATE SET
                    candidate_kind = excluded.candidate_kind,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at,
                    ttl_mode = excluded.ttl_mode,
                    expires_at = excluded.expires_at,
                    reeval_rules_json = excluded.reeval_rules_json,
                    reeval_note = excluded.reeval_note,
                    evidence_hash = excluded.evidence_hash,
                    evidence_json = excluded.evidence_json,
                    reject_count = suppressions.reject_count + 1,
                    actor = excluded.actor
                """,
                (
                    key, kind, reason_clean, now_iso, now_iso,
                    ttl_mode, expires_at, rules_json_str, note_str,
                    ev_hash, ev_json_str, actor_str,
                ),
            )
            row = conn.execute(
                "SELECT * FROM suppressions WHERE candidate_key = ?",
                (key,),
            ).fetchone()
        assert row is not None
        return _row_to_entry(row)

    def get(self, candidate_key: str) -> SuppressionEntry | None:
        if not self.exists():
            return None
        with self._connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM suppressions WHERE candidate_key = ?",
                (candidate_key.strip(),),
            ).fetchone()
        return _row_to_entry(row) if row is not None else None

    def list(
        self,
        *,
        kind: str | None = None,
        status: str = "all",
        now_utc: datetime | str | None = None,
    ) -> list[SuppressionEntry]:
        if status not in ("active", "expired", "all"):
            raise ValueError(f"invalid status filter: {status!r}")
        if kind is not None and kind not in _VALID_KINDS:
            raise ValueError(f"invalid candidate_kind: {kind!r}")
        if not self.exists():
            return []
        query = "SELECT * FROM suppressions"
        params: list[Any] = []
        if kind is not None:
            query += " WHERE candidate_kind = ?"
            params.append(kind)
        query += " ORDER BY candidate_key ASC"
        with self._connection(write=False) as conn:
            rows = conn.execute(query, params).fetchall()
        entries = [_row_to_entry(r) for r in rows]
        if status == "all":
            return entries
        now_dt = parse_utc_timestamp(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        if status == "expired":
            return [e for e in entries if e.is_expired(now_dt)]
        return [e for e in entries if not e.is_expired(now_dt)]

    def lookup_map(self) -> dict[str, SuppressionEntry]:
        return {entry.candidate_key: entry for entry in self.list(status="all")}

    def remove(self, candidate_key: str) -> bool:
        if not self.exists():
            return False
        with self._connection(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM suppressions WHERE candidate_key = ?",
                (candidate_key.strip(),),
            )
            return cur.rowcount > 0

    def prune(
        self,
        *,
        apply: bool = False,
        now_utc: datetime | str | None = None,
    ) -> list[SuppressionEntry]:
        if not self.exists():
            return []
        now_dt = parse_utc_timestamp(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        expired = self.list(status="expired", now_utc=now_dt)
        if apply and expired:
            keys = [e.candidate_key for e in expired]
            placeholders = ",".join("?" for _ in keys)
            with self._connection(write=True) as conn:
                conn.execute(
                    f"DELETE FROM suppressions WHERE candidate_key IN ({placeholders})",
                    keys,
                )
        return expired

    def list_promotion_candidates(
        self,
        *,
        threshold: int = 3,
        limit: int = 5,
    ) -> list[SuppressionEntry]:
        if not self.exists():
            return []
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM suppressions WHERE reject_count >= ? "
                "ORDER BY reject_count DESC, candidate_key ASC LIMIT ?",
                (int(threshold), int(limit)),
            ).fetchall()
        return [_row_to_entry(r) for r in rows]

    def list_attention_corrections(self, *, limit: int = 5) -> list[dict[str, Any]]:
        """Read recent correction_records needing attention (read-only, empty if absent)."""
        if not self.exists():
            return []
        statuses = ("needs_owner_review", "validation_failed", "apply_failed_rolled_back")
        placeholders = ",".join("?" for _ in statuses)
        with self._connection(write=False) as conn:
            rows = conn.execute(
                f"SELECT record_id, created_at, status, reason, target_files_json "
                f"FROM correction_records "
                f"WHERE status IN ({placeholders}) "
                f"ORDER BY created_at DESC, record_id ASC LIMIT ?",
                (*statuses, int(limit)),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            try:
                files = json.loads(r["target_files_json"])
            except json.JSONDecodeError:
                files = []
            items.append({
                "kind": "correction_record",
                "record_id": r["record_id"],
                "created_at": r["created_at"],
                "status": r["status"],
                "reason": r["reason"],
                "target_files": files if isinstance(files, list) else [],
            })
        return items
