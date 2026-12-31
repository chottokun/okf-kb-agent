"""Deterministic relation expansion, duplicate reconciliation, concept pulls, and transitive traversal.

Operates solely on derived SQLite tables and the KB-bundled
``okfkb-relations.yaml``. Never writes back to canonical Markdown files and
contains no weight/confidence/score columns.
"""
from __future__ import annotations

from collections import deque
from typing import Any

from .relations_rules import RelationRuleSet, load_relation_rules
from .sqlite_backend import SQLiteSearchBackend
from .time_axis import match_event_as_of, normalize_recorded_at, parse_event_time

__all__ = [
    "MAX_TRANSITIVE_DEPTH",
    "ORIGIN_PRIORITY",
    "concept_pulls",
    "dedup_and_merge_relations",
    "expand_transitive",
    "query_relations",
]

MAX_TRANSITIVE_DEPTH = 6

ORIGIN_PRIORITY: dict[str, int] = {
    "explicit_both": 0,
    "explicit_src": 1,
    "inferred_inverse": 2,
    "inferred_symmetric": 3,
    "inferred_parent": 4,
    "inferred_transitive": 5,
}

_WEAKNESS_ORDER = {
    "unknown": 3,
    "coarse_overlap": 2,
    "exact_match": 1,
    "before": 0,
    "after": 0,
}


def _weakest_match(statuses: list[str]) -> str:
    if not statuses:
        return "exact_match"
    return max(statuses, key=lambda s: _WEAKNESS_ORDER.get(s, 0))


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


def _check_event_filter(
    ev_at: str | None,
    et_as_of: Any,
    *,
    strict_precision: bool,
    exclude_unknown_time: bool,
) -> tuple[bool, str]:
    if et_as_of is None:
        return (True, "exact_match" if ev_at is not None else "unknown")
    return match_event_as_of(
        ev_at,
        et_as_of,
        strict_precision=strict_precision,
        exclude_unknown=exclude_unknown_time,
    )


