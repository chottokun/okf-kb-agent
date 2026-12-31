"""Temporal claim queries (``--as-of``, ``--event-as-of``, range) and history tracing.

Keeps recorded time (KB observation) and event time (occurrence) strictly
separated. No weight, confidence, or score columns are returned.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .search import is_admin_file
from .sqlite_backend import SQLiteSearchBackend, _build_fts_query
from .time_axis import (
    match_event_as_of,
    match_event_range,
    normalize_recorded_at,
    parse_event_time,
)

__all__ = ["claim_history", "search_claims"]

_WEAKNESS_ORDER = {
    "unknown": 3,
    "coarse_overlap": 2,
    "exact_match": 1,
    "before": 0,
    "after": 0,
}


def _combine_event_status(statuses: list[str]) -> str:
    if not statuses:
        return "exact_match"
    return max(statuses, key=lambda s: _WEAKNESS_ORDER.get(s, 0))


def _make_snippet(text: str, terms: list[str], max_len: int = 160) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_len:
        return cleaned
    lower = cleaned.casefold()
    pos = -1
    for term in terms:
        idx = lower.find(term.casefold())
        if idx >= 0:
            pos = idx
            break
    if pos < 0:
        return cleaned[:max_len].rstrip() + "…"
    start = max(0, pos - 40)
    end = min(len(cleaned), start + max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(cleaned) else ""
    return prefix + cleaned[start:end].strip() + suffix


def _recorded_valid(
    valid_from: str,
    valid_to: str | None,
    as_of_utc: str | None,
) -> bool:
    if as_of_utc is None:
        return valid_to is None
    if valid_from > as_of_utc:
        return False
    return valid_to is None or as_of_utc < valid_to


def search_claims(
    backend: SQLiteSearchBackend,
    query: str,
    *,
    limit: int = 10,
    as_of: str | None = None,
    event_as_of: str | None = None,
    event_from: str | None = None,
    event_to: str | None = None,
    strict_precision: bool = False,
    exclude_unknown_time: bool = False,
    include_admin: bool = False,
) -> dict[str, Any]:
    """Search derived ``claims`` with independent recorded/event time filters.

    Returns a dictionary containing ``hits`` (confirmed or coarse-overlap
    matches) and ``unknown_event_time`` (claims with ``event_at IS NULL`` when
    an event-time filter is active and ``exclude_unknown_time`` is False).
    """
    if limit <= 0:
        return {
            "query": query,
            "as_of": as_of,
            "event_as_of": event_as_of,
            "event_from": event_from,
            "event_to": event_to,
            "hits": [],
            "unknown_event_time": [],
        }

    as_of_utc = normalize_recorded_at(as_of, end_of_day=True) if as_of else None
    if as_of and as_of_utc is None:
        raise ValueError(f"invalid --as-of timestamp: {as_of!r}")

    et_as_of = parse_event_time(event_as_of) if event_as_of is not None else None
    et_from = parse_event_time(event_from) if event_from is not None else None
    et_to = parse_event_time(event_to) if event_to is not None else None
    has_event_filter = (et_as_of is not None) or (et_from is not None) or (et_to is not None)

    expression, terms = _build_fts_query(query)
    cols = (
        "c.claim_id, c.note_path, c.claim_key, c.section, c.text, "
        "c.recorded_at, c.valid_from, c.valid_to, c.event_at, "
        "c.event_precision, c.replace_reason, c.supersedes_claim_id, "
        "c.evidence_ref"
    )

    with backend._connection() as connection:
        rows: list[tuple[Any, ...]]
        if expression:
            try:
                rows = connection.execute(
                    f"SELECT {cols} FROM claims_fts f "
                    "JOIN claims c ON c.claim_id = f.claim_id "
                    "WHERE claims_fts MATCH ? "
                    "ORDER BY c.recorded_at DESC, c.note_path ASC, c.claim_id ASC",
                    (expression,),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            if not rows and any(len(t) < 3 for t in terms):
                # Fallback for 1-2 character terms under trigram tokenizer.
                like_clauses = " OR ".join("c.text LIKE ?" for _ in terms)
                like_params = [f"%{t}%" for t in terms]
                rows = connection.execute(
                    f"SELECT {cols} FROM claims c WHERE ({like_clauses}) "
                    "ORDER BY c.recorded_at DESC, c.note_path ASC, c.claim_id ASC",
                    like_params,
                ).fetchall()
        else:
            rows = connection.execute(
                f"SELECT {cols} FROM claims c "
                "ORDER BY c.recorded_at DESC, c.note_path ASC, c.claim_id ASC"
            ).fetchall()

    hits: list[dict[str, Any]] = []
    unknown_event_time: list[dict[str, Any]] = []

    for row in rows:
        (
            claim_id, note_path, claim_key, section, text,
            recorded_at, valid_from, valid_to, ev_at, ev_prec,
            replace_reason, supersedes_claim_id, evidence_ref,
        ) = row
        if not include_admin and is_admin_file(note_path):
            continue
        if not _recorded_valid(valid_from, valid_to, as_of_utc):
            continue

        if has_event_filter:
            if ev_at is None:
                if exclude_unknown_time:
                    continue
                item = {
                    "claim_id": claim_id,
                    "note_path": note_path,
                    "claim_key": claim_key,
                    "section": section,
                    "snippet": _make_snippet(text, terms),
                    "recorded_at": recorded_at,
                    "valid_from": valid_from,
                    "valid_to": valid_to,
                    "event_at": None,
                    "event_precision": None,
                    "event_time_match": "unknown",
                    "replace_reason": replace_reason,
                    "supersedes_claim_id": supersedes_claim_id,
                    "evidence_ref": evidence_ref,
                }
                unknown_event_time.append(item)
                continue

            statuses: list[str] = []
            matched = True
            if et_as_of is not None:
                ok, st = match_event_as_of(
                    ev_at, et_as_of,
                    strict_precision=strict_precision,
                    exclude_unknown=exclude_unknown_time,
                )
                if not ok:
                    matched = False
                statuses.append(st)
            if matched and (et_from is not None or et_to is not None):
                ok, st = match_event_range(
                    ev_at, et_from, et_to,
                    strict_precision=strict_precision,
                    exclude_unknown=exclude_unknown_time,
                )
                if not ok:
                    matched = False
                statuses.append(st)
            if not matched:
                continue
            ev_match = _combine_event_status(statuses)
        else:
            ev_match = "exact_match" if ev_at is not None else "unknown"

        if len(hits) < limit:
            hits.append({
                "claim_id": claim_id,
                "note_path": note_path,
                "claim_key": claim_key,
                "section": section,
                "snippet": _make_snippet(text, terms),
                "recorded_at": recorded_at,
                "valid_from": valid_from,
                "valid_to": valid_to,
                "event_at": ev_at,
                "event_precision": ev_prec,
                "event_time_match": ev_match,
                "replace_reason": replace_reason,
                "supersedes_claim_id": supersedes_claim_id,
                "evidence_ref": evidence_ref,
            })

    return {
        "query": query,
        "as_of": as_of_utc,
        "event_as_of": et_as_of.raw if et_as_of else None,
        "event_from": et_from.raw if et_from else None,
        "event_to": et_to.raw if et_to else None,
        "hits": hits,
        "unknown_event_time": unknown_event_time,
    }


def claim_history(
    backend: SQLiteSearchBackend,
    note_or_claim_id: str,
) -> list[dict[str, Any]]:
    """Return chronological revision history for a note path or claim ID."""
    target = note_or_claim_id.strip()
    if not target:
        return []
    cols = (
        "claim_id, note_path, claim_key, section, text, recorded_at, "
        "valid_from, valid_to, event_at, event_precision, replace_reason, "
        "supersedes_claim_id, evidence_ref"
    )
    with backend._connection() as connection:
        note_path = target
        row = connection.execute(
            "SELECT note_path FROM claims WHERE claim_id = ?", (target,)
        ).fetchone()
        if row is not None:
            note_path = row[0]
        rows = connection.execute(
            f"SELECT {cols} FROM claims WHERE note_path = ? "
            "ORDER BY recorded_at ASC, valid_from ASC, claim_id ASC",
            (note_path,),
        ).fetchall()

    return [
        {
            "claim_id": r[0],
            "note_path": r[1],
            "claim_key": r[2],
            "section": r[3],
            "snippet": _make_snippet(r[4], []),
            "recorded_at": r[5],
            "valid_from": r[6],
            "valid_to": r[7],
            "event_at": r[8],
            "event_precision": r[9],
            "replace_reason": r[10],
            "supersedes_claim_id": r[11],
            "evidence_ref": r[12],
        }
        for r in rows
    ]
