"""Read-only maintenance folding candidate report (Phase 4).

Inspects the derived SQLite index, ``okfkb-relations.yaml``, optional
``okfkb-relation-labels.md``, and the sidecar ``maintenance.sqlite3``
suppression list to surface deterministic, human-reviewable maintenance
candidates without ever modifying canonical Markdown or rules files.
"""
from __future__ import annotations

import difflib
import hashlib
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ._guardrail import (
    SymbolProfile,
    check_synonym_guardrail,
    extract_symbol_profile_from_concept,
    extract_symbol_profile_from_term,
)
from .domain_config import load_domain_config
from .model import load_concept
from .relations_rules import RelationRuleSet, load_relation_rules
from .sqlite_backend import SQLiteSearchBackend
from .suppression import (
    SuppressionEntry,
    SuppressionStore,
    canonical_json,
    compute_evidence_hash,
    evaluate_suppression,
    fold_norm,
    key_token,
    make_candidate_key,
    parse_utc_timestamp,
    usage_bucket,
)

__all__ = [
    "DEFAULT_CORRECTION_WINDOW_DAYS",
    "DEFAULT_LIMIT_PER_SECTION",
    "DEFAULT_PROMOTION_THRESHOLD",
    "LABEL_DICT_FILENAME",
    "build_maintenance_report",
    "collect_unfiltered_candidates",
    "find_candidate_evidence",
    "levenshtein_distance",
    "load_label_dict",
    "render_maintenance_report_text",
]

LABEL_DICT_FILENAME = "okfkb-relation-labels.md"
DEFAULT_CORRECTION_WINDOW_DAYS = 7
DEFAULT_PROMOTION_THRESHOLD = 3
DEFAULT_LIMIT_PER_SECTION = 50

_WS_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[0-9A-Za-z_\u0080-\u00ff\u3040-\u30ff\u4e00-\u9fff]+")
_BULLET_LABEL_RE = re.compile(r"^\s*[-*]\s+`?([A-Za-z0-9][A-Za-z0-9_\-:]*)`?(?:\s|:|$)")
_TABLE_LABEL_RE = re.compile(r"^\s*\|\s*`?([A-Za-z0-9][A-Za-z0-9_\-:]*)`?\s*\|")
_TABLE_SEP_RE = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")