def _load_explicit_edges(
    backend: SQLiteSearchBackend,
    ruleset: RelationRuleSet,
    *,
    as_of_utc: str | None = None,
    et_as_of: Any = None,
    strict_precision: bool = False,
    exclude_unknown_time: bool = False,
    include_stubs: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load explicit edges passing time/stub filters, splitting unknown event times."""
    with backend._connection() as connection:
        rows = connection.execute(
            "SELECT edge_id, src_note, rel, canonical_rel, dst_node, dst_is_stub, "
            "event_at, event_precision, event_inherited, recorded_at, "
            "valid_from, valid_to, evidence_ref "
            "FROM explicit_relations "
            "ORDER BY src_note ASC, canonical_rel ASC, dst_node ASC, edge_id ASC"
        ).fetchall()

    matched: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []

    for r in rows:
        (
            edge_id, src, raw_rel, can_rel, dst, dst_is_stub,
            ev_at, ev_prec, ev_inherited, rec_at,
            valid_from, valid_to, ev_ref,
        ) = r
        if not include_stubs and dst_is_stub:
            continue
        if not _recorded_valid(valid_from, valid_to, as_of_utc):
            continue
        ok, ev_match = _check_event_filter(
            ev_at, et_as_of,
            strict_precision=strict_precision,
            exclude_unknown_time=exclude_unknown_time,
        )
        if not ok:
            continue
        can_resolved = ruleset.canonicalize(can_rel or raw_rel)
        edge = {
            "edge_id": edge_id,
            "src": src,
            "rel": raw_rel,
            "canonical_rel": can_resolved,
            "dst": dst,
            "dst_is_stub": bool(dst_is_stub),
            "event_at": ev_at,
            "event_precision": ev_prec,
            "event_inherited": bool(ev_inherited),
            "event_time_match": ev_match,
            "recorded_at": rec_at,
            "evidence_ref": ev_ref,
        }
        if et_as_of is not None and ev_match == "unknown":
            unknown.append(edge)
        else:
            matched.append(edge)
    return matched, unknown


def _ancestors(ruleset: RelationRuleSet, rel_name: str) -> list[str]:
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


def dedup_and_merge_relations(
    records: list[dict[str, Any]],
    ruleset: RelationRuleSet,
) -> list[dict[str, Any]]:
    """Reconcile explicit and inferred relation records deterministically.

    Merges duplicate ``(src, canonical_rel, dst)`` triples into one logical
    edge, keeping the highest-priority ``origin``:
    ``explicit_both > explicit_src > inferred_inverse > inferred_symmetric >
    inferred_parent > inferred_transitive``.
    """
    # Index explicit (src, can_rel, dst) triples to detect explicit_both.
    explicit_index: dict[tuple[str, str, str], list[str]] = {}
    for rec in records:
        if rec["origin"] == "explicit_src":
            key = (rec["src"], rec["canonical_rel"], rec["dst"])
            explicit_index.setdefault(key, []).extend(rec.get("evidence_refs", []))

    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for rec in records:
        key = (rec["src"], rec["canonical_rel"], rec["dst"])
        existing = merged.get(key)
        if existing is None:
            merged[key] = {
                **rec,
                "evidence_refs": list(dict.fromkeys(rec.get("evidence_refs", []))),
            }
            continue
        # Merge evidence_refs deterministically; keep higher-priority origin.
        combined_ev = list(
            dict.fromkeys(
                existing.get("evidence_refs", []) + rec.get("evidence_refs", [])
            )
        )
        if ORIGIN_PRIORITY.get(rec["origin"], 99) < ORIGIN_PRIORITY.get(
            existing["origin"], 99
        ):
            winner = dict(rec)
            winner["evidence_refs"] = combined_ev
            merged[key] = winner
        else:
            existing["evidence_refs"] = combined_ev

    # Promote explicit_src to explicit_both when the converse explicit edge exists.
    for key, item in merged.items():
        if item["origin"] != "explicit_src":
            continue
        src, can_rel, dst = key
        rule = ruleset.effective(can_rel)
        if rule is None or rule.disabled:
            continue
        converse_key: tuple[str, str, str] | None = None
        if rule.symmetric:
            converse_key = (dst, can_rel, src)
        elif rule.inverse:
            converse_key = (dst, ruleset.canonicalize(rule.inverse), src)
        if converse_key is not None and converse_key in explicit_index:
            item["origin"] = "explicit_both"
            item["evidence_refs"] = list(
                dict.fromkeys(
                    item["evidence_refs"] + explicit_index[converse_key]
                )
            )

    result = list(merged.values())
    result.sort(
        key=lambda r: (
            r["src"],
            r["canonical_rel"],
            r["dst"],
            ORIGIN_PRIORITY.get(r["origin"], 99),
        )
    )
    return result


def _expand_1hop_records(
    edges: list[dict[str, Any]],
    ruleset: RelationRuleSet,
    *,
    explicit_only: bool,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for e in edges:
        hop = {
            "src": e["src"],
            "rel": e["rel"],
            "dst": e["dst"],
            "event_at": e["event_at"],
            "event_precision": e["event_precision"],
            "evidence_ref": e["evidence_ref"],
        }
        records.append({
            "src": e["src"],
            "dst": e["dst"],
            "canonical_rel": e["canonical_rel"],
            "source_relation": e["rel"],
            "dst_is_stub": e["dst_is_stub"],
            "origin": "explicit_src",
            "inferred_type": None,
            "rule_id": None,
            "event_at": e["event_at"],
            "event_precision": e["event_precision"],
            "event_time_match": e["event_time_match"],
            "hop_count": 1,
            "path": [hop],
            "evidence_refs": [e["evidence_ref"]],
        })
        if explicit_only:
            continue
        rule = ruleset.effective(e["canonical_rel"])
        if rule is None or rule.disabled:
            continue
        if rule.symmetric:
            records.append({
                "src": e["dst"],
                "dst": e["src"],
                "canonical_rel": e["canonical_rel"],
                "source_relation": e["rel"],
                "dst_is_stub": False,
                "origin": "inferred_symmetric",
                "inferred_type": "symmetric",
                "rule_id": f"symmetric:{e['canonical_rel']}",
                "event_at": e["event_at"],
                "event_precision": e["event_precision"],
                "event_time_match": e["event_time_match"],
                "hop_count": 1,
                "path": [hop],
                "evidence_refs": [e["evidence_ref"]],
            })
        elif rule.inverse:
            inv_can = ruleset.canonicalize(rule.inverse)
            records.append({
                "src": e["dst"],
                "dst": e["src"],
                "canonical_rel": inv_can,
                "source_relation": e["rel"],
                "dst_is_stub": False,
                "origin": "inferred_inverse",
                "inferred_type": "inverse",
                "rule_id": f"inverse:{e['canonical_rel']}->{inv_can}",
                "event_at": e["event_at"],
                "event_precision": e["event_precision"],
                "event_time_match": e["event_time_match"],
                "hop_count": 1,
                "path": [hop],
                "evidence_refs": [e["evidence_ref"]],
            })
        for anc_rel in _ancestors(ruleset, e["canonical_rel"]):
            records.append({
                "src": e["src"],
                "dst": e["dst"],
                "canonical_rel": anc_rel,
                "source_relation": e["rel"],
                "dst_is_stub": e["dst_is_stub"],
                "origin": "inferred_parent",
                "inferred_type": "parent_rollup",
                "rule_id": f"parent_rollup:{e['canonical_rel']}->{anc_rel}",
                "event_at": e["event_at"],
                "event_precision": e["event_precision"],
                "event_time_match": e["event_time_match"],
                "hop_count": 1,
                "path": [hop],
                "evidence_refs": [e["evidence_ref"]],
            })
    return records


def expand_transitive(
    backend: SQLiteSearchBackend,
    src: str,
    rel: str,
    *,
    max_depth: int = 3,
    as_of: str | None = None,
    event_as_of: str | None = None,
    strict_precision: bool = False,
    exclude_unknown_time: bool = False,
    include_stubs: bool = False,
) -> list[dict[str, Any]]:
    """Bounded, cycle-safe BFS transitive expansion for a transitive relation.

    Applies ``--as-of`` and ``--event-as-of`` to every hop on the path and
    propagates the weakest ``event_time_match`` status. Returns only paths with
    ``hop_count >= 2``.
    """
    ruleset = load_relation_rules(backend.root)
    can_rel = ruleset.canonicalize(rel)
    rule = ruleset.effective(can_rel)
    if rule is None or rule.disabled or not rule.transitive:
        return []

    depth_limit = max(1, min(int(max_depth), MAX_TRANSITIVE_DEPTH))
    as_of_utc = normalize_recorded_at(as_of, end_of_day=True) if as_of else None
    if as_of and as_of_utc is None:
        raise ValueError(f"invalid --as-of timestamp: {as_of!r}")
    et_as_of = parse_event_time(event_as_of) if event_as_of is not None else None

    edges, unknown_edges = _load_explicit_edges(
        backend, ruleset,
        as_of_utc=as_of_utc,
        et_as_of=et_as_of,
        strict_precision=strict_precision,
        exclude_unknown_time=exclude_unknown_time,
        include_stubs=include_stubs,
    )
    all_edges = edges if exclude_unknown_time else edges + unknown_edges

    # Include descendant relations that also roll up into can_rel?
    # Only include edges whose own effective rule is transitive (or is can_rel itself),
    # so a child overriding transitive: false does NOT transitively chain under itself.
    allowed_rels = {can_rel}
    for desc in ruleset.descendants(can_rel):
        desc_rule = ruleset.effective(desc)
        if desc_rule is not None and not desc_rule.disabled and desc_rule.transitive:
            allowed_rels.add(desc)

    adj: dict[str, list[dict[str, Any]]] = {}
    for e in all_edges:
        if e["canonical_rel"] in allowed_rels:
            adj.setdefault(e["src"], []).append(e)
    for out_list in adj.values():
        out_list.sort(key=lambda e: (e["dst"], e["edge_id"]))

    visited: set[str] = {src}
    queue: deque[tuple[str, list[dict[str, Any]], list[str]]] = deque(
        [(src, [], [])]
    )
    results: list[dict[str, Any]] = []

    while queue:
        current, path_hops, match_statuses = queue.popleft()
        if len(path_hops) >= depth_limit:
            continue
        for edge in adj.get(current, ()):
            nxt = edge["dst"]
            if nxt in visited:
                continue
            visited.add(nxt)
            hop = {
                "src": edge["src"],
                "rel": edge["rel"],
                "dst": edge["dst"],
                "event_at": edge["event_at"],
                "event_precision": edge["event_precision"],
                "evidence_ref": edge["evidence_ref"],
            }
            new_path = path_hops + [hop]
            new_statuses = match_statuses + [edge["event_time_match"]]
            if len(new_path) >= 2:
                ev_match = _weakest_match(new_statuses)
                results.append({
                    "src": src,
                    "dst": nxt,
                    "canonical_rel": can_rel,
                    "source_relation": new_path[0]["rel"],
                    "dst_is_stub": edge["dst_is_stub"],
                    "origin": "inferred_transitive",
                    "inferred_type": "transitive",
                    "rule_id": f"transitive:{can_rel}",
                    "event_at": None,
                    "event_precision": None,
                    "event_time_match": ev_match,
                    "hop_count": len(new_path),
                    "path": new_path,
                    "evidence_refs": [h["evidence_ref"] for h in new_path],
                })
            queue.append((nxt, new_path, new_statuses))

    results.sort(key=lambda r: (r["hop_count"], r["dst"]))
    return results


def query_relations(
    backend: SQLiteSearchBackend,
    *,
    src: str | None = None,
    dst: str | None = None,
    rel: str | None = None,
    explicit_only: bool = False,
    include_stubs: bool = False,
    as_of: str | None = None,
    event_as_of: str | None = None,
    strict_precision: bool = False,
    exclude_unknown_time: bool = False,
    transitive: bool = False,
    max_depth: int = 3,
) -> dict[str, Any]:
    """Query explicit, reconciled, and rule-expanded relations from derived SQLite."""
    ruleset = load_relation_rules(backend.root)
    as_of_utc = normalize_recorded_at(as_of, end_of_day=True) if as_of else None
    if as_of and as_of_utc is None:
        raise ValueError(f"invalid --as-of timestamp: {as_of!r}")
    et_as_of = parse_event_time(event_as_of) if event_as_of is not None else None
    target_rel = ruleset.canonicalize(rel) if rel else None

    matched_edges, unknown_edges = _load_explicit_edges(
        backend, ruleset,
        as_of_utc=as_of_utc,
        et_as_of=et_as_of,
        strict_precision=strict_precision,
        exclude_unknown_time=exclude_unknown_time,
        include_stubs=include_stubs,
    )

    records = _expand_1hop_records(matched_edges, ruleset, explicit_only=explicit_only)
    if transitive and not explicit_only and src and target_rel:
        trans_records = expand_transitive(
            backend, src, target_rel,
            max_depth=max_depth,
            as_of=as_of,
            event_as_of=event_as_of,
            strict_precision=strict_precision,
            exclude_unknown_time=exclude_unknown_time,
            include_stubs=include_stubs,
        )
        records.extend(trans_records)

    merged = dedup_and_merge_relations(records, ruleset)

    def _matches(item: dict[str, Any]) -> bool:
        if src and item["src"] != src:
            return False
        if dst and item["dst"] != dst:
            return False
        if target_rel and item["canonical_rel"] != target_rel:
            return False
        return True

    filtered = [item for item in merged if _matches(item)]

    unknown_out: list[dict[str, Any]] = []
    if et_as_of is not None and not exclude_unknown_time:
        unk_records = _expand_1hop_records(
            unknown_edges, ruleset, explicit_only=explicit_only
        )
        unk_merged = dedup_and_merge_relations(unk_records, ruleset)
        unknown_out = [item for item in unk_merged if _matches(item)]

    # Split any transitive results whose path contained an unknown-time edge
    if et_as_of is not None and not exclude_unknown_time:
        confirmed: list[dict[str, Any]] = []
        for item in filtered:
            if item["event_time_match"] == "unknown":
                unknown_out.append(item)
            else:
                confirmed.append(item)
        filtered = confirmed

    return {
        "rules_present": ruleset.present,
        "as_of": as_of_utc,
        "event_as_of": et_as_of.raw if et_as_of else None,
        "relations": filtered,
        "unknown_event_time": unknown_out,
    }


def concept_pulls(
    backend: SQLiteSearchBackend,
    note: str | None = None,
    *,
    include_stubs: bool = True,
) -> list[dict[str, Any]]:
    """Return reference-to-concept pull entries (including virtual stubs if enabled).

    When ``note`` is specified, returns pulls involving ``note`` as either
    pulling source or pulled target.
    """
    result = query_relations(
        backend,
        src=None,
        dst=None,
        rel=None,
        explicit_only=False,
        include_stubs=include_stubs,
    )
    rels = result["relations"]

    by_target: dict[str, dict[str, Any]] = {}
    for item in rels:
        src, dst = item["src"], item["dst"]
        if note and src != note and dst != note:
            continue
        # Only count explicit edges for clean pull summaries (or inverse edges pointing from refs)
        if item["origin"] not in ("explicit_both", "explicit_src", "inferred_inverse"):
            continue
        entry = by_target.setdefault(
            dst,
            {
                "target": dst,
                "is_virtual_stub": bool(item.get("dst_is_stub", False)),
                "pulled_by": [],
            },
        )
        entry["pulled_by"].append({
            "src": src,
            "rel": item["canonical_rel"],
            "origin": item["origin"],
            "evidence_refs": item["evidence_refs"],
        })

    pulls = list(by_target.values())
    for entry in pulls:
        entry["pull_count"] = len(entry["pulled_by"])
    pulls.sort(key=lambda p: (-p["pull_count"], p["target"]))
    return pulls