def levenshtein_distance(a: str, b: str) -> int:
    """Compute Levenshtein edit distance using stdlib DP."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def load_label_dict(root: str | Path) -> tuple[bool, set[str], str]:
    """Load optional ``okfkb-relation-labels.md`` recommended label set.

    Returns ``(present, labels, sha1_hex)``. Absence is never an error.
    """
    path = Path(root) / LABEL_DICT_FILENAME
    if not path.is_file():
        return (False, set(), "")
    raw = path.read_bytes()
    sha1 = hashlib.sha1(raw).hexdigest()
    labels: set[str] = set()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return (True, set(), sha1)
    for line in text.splitlines():
        if _TABLE_SEP_RE.match(line):
            continue
        m_bullet = _BULLET_LABEL_RE.match(line)
        if m_bullet:
            labels.add(key_token(m_bullet.group(1)))
            continue
        m_table = _TABLE_LABEL_RE.match(line)
        if m_table:
            tok = key_token(m_table.group(1))
            if tok not in ("label", "relation", "name", "rel", "key"):
                labels.add(tok)
    return (True, labels, sha1)


def _is_ancestor(ruleset: RelationRuleSet, rel_a: str, rel_b: str) -> bool:
    """Return True when ``rel_a`` is an ancestor of ``rel_b`` (or vice versa)."""
    can_a = ruleset.canonicalize(rel_a)
    can_b = ruleset.canonicalize(rel_b)

    def _has_ancestor(start: str, target: str) -> bool:
        seen: set[str] = set()
        cur = start
        while cur and cur not in seen:
            seen.add(cur)
            rule = ruleset.rules.get(cur)
            if rule is None or rule.parent is None:
                return False
            if rule.parent == target:
                return True
            cur = rule.parent
        return False

    return _has_ancestor(can_a, can_b) or _has_ancestor(can_b, can_a)


def _sep_norm(value: str) -> str:
    return re.sub(r"[\s\-_]+", "_", value.strip().casefold()).strip("_")


def _match_relation_pair(a: str, b: str) -> tuple[str | None, int | None]:
    na = fold_norm(a)
    nb = fold_norm(b)
    sa = _sep_norm(a)
    sb = _sep_norm(b)
    if not na or not nb:
        return (None, None)
    dist = levenshtein_distance(na, nb)
    if na == nb:
        return ("normalized_match", dist)
    short, long_ = (na, nb) if len(na) <= len(nb) else (nb, na)
    s_short, s_long = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    if (
        len(short) >= 4
        and (long_.startswith(short + "_") or long_.endswith("_" + short))
    ) or (
        len(s_short) >= 4
        and (s_long.startswith(s_short + "_") or s_long.endswith("_" + s_short))
    ):
        return ("affix_match", dist)
    min_len = min(len(short), len(long_))
    if (4 <= min_len <= 6 and dist <= 1) or (min_len >= 7 and dist <= 2):
        return (f"edit_distance_{dist}", dist)
    s_dist = levenshtein_distance(sa, sb)
    s_min_len = min(len(s_short), len(s_long))
    if (4 <= s_min_len <= 6 and s_dist <= 1) or (s_min_len >= 7 and s_dist <= 2):
        return (f"edit_distance_{s_dist}", s_dist)
    return (None, None)


def _match_stub_stems(stem_a: str, stem_b: str) -> tuple[str | None, int | None]:
    na = fold_norm(stem_a)
    nb = fold_norm(stem_b)
    if not na or not nb:
        return (None, None)
    dist = levenshtein_distance(na, nb)
    if na == nb:
        return ("normalized_stem_match", dist)
    min_len = min(len(na), len(nb))
    if (5 <= min_len <= 8 and dist <= 1) or (min_len >= 9 and dist <= 2):
        return (f"edit_distance_{dist}", dist)
    return (None, None)


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_similar_claim_text(text_a: str, text_b: str) -> bool:
    norm_a = _WS_RE.sub(" ", text_a.strip())
    norm_b = _WS_RE.sub(" ", text_b.strip())
    if not norm_a or not norm_b or norm_a == norm_b:
        return False
    if len(norm_a) <= 2000 and len(norm_b) <= 2000:
        return difflib.SequenceMatcher(None, norm_a, norm_b).ratio() >= 0.90
    words_a = set(_WORD_RE.findall(norm_a.casefold()))
    words_b = set(_WORD_RE.findall(norm_b.casefold()))
    if not words_a or not words_b:
        return False
    inter = len(words_a & words_b)
    union = len(words_a | words_b)
    return (inter / union) >= 0.85


def _diff_preview(text_a: str, text_b: str, *, max_lines: int = 6) -> str:
    lines = list(
        difflib.unified_diff(
            text_a.splitlines(),
            text_b.splitlines(),
            fromfile="claim_a",
            tofile="claim_b",
            lineterm="",
            n=1,
        )
    )
    if len(lines) > max_lines:
        return "\n".join(lines[:max_lines]) + "\n..."
    return "\n".join(lines)


def _load_db_snapshot(
    backend: SQLiteSearchBackend,
) -> tuple[list[tuple[str, str, int, int]], list[tuple[str, str, str, str, int]], list[tuple[str, str, str, str]]]:
    """Read nodes, active explicit relations, and claims from the derived SQLite index."""
    with backend._connection() as conn:
        nodes = conn.execute(
            "SELECT node_key, display_path, is_virtual_stub, in_degree "
            "FROM okf_nodes ORDER BY node_key ASC"
        ).fetchall()
        edges = conn.execute(
            "SELECT src_note, rel, canonical_rel, dst_node, dst_is_stub "
            "FROM explicit_relations WHERE valid_to IS NULL "
            "ORDER BY src_note ASC, rel ASC, dst_node ASC"
        ).fetchall()
        claims = conn.execute(
            "SELECT claim_id, note_path, text, recorded_at "
            "FROM claims ORDER BY note_path ASC, recorded_at ASC, claim_id ASC"
        ).fetchall()
    return (nodes, edges, claims)


def _build_rule_health(ruleset: RelationRuleSet) -> dict[str, Any]:
    orphan_inverses: list[dict[str, str]] = []
    for rel_name, rule in sorted(ruleset.rules.items()):
        if rule.inverse is None or rule.inverse == rel_name:
            continue
        inv_rule = ruleset.rules.get(rule.inverse)
        if inv_rule is None:
            orphan_inverses.append({
                "rel": rel_name,
                "inverse": rule.inverse,
                "reason": "inverse_undefined",
            })
        elif inv_rule.inverse is None:
            orphan_inverses.append({
                "rel": rel_name,
                "inverse": rule.inverse,
                "reason": "inverse_missing_backlink",
            })
        elif inv_rule.inverse != rel_name:
            orphan_inverses.append({
                "rel": rel_name,
                "inverse": rule.inverse,
                "reason": f"inverse_points_to_{inv_rule.inverse}",
            })
    return {
        "errors": [d.as_dict() for d in ruleset.errors()],
        "warnings": [d.as_dict() for d in ruleset.warnings()],
        "orphan_inverses": orphan_inverses,
        "disabled_rules": [
            r.as_dict() for r in sorted(ruleset.rules.values(), key=lambda x: x.rel)
            if r.disabled
        ],
    }


def _collect_raw_sections(
    root: Path,
    backend: SQLiteSearchBackend,
    *,
    correction_window_days: int = DEFAULT_CORRECTION_WINDOW_DAYS,
) -> dict[str, Any]:
    ruleset = load_relation_rules(root)
    dict_present, label_dict, dict_sha1 = load_label_dict(root)
    nodes, edges, claims = _load_db_snapshot(backend)

    # Usage counts per raw relation label
    rel_counts: dict[str, int] = defaultdict(int)
    for _src, raw_rel, _can_rel, _dst, _dst_is_stub in edges:
        rel_counts[raw_rel] += 1

    distinct_rels = sorted(rel_counts)

    # 1. relation_folds
    relation_folds: list[dict[str, Any]] = []
    for i, r1 in enumerate(distinct_rels):
        for r2 in distinct_rels[i + 1 :]:
            if ruleset.canonicalize(r1) == ruleset.canonicalize(r2):
                continue
            if _is_ancestor(ruleset, r1, r2):
                continue
            match_kind, dist = _match_relation_pair(r1, r2)
            if match_kind is None:
                continue
            a, b = sorted((key_token(r1), key_token(r2)))
            counts_sorted = sorted([(key_token(r1), rel_counts[r1]), (key_token(r2), rel_counts[r2])])
            ca, cb = counts_sorted[0][1], counts_sorted[1][1]
            ev_payload = {
                "kind": "relation_fold",
                "pair": [a, b],
                "buckets": [usage_bucket(ca), usage_bucket(cb)],
                "rules_sha1": ruleset.rules_sha1,
            }
            relation_folds.append({
                "candidate_key": make_candidate_key("relation_fold", r1, r2),
                "candidate_kind": "relation_fold",
                "pair": [a, b],
                "counts": [ca, cb],
                "match_kind": match_kind,
                "edit_distance": dist,
                "evidence_hash": compute_evidence_hash(ev_payload),
                "evidence_json": canonical_json(ev_payload),
                "_metrics": {"usage_count": ca + cb, "rules_sha1": ruleset.rules_sha1},
            })
    relation_folds.sort(key=lambda item: (item["match_kind"], item["candidate_key"]))

    # 2. stub_merges (stub-stub & stub-real)
    stubs = [(nk, dp, int(indeg)) for nk, dp, is_stub, indeg in nodes if int(is_stub) == 1]
    reals = [(nk, dp, int(indeg)) for nk, dp, is_stub, indeg in nodes if int(is_stub) == 0]

    domain_cfg = load_domain_config(root)
    guardrail_enabled = domain_cfg.chemical_guardrail_enabled
    chem_vocab = domain_cfg.chemical_vocab

    real_profiles: dict[str, SymbolProfile] = {}
    if guardrail_enabled:
        for nk, dp, _indeg in reals:
            note_path = root / dp if dp else root / nk
            if note_path.is_file():
                try:
                    real_profiles[nk] = extract_symbol_profile_from_concept(
                        load_concept(note_path, root),
                        vocab=chem_vocab,
                    )
                    continue
                except Exception:
                    pass
            real_profiles[nk] = extract_symbol_profile_from_term(
                Path(nk).stem, vocab=chem_vocab
            )

    stub_merges: list[dict[str, Any]] = []
    for i, (nk_a, _dp_a, deg_a) in enumerate(stubs):
        stem_a = Path(nk_a).stem
        prof_a = (
            extract_symbol_profile_from_term(stem_a, vocab=chem_vocab)
            if guardrail_enabled
            else None
        )
        for nk_b, _dp_b, deg_b in stubs[i + 1 :]:
            stem_b = Path(nk_b).stem
            match_kind, dist = _match_stub_stems(stem_a, stem_b)
            if match_kind is None:
                continue
            if guardrail_enabled and prof_a is not None:
                prof_b = extract_symbol_profile_from_term(stem_b, vocab=chem_vocab)
                if check_synonym_guardrail(prof_a, prof_b).decision != "ALLOW_MERGE":
                    continue
            pair_sorted = sorted([(key_token(nk_a), deg_a), (key_token(nk_b), deg_b)])
            ev_payload = {
                "kind": "stub_merge",
                "pair": [pair_sorted[0][0], pair_sorted[1][0]],
                "in_degree_buckets": [
                    usage_bucket(pair_sorted[0][1]),
                    usage_bucket(pair_sorted[1][1]),
                ],
                "real_match": False,
            }
            stub_merges.append({
                "candidate_key": make_candidate_key("stub_merge", nk_a, nk_b),
                "candidate_kind": "stub_merge",
                "kind": "stub_to_stub_merge",
                "pair": [pair_sorted[0][0], pair_sorted[1][0]],
                "in_degrees": [pair_sorted[0][1], pair_sorted[1][1]],
                "match_kind": match_kind,
                "edit_distance": dist,
                "evidence_hash": compute_evidence_hash(ev_payload),
                "evidence_json": canonical_json(ev_payload),
                "_metrics": {"usage_count": deg_a + deg_b, "rules_sha1": ruleset.rules_sha1},
            })

    reals_by_norm: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for nk, _dp, indeg in reals:
        norm = fold_norm(Path(nk).stem)
        if norm:
            reals_by_norm[norm].append((nk, indeg))

    for stub_nk, _stub_dp, stub_deg in stubs:
        stub_stem = Path(stub_nk).stem
        stub_norm = fold_norm(stub_stem)
        prof_stub = (
            extract_symbol_profile_from_term(stub_stem, vocab=chem_vocab)
            if guardrail_enabled
            else None
        )
        for real_nk, real_deg in reals_by_norm.get(stub_norm, ()):
            if guardrail_enabled and prof_stub is not None:
                prof_real = real_profiles.get(real_nk) or extract_symbol_profile_from_term(
                    Path(real_nk).stem, vocab=chem_vocab
                )
                if check_synonym_guardrail(prof_stub, prof_real).decision != "ALLOW_MERGE":
                    continue
            pair_sorted = sorted([(key_token(stub_nk), stub_deg), (key_token(real_nk), real_deg)])
            ev_payload = {
                "kind": "stub_merge",
                "pair": [pair_sorted[0][0], pair_sorted[1][0]],
                "in_degree_buckets": [
                    usage_bucket(pair_sorted[0][1]),
                    usage_bucket(pair_sorted[1][1]),
                ],
                "real_match": True,
            }
            stub_merges.append({
                "candidate_key": make_candidate_key("stub_merge", stub_nk, real_nk),
                "candidate_kind": "stub_merge",
                "kind": "stub_to_real_match",
                "stub": stub_nk,
                "real": real_nk,
                "pair": [pair_sorted[0][0], pair_sorted[1][0]],
                "in_degrees": [pair_sorted[0][1], pair_sorted[1][1]],
                "match_kind": "normalized_stem_match",
                "edit_distance": 0,
                "evidence_hash": compute_evidence_hash(ev_payload),
                "evidence_json": canonical_json(ev_payload),
                "_metrics": {"usage_count": stub_deg + real_deg, "rules_sha1": ruleset.rules_sha1},
            })
    stub_merges.sort(key=lambda item: (item["kind"], item["candidate_key"]))

    # 3. unregistered_relations
    unregistered_relations: list[dict[str, Any]] = []
    for rel_name in distinct_rels:
        if rel_name in ruleset.rules or rel_name in ruleset.alias_to_canonical:
            continue
        count = rel_counts[rel_name]
        rel_tok = key_token(rel_name)
        ev_payload = {
            "kind": "unregistered_relation",
            "rel": rel_tok,
            "bucket": usage_bucket(count),
            "rules_sha1": ruleset.rules_sha1,
            "dict_sha1": dict_sha1,
        }
        entry: dict[str, Any] = {
            "candidate_key": make_candidate_key("unregistered_relation", rel_name),
            "candidate_kind": "unregistered_relation",
            "rel": rel_name,
            "usage_count": count,
            "usage_bucket": usage_bucket(count),
            "evidence_hash": compute_evidence_hash(ev_payload),
            "evidence_json": canonical_json(ev_payload),
            "_metrics": {"usage_count": count, "rules_sha1": ruleset.rules_sha1},
        }
        if dict_present:
            entry["in_label_dict"] = rel_tok in label_dict
        unregistered_relations.append(entry)
    unregistered_relations.sort(key=lambda item: (-item["usage_count"], item["candidate_key"]))

    # 4. rule_health
    rule_health = _build_rule_health(ruleset)

    # 5. bilateral_discrepancies
    dir_edges: dict[tuple[str, str], list[str]] = defaultdict(list)
    for src, raw_rel, can_rel, dst, _dst_is_stub in edges:
        eff_rel = ruleset.canonicalize(can_rel or raw_rel)
        dir_edges[(src, dst)].append(eff_rel)

    seen_pairs: set[tuple[str, str]] = set()
    consistent_both_count = 0
    one_sided_count = 0
    bilateral_items: list[dict[str, Any]] = []

    for (src, dst) in sorted(dir_edges):
        if src == dst:
            continue
        pair_key = (src, dst) if src < dst else (dst, src)
        if pair_key in seen_pairs:
            continue
        seen_pairs.add(pair_key)
        fwd = sorted(set(dir_edges.get((pair_key[0], pair_key[1]), ())))
        rev = sorted(set(dir_edges.get((pair_key[1], pair_key[0]), ())))
        if not rev or not fwd:
            one_sided_count += 1
            continue

        a, b = pair_key
        for r1 in fwd:
            for r2 in rev:
                rule1 = ruleset.effective(r1)
                rule2 = ruleset.effective(r2)
                is_sym = bool(rule1 is not None and rule1.symmetric)
                is_inv = bool(
                    (rule1 is not None and rule1.inverse == r2)
                    or (rule2 is not None and rule2.inverse == r1)
                )
                if (is_sym and r1 == r2) or is_inv:
                    consistent_both_count += 1
                    continue
                mismatch_type = (
                    "asymmetric_same_direction" if r1 == r2 else "inverse_mismatch"
                )
                sorted_edges = sorted([f"{a}>{r1}>{b}", f"{b}>{r2}>{a}"])
                ev_payload = {
                    "kind": "relation_conflict",
                    "mismatch_type": mismatch_type,
                    "edges": sorted_edges,
                    "rules_sha1": ruleset.rules_sha1,
                }
                bilateral_items.append({
                    "candidate_key": make_candidate_key(
                        "relation_conflict", a, r1, b, r2, mismatch_type=mismatch_type
                    ),
                    "candidate_kind": "relation_conflict",
                    "mismatch_type": mismatch_type,
                    "edges": sorted_edges,
                    "src": a,
                    "dst": b,
                    "forward_rel": r1,
                    "reverse_rel": r2,
                    "evidence_hash": compute_evidence_hash(ev_payload),
                    "evidence_json": canonical_json(ev_payload),
                    "_metrics": {"usage_count": 2, "rules_sha1": ruleset.rules_sha1},
                })
    bilateral_items.sort(key=lambda item: (item["mismatch_type"], item["candidate_key"]))

    # 6. correction_candidates (same note, close recorded_at, high similarity)
    claims_by_note: dict[str, list[tuple[str, str, str, datetime]]] = defaultdict(list)
    for cid, note_path, text, rec_at in claims:
        try:
            dt = parse_utc_timestamp(rec_at)
        except ValueError:
            continue
        claims_by_note[note_path].append((cid, text, rec_at, dt))

    window_seconds = float(correction_window_days) * 86400.0
    correction_candidates: list[dict[str, Any]] = []
    for note_path in sorted(claims_by_note):
        note_claims = claims_by_note[note_path]
        for i in range(len(note_claims)):
            cid_a, text_a, rec_a, dt_a = note_claims[i]
            for j in range(i + 1, len(note_claims)):
                cid_b, text_b, rec_b, dt_b = note_claims[j]
                delta_s = abs((dt_b - dt_a).total_seconds())
                if delta_s > window_seconds:
                    continue
                if not _is_similar_claim_text(text_a, text_b):
                    continue
                hashes_sorted = sorted([_text_sha256(text_a), _text_sha256(text_b)])
                ev_payload = {
                    "kind": "correction",
                    "note_path": note_path,
                    "text_hashes": hashes_sorted,
                }
                pair_ids = sorted([cid_a, cid_b])
                correction_candidates.append({
                    "candidate_key": make_candidate_key(
                        "correction", cid_a, cid_b, note_path=note_path
                    ),
                    "candidate_kind": "correction",
                    "note_path": note_path,
                    "claim_ids": pair_ids,
                    "recorded_at": [rec_a, rec_b],
                    "recorded_delta_hours": round(delta_s / 3600.0, 2),
                    "diff_preview": _diff_preview(text_a, text_b),
                    "evidence_hash": compute_evidence_hash(ev_payload),
                    "evidence_json": canonical_json(ev_payload),
                    "_metrics": {"usage_count": 2, "rules_sha1": ruleset.rules_sha1},
                })
    correction_candidates.sort(key=lambda item: (item["note_path"], item["candidate_key"]))

    return {
        "rules_file_present": ruleset.present,
        "label_dict_present": dict_present,
        "relation_folds": relation_folds,
        "stub_merges": stub_merges,
        "unregistered_relations": unregistered_relations,
        "rule_health": rule_health,
        "bilateral_discrepancies": {
            "consistent_both_count": consistent_both_count,
            "one_sided_count": one_sided_count,
            "items": bilateral_items,
        },
        "correction_candidates": correction_candidates,
    }


def collect_unfiltered_candidates(
    root: str | Path,
    *,
    db_path: str | Path | None = None,
    correction_window_days: int = DEFAULT_CORRECTION_WINDOW_DAYS,
    auto_sync: bool = True,
) -> dict[str, dict[str, Any]]:
    """Return a map of ``candidate_key -> {candidate_kind, evidence_hash, evidence_json}``."""
    wiki_root = Path(root)
    backend = SQLiteSearchBackend(wiki_root, db_path=db_path, auto_sync=auto_sync)
    raw = _collect_raw_sections(
        wiki_root, backend, correction_window_days=correction_window_days
    )
    found: dict[str, dict[str, Any]] = {}
    section_lists = (
        raw["relation_folds"],
        raw["stub_merges"],
        raw["unregistered_relations"],
        raw["bilateral_discrepancies"]["items"],
        raw["correction_candidates"],
    )
    for items in section_lists:
        for item in items:
            found[item["candidate_key"]] = {
                "candidate_kind": item["candidate_kind"],
                "evidence_hash": item["evidence_hash"],
                "evidence_json": item["evidence_json"],
            }
    return found


def find_candidate_evidence(
    root: str | Path,
    candidate_key: str,
    *,
    db_path: str | Path | None = None,
    correction_window_days: int = DEFAULT_CORRECTION_WINDOW_DAYS,
    auto_sync: bool = True,
) -> dict[str, Any] | None:
    """Look up current ``evidence_hash`` and ``evidence_json`` for ``candidate_key``."""
    key = candidate_key.strip()
    candidates = collect_unfiltered_candidates(
        root,
        db_path=db_path,
        correction_window_days=correction_window_days,
        auto_sync=auto_sync,
    )
    return candidates.get(key)


def _apply_suppression_filter(
    items: list[dict[str, Any]],
    suppressions: dict[str, SuppressionEntry],
    *,
    include_suppressed: bool,
    now_dt: datetime,
) -> tuple[list[dict[str, Any]], int, int]:
    kept: list[dict[str, Any]] = []
    suppressed_count = 0
    resurfaced_count = 0
    for item in items:
        clean = {k: v for k, v in item.items() if k not in ("_metrics", "evidence_json")}
        metrics = item.get("_metrics")
        entry = suppressions.get(clean["candidate_key"])
        if entry is None:
            kept.append(clean)
            continue
        state, reason = evaluate_suppression(
            entry, clean["evidence_hash"], metrics, now_utc=now_dt
        )
        if state == "suppressed":
            suppressed_count += 1
            if include_suppressed:
                clean["suppressed"] = True
                clean["suppression_reason"] = entry.reason
                clean["ttl_mode"] = entry.ttl_mode
                kept.append(clean)
        else:
            resurfaced_count += 1
            clean["resurfaced"] = True
            clean["resurface_reason"] = reason
            kept.append(clean)
    return kept, suppressed_count, resurfaced_count


def build_maintenance_report(
    root: str | Path,
    *,
    db_path: str | Path | None = None,
    maint_db: str | Path | None = None,
    include_suppressed: bool = False,
    correction_window_days: int = DEFAULT_CORRECTION_WINDOW_DAYS,
    promotion_threshold: int = DEFAULT_PROMOTION_THRESHOLD,
    limit_per_section: int = DEFAULT_LIMIT_PER_SECTION,
    auto_sync: bool = True,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Generate the deterministic, read-only Phase 4 maintenance report."""
    wiki_root = Path(root)
    if not wiki_root.is_dir():
        raise FileNotFoundError(f"wiki root directory not found: {root}")

    backend = SQLiteSearchBackend(wiki_root, db_path=db_path, auto_sync=auto_sync)
    raw = _collect_raw_sections(
        wiki_root, backend, correction_window_days=correction_window_days
    )

    store = SuppressionStore(wiki_root, maint_db=maint_db)
    supp_map = store.lookup_map()
    now_dt = parse_utc_timestamp(now_utc) if now_utc is not None else datetime.now(timezone.utc)

    folds, s1, r1 = _apply_suppression_filter(
        raw["relation_folds"], supp_map, include_suppressed=include_suppressed, now_dt=now_dt
    )
    merges, s2, r2 = _apply_suppression_filter(
        raw["stub_merges"], supp_map, include_suppressed=include_suppressed, now_dt=now_dt
    )
    unreg, s3, r3 = _apply_suppression_filter(
        raw["unregistered_relations"], supp_map, include_suppressed=include_suppressed, now_dt=now_dt
    )
    bilat_items, s4, r4 = _apply_suppression_filter(
        raw["bilateral_discrepancies"]["items"],
        supp_map,
        include_suppressed=include_suppressed,
        now_dt=now_dt,
    )
    corrs, s5, r5 = _apply_suppression_filter(
        raw["correction_candidates"], supp_map, include_suppressed=include_suppressed, now_dt=now_dt
    )

    suppressed_total = s1 + s2 + s3 + s4 + s5
    resurfaced_total = r1 + r2 + r3 + r4 + r5
    limit = max(0, int(limit_per_section))

    rule_health = raw["rule_health"]
    needs_attention: list[dict[str, Any]] = [
        {"kind": "rule_health_error", **err} for err in rule_health["errors"][:5]
    ]
    needs_attention.extend(store.list_attention_corrections(limit=5))

    promotion_entries = store.list_promotion_candidates(
        threshold=promotion_threshold, limit=5
    )
    promotion_candidates = [
        {
            "candidate_key": e.candidate_key,
            "candidate_kind": e.candidate_kind,
            "reject_count": e.reject_count,
            "reason": e.reason,
            "ttl_mode": e.ttl_mode,
        }
        for e in promotion_entries
    ]

    return {
        "rules_file_present": raw["rules_file_present"],
        "label_dict_present": raw["label_dict_present"],
        "summary": {
            "relation_folds": len(folds),
            "stub_merges": len(merges),
            "unregistered_relations": len(unreg),
            "rule_health_errors": len(rule_health["errors"]),
            "rule_health_warnings": len(rule_health["warnings"]),
            "bilateral_discrepancies": len(bilat_items),
            "correction_candidates": len(corrs),
            "suppressed_count": suppressed_total,
            "resurfaced_count": resurfaced_total,
        },
        "relation_folds": folds[:limit],
        "stub_merges": merges[:limit],
        "unregistered_relations": unreg[:limit],
        "rule_health": rule_health,
        "bilateral_discrepancies": {
            "consistent_both_count": raw["bilateral_discrepancies"]["consistent_both_count"],
            "one_sided_count": raw["bilateral_discrepancies"]["one_sided_count"],
            "items": bilat_items[:limit],
        },
        "correction_candidates": corrs[:limit],
        "attention_footer": {
            "needs_attention": needs_attention,
            "promotion_candidates": promotion_candidates,
        },
    }


def render_maintenance_report_text(report: dict[str, Any]) -> str:
    """Format a maintenance report dictionary as deterministic plain text."""
    s = report["summary"]
    lines: list[str] = [
        f"rules_file_present: {report['rules_file_present']}  "
        f"label_dict_present: {report['label_dict_present']}",
        f"summary: relation_folds={s['relation_folds']}  stub_merges={s['stub_merges']}  "
        f"unregistered={s['unregistered_relations']}  "
        f"rule_errors={s['rule_health_errors']}  rule_warnings={s['rule_health_warnings']}  "
        f"bilateral={s['bilateral_discrepancies']}  corrections={s['correction_candidates']}  "
        f"suppressed={s['suppressed_count']}  resurfaced={s['resurfaced_count']}",
    ]

    if report["relation_folds"]:
        lines.append("\n## Relation Folds")
        for item in report["relation_folds"]:
            lines.append(
                f"- {item['candidate_key']} [{item['match_kind']}] counts={item['counts']}"
            )

    if report["stub_merges"]:
        lines.append("\n## Stub Merges")
        for item in report["stub_merges"]:
            lines.append(
                f"- {item['candidate_key']} [{item['kind']}/{item['match_kind']}]"
            )

    if report["unregistered_relations"]:
        lines.append("\n## Unregistered Relations")
        for item in report["unregistered_relations"]:
            dict_info = ""
            if "in_label_dict" in item:
                dict_info = f" in_label_dict={item['in_label_dict']}"
            lines.append(
                f"- {item['rel']} (count={item['usage_count']}){dict_info}"
            )

    rh = report["rule_health"]
    if rh["errors"] or rh["warnings"] or rh["orphan_inverses"]:
        lines.append("\n## Rule Health")
        for err in rh["errors"]:
            lines.append(f"- ERROR [{err['code']}] {err['message']}")
        for warn in rh["warnings"]:
            lines.append(f"- WARN [{warn['code']}] {warn['message']}")
        for orp in rh["orphan_inverses"]:
            lines.append(f"- ORPHAN {orp['rel']} -> {orp['inverse']} ({orp['reason']})")

    bd = report["bilateral_discrepancies"]
    if bd["items"]:
        lines.append("\n## Bilateral Discrepancies")
        for item in bd["items"]:
            lines.append(
                f"- {item['candidate_key']} ({', '.join(item['edges'])})"
            )

    if report["correction_candidates"]:
        lines.append("\n## Correction Candidates")
        for item in report["correction_candidates"]:
            lines.append(
                f"- {item['candidate_key']} (delta_h={item['recorded_delta_hours']})"
            )

    footer = report["attention_footer"]
    lines.append("\n## Attention / Promotion Summary")
    lines.append(f"needs_attention: {len(footer['needs_attention'])}")
    for item in footer["needs_attention"]:
        if item["kind"] == "rule_health_error":
            lines.append(f"  - rule_error [{item['code']}] {item['message']}")
        else:
            lines.append(
                f"  - correction {item['record_id']} [{item['status']}] {item['reason']}"
            )
    lines.append(f"promotion_candidates: {len(footer['promotion_candidates'])}")
    for item in footer["promotion_candidates"]:
        lines.append(
            f"  - {item['candidate_key']} (reject_count={item['reject_count']}) {item['reason']}"
        )
    return "\n".join(lines)
