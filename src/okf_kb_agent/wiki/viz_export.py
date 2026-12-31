"""Standalone deterministic single-file HTML visualizer export for OKF knowledge bases.

Exports a read-only, zero-external-dependency HTML file visualizing:
- Reference pulls (牽引)
- Explicit vs inferred relations (with both-sides ``explicit_both`` dedup)
- Virtual stub gaps with provenance
- Dual time axis (precision-preserving ``event_at`` and ``recorded_at``)

Never mutates the target KB directory (always builds its derived SQLite index
in a temporary directory outside the KB) and contains no weight, confidence, or
score fields.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sqlite3
import sys
import tempfile
import tomllib
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .export_filter import _UNIX_HOME_RE, _WIN_HOME_RE
from .frontmatter import FrontmatterError, parse_frontmatter
from .relations_engine import (
    MAX_TRANSITIVE_DEPTH,
    ORIGIN_PRIORITY,
    dedup_and_merge_relations,
    expand_transitive,
    query_relations,
)
from .relations_rules import load_relation_rules
from .sqlite_backend import SQLiteSearchBackend
from .time_axis import PRECISION_ORDER, parse_event_time

__all__ = [
    "POLICY_CONFIG_ENV",
    "POLICY_CONFIG_RELATIVE_PATH",
    "POLICY_VERSION",
    "REFUSE_SENTINEL_NAME",
    "RefusedKBError",
    "VizPolicy",
    "VizPolicyError",
    "build_viz_data",
    "discover_viz_policy_path",
    "export_viz_html",
    "load_viz_policy",
    "main",
    "render_viz_html",
]

POLICY_VERSION = 1
POLICY_CONFIG_ENV = "OKF_VIZ_POLICY_CONFIG"
POLICY_CONFIG_RELATIVE_PATH = "okf-kb-agent/viz_policy.toml"
REFUSE_SENTINEL_NAME = ".okf-viz-refuse"

_ALLOWED_POLICY_KEYS = frozenset({
    "version",
    "refuse_kb_tokens",
    "exclude_tags",
    "exclude_tokens",
    "scrub_terms",
    "scrub_home_paths",
})

_ORIGIN_ORDER = (
    "explicit_both",
    "explicit_src",
    "inferred_inverse",
    "inferred_symmetric",
    "inferred_parent",
    "inferred_transitive",
)
_PULL_ORIGINS = frozenset({"explicit_both", "explicit_src", "inferred_inverse"})


class RefusedKBError(ValueError):
    """Raised when a KB path, label, sentinel, or index metadata is refused."""


class VizPolicyError(ValueError):
    """Raised when a viz policy config is invalid or a post-build leak check fails."""


@dataclass(frozen=True)
class VizPolicy:
    """Validated policy controlling refusal, exclusion, and display scrubbing."""

    refuse_kb_tokens: tuple[str, ...] = ()
    exclude_tags: tuple[str, ...] = ()
    exclude_tokens: tuple[str, ...] = ()
    scrub_terms: tuple[tuple[str, str], ...] = ()
    scrub_home_paths: bool = False


def _validate_str_list(raw: Any, field_name: str) -> tuple[str, ...]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise VizPolicyError(f"{field_name} must be a list of non-empty strings")
    out: list[str] = []
    seen_cf: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise VizPolicyError(f"{field_name} entries must be strings")
        cleaned = item.strip()
        if not cleaned:
            raise VizPolicyError(f"{field_name} entries must be non-empty")
        cf = cleaned.casefold()
        if cf not in seen_cf:
            seen_cf.add(cf)
            out.append(cleaned)
    return tuple(out)


def _as_str_iterable(raw: Any, field_name: str) -> list[str]:
    if isinstance(raw, (str, bytes, bytearray)):
        raise VizPolicyError(
            f"{field_name} must be an iterable of non-empty strings, not a bare string/bytes"
        )
    if not isinstance(raw, Iterable):
        raise VizPolicyError(f"{field_name} must be an iterable of non-empty strings")
    return list(raw)


def _validate_scrub_terms(raw: Any, field_name: str = "scrub_terms") -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    if isinstance(raw, Mapping):
        items: Iterable[Any] = raw.items()
    elif isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Iterable):
        raise VizPolicyError(
            f"{field_name} must be a mapping or iterable of (OLD, NEW) string pairs"
        )
    else:
        items = raw
    out: dict[str, str] = {}
    for entry in items:
        if (
            isinstance(entry, (str, bytes, bytearray))
            or not isinstance(entry, (tuple, list))
            or len(entry) != 2
        ):
            raise VizPolicyError(f"{field_name} entries must be (OLD, NEW) string pairs")
        old, new = entry
        if not isinstance(old, str) or not isinstance(new, str):
            raise VizPolicyError(f"{field_name} keys and values must be strings")
        if not old:
            raise VizPolicyError(f"{field_name} keys must be non-empty")
        out[old] = new
    return tuple(sorted(out.items(), key=lambda kv: (-len(kv[0]), kv[0])))


def _parse_policy_dict(data: Any, *, source: str) -> VizPolicy:
    if not isinstance(data, dict) or not data:
        raise VizPolicyError(f"Viz policy config must be a non-empty mapping: {source}")
    unknown = set(data.keys()) - _ALLOWED_POLICY_KEYS
    if unknown:
        names = ", ".join(sorted(str(k) for k in unknown))
        raise VizPolicyError(f"Unknown viz policy key(s) in {source}: {names}")
    if "version" not in data:
        raise VizPolicyError(f"Viz policy config missing required 'version': {source}")
    version = data["version"]
    if type(version) is not int or version != POLICY_VERSION:
        raise VizPolicyError(
            f"Unsupported viz policy version in {source}: expected {POLICY_VERSION}, got {version!r}"
        )

    refuse_kb_tokens = (
        _validate_str_list(data["refuse_kb_tokens"], "refuse_kb_tokens")
        if "refuse_kb_tokens" in data
        else ()
    )
    exclude_tags = (
        _validate_str_list(data["exclude_tags"], "exclude_tags")
        if "exclude_tags" in data
        else ()
    )
    exclude_tokens = (
        _validate_str_list(data["exclude_tokens"], "exclude_tokens")
        if "exclude_tokens" in data
        else ()
    )
    if "scrub_terms" in data:
        raw_scrub = data["scrub_terms"]
        if not isinstance(raw_scrub, dict):
            raise VizPolicyError(f"scrub_terms in {source} must be a mapping")
        scrub_terms = _validate_scrub_terms(raw_scrub, "scrub_terms")
    else:
        scrub_terms = ()
    if "scrub_home_paths" in data:
        raw_home = data["scrub_home_paths"]
        if not isinstance(raw_home, bool):
            raise VizPolicyError(f"scrub_home_paths in {source} must be a boolean")
        scrub_home_paths = raw_home
    else:
        scrub_home_paths = False

    return VizPolicy(
        refuse_kb_tokens=refuse_kb_tokens,
        exclude_tags=exclude_tags,
        exclude_tokens=exclude_tokens,
        scrub_terms=scrub_terms,
        scrub_home_paths=scrub_home_paths,
    )


def load_viz_policy(path: str | Path) -> VizPolicy:
    """Load and strictly validate a ``version = 1`` TOML or JSON viz policy file."""
    p = Path(path)
    if not p.exists() or not p.is_file():
        raise VizPolicyError(f"Viz policy config file not found: {p}")
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise VizPolicyError(f"Failed to read viz policy config {p}: {exc}") from exc
    if not text.strip():
        raise VizPolicyError(f"Viz policy config file is empty: {p}")

    suffix = p.suffix.lower()
    if suffix == ".toml":
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise VizPolicyError(f"Invalid TOML in viz policy config {p}: {exc}") from exc
    elif suffix == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise VizPolicyError(f"Invalid JSON in viz policy config {p}: {exc}") from exc
    else:
        raise VizPolicyError(
            f"Unsupported viz policy format {p.suffix!r} for {p} (expected .toml or .json)"
        )
    return _parse_policy_dict(data, source=str(p))


def discover_viz_policy_path(
    explicit_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path | None:
    """Discover viz policy config path without reading any file contents.

    Precedence: explicit path > ``OKF_VIZ_POLICY_CONFIG`` > XDG/home default.
    """
    if explicit_path is not None:
        if not str(explicit_path).strip():
            raise VizPolicyError("--policy-config must be a non-empty path")
        return Path(explicit_path)
    env_map = os.environ if env is None else env
    env_val = str(env_map.get(POLICY_CONFIG_ENV, "")).strip()
    if env_val:
        return Path(env_val)
    xdg = str(env_map.get("XDG_CONFIG_HOME", "")).strip()
    base = Path(xdg) if xdg else (Path.home() if home is None else home) / ".config"
    candidate = base / POLICY_CONFIG_RELATIVE_PATH
    if os.path.lexists(candidate):
        return candidate
    return None


def _merge_policy(
    base: VizPolicy | None,
    *,
    refuse_kb_tokens: Iterable[str] = (),
    exclude_tags: Iterable[str] = (),
    exclude_tokens: Iterable[str] = (),
    scrub_terms: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
    scrub_home_paths: bool = False,
) -> VizPolicy:
    base_pol = base if base is not None else VizPolicy()
    if not isinstance(base_pol, VizPolicy):
        raise VizPolicyError("policy must be a VizPolicy instance or None")

    merged_refuse = _validate_str_list(
        _as_str_iterable(base_pol.refuse_kb_tokens, "refuse_kb_tokens")
        + _as_str_iterable(refuse_kb_tokens, "refuse_kb_tokens"),
        "refuse_kb_tokens",
    )
    merged_tags = _validate_str_list(
        _as_str_iterable(base_pol.exclude_tags, "exclude_tags")
        + _as_str_iterable(exclude_tags, "exclude_tags"),
        "exclude_tags",
    )
    merged_tokens = _validate_str_list(
        _as_str_iterable(base_pol.exclude_tokens, "exclude_tokens")
        + _as_str_iterable(exclude_tokens, "exclude_tokens"),
        "exclude_tokens",
    )
    extra_scrub = _validate_scrub_terms(scrub_terms, "scrub_terms")
    scrub_map = dict(_validate_scrub_terms(base_pol.scrub_terms, "scrub_terms"))
    scrub_map.update(extra_scrub)
    merged_scrub = tuple(sorted(scrub_map.items(), key=lambda kv: (-len(kv[0]), kv[0])))
    merged_home = bool(base_pol.scrub_home_paths or scrub_home_paths)
    return VizPolicy(
        refuse_kb_tokens=merged_refuse,
        exclude_tags=merged_tags,
        exclude_tokens=merged_tokens,
        scrub_terms=merged_scrub,
        scrub_home_paths=merged_home,
    )


def _check_index_refusal(index_path: Path) -> None:
    if not os.path.lexists(index_path):
        return
    if index_path.is_dir():
        return
    try:
        raw_bytes = index_path.read_bytes()
    except OSError:
        raise RefusedKBError("Refused KB: unreadable index.md") from None
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        if b"viz_export" in raw_bytes.lower():
            raise RefusedKBError("Refused KB: malformed index.md mentioning viz_export") from None
        return
    try:
        meta, _ = parse_frontmatter(text)
    except FrontmatterError:
        if "viz_export" in text.casefold():
            raise RefusedKBError("Refused KB: malformed index.md mentioning viz_export") from None
        return
    viz_flag = meta.get("viz_export")
    if viz_flag is False or (
        isinstance(viz_flag, str) and viz_flag.strip().casefold() == "false"
    ):
        raise RefusedKBError("Refused KB by index.md viz_export: false")


def _check_kb_self_refusal(resolved: Path, *, raw: Path | None = None) -> None:
    starts = (resolved,) if raw is None else (resolved, raw.absolute())
    checked: set[Path] = set()
    for start in starts:
        for directory in (start, *start.parents):
            if directory in checked:
                continue
            checked.add(directory)
            sentinel = directory / REFUSE_SENTINEL_NAME
            if os.path.lexists(sentinel):
                raise RefusedKBError(f"Refused KB by {REFUSE_SENTINEL_NAME} sentinel")
            _check_index_refusal(directory / "index.md")


def _check_refused_kb(kb_dir: str | Path, label: str | None, policy: VizPolicy) -> Path:
    raw = Path(kb_dir)
    resolved = raw.resolve()

    raw_posix_cf = raw.as_posix().casefold()
    resolved_posix_cf = resolved.as_posix().casefold()
    raw_parts_cf = [p.casefold() for p in raw.parts]
    resolved_parts_cf = [p.casefold() for p in resolved.parts]
    label_cf = label.casefold() if label is not None else None

    for token in policy.refuse_kb_tokens:
        tok_cf = token.casefold()
        if (
            tok_cf in raw_posix_cf
            or tok_cf in resolved_posix_cf
            or any(tok_cf in p for p in raw_parts_cf)
            or any(tok_cf in p for p in resolved_parts_cf)
        ):
            raise RefusedKBError("Refused KB path by policy")
        if label_cf is not None and tok_cf in label_cf:
            raise RefusedKBError("Refused KB label by policy")

    if not resolved.exists() or not resolved.is_dir():
        raise RefusedKBError(f"KB directory does not exist or is not a directory: {raw}")

    _check_kb_self_refusal(resolved, raw=raw)
    return resolved


def _read_note_tags(root: Path, rel_path: str) -> list[str]:
    file_path = root / rel_path
    try:
        text = file_path.read_text(encoding="utf-8")
        meta, _ = parse_frontmatter(text)
    except (OSError, UnicodeDecodeError, FrontmatterError):
        return []
    raw_tags = meta.get("tags")
    if isinstance(raw_tags, list):
        return sorted({str(t).strip() for t in raw_tags if isinstance(t, str) and str(t).strip()})
    if isinstance(raw_tags, str) and raw_tags.strip():
        return [raw_tags.strip()]
    return []


def _load_nodes_from_db(root: Path, db_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT node_key, display_path, node_kind, is_virtual_stub, "
            "doc_type, title, event_at, event_precision, recorded_at, in_degree "
            "FROM okf_nodes "
            "ORDER BY node_key ASC"
        ).fetchall()
    finally:
        conn.close()

    nodes: list[dict[str, Any]] = []
    for (
        node_key,
        display_path,
        node_kind,
        is_virtual_stub,
        doc_type,
        title,
        event_at,
        event_precision,
        recorded_at,
        in_degree,
    ) in rows:
        is_stub = bool(is_virtual_stub)
        tags = [] if is_stub else _read_note_tags(root, node_key)
        nodes.append({
            "id": str(node_key),
            "display_path": str(display_path),
            "title": str(title or node_key),
            "node_kind": str(node_kind),
            "is_virtual_stub": is_stub,
            "doc_type": str(doc_type or ""),
            "tags": tags,
            "event_at": event_at,
            "event_precision": event_precision,
            "recorded_at": recorded_at,
            "in_degree": int(in_degree or 0),
            "out_degree": 0,
        })
    return nodes


def _normalize_edge(rec: dict[str, Any]) -> dict[str, Any]:
    origin = str(rec.get("origin") or "explicit_src")
    is_inferred = origin.startswith("inferred_")
    inferred_type = rec.get("inferred_type") if is_inferred else None
    raw_path = rec.get("path") or []
    hops: list[dict[str, Any]] = []
    for h in raw_path:
        if isinstance(h, dict):
            hops.append({
                "src": str(h.get("src") or ""),
                "rel": str(h.get("rel") or ""),
                "dst": str(h.get("dst") or ""),
                "event_at": h.get("event_at"),
                "event_precision": h.get("event_precision"),
                "evidence_ref": str(h.get("evidence_ref") or ""),
            })
    ev_refs = sorted({str(r) for r in (rec.get("evidence_refs") or []) if r})
    return {
        "src": str(rec.get("src") or ""),
        "dst": str(rec.get("dst") or ""),
        "canonical_rel": str(rec.get("canonical_rel") or ""),
        "source_relation": str(rec.get("source_relation") or rec.get("canonical_rel") or ""),
        "origin": origin,
        "is_inferred": is_inferred,
        "inferred_type": inferred_type,
        "dst_is_stub": bool(rec.get("dst_is_stub", False)),
        "event_at": rec.get("event_at"),
        "event_precision": rec.get("event_precision"),
        "hop_count": int(rec.get("hop_count") or (len(hops) if hops else 1)),
        "path": hops,
        "evidence_refs": ev_refs,
    }


def _compile_token_patterns(tokens: Iterable[str]) -> tuple[re.Pattern[str], ...]:
    return tuple(
        re.compile(rf"(?<![A-Za-z0-9]){re.escape(tok)}(?![A-Za-z0-9])", re.IGNORECASE)
        for tok in tokens
    )


def _matches_any_token(text: str, token_patterns: tuple[re.Pattern[str], ...]) -> bool:
    return any(pat.search(text) is not None for pat in token_patterns)


def _is_excluded_node(
    node: dict[str, Any],
    exclude_tags_cf: frozenset[str],
    token_patterns: tuple[re.Pattern[str], ...],
) -> bool:
    tags = node.get("tags", ())
    if exclude_tags_cf and any(str(tag).strip().casefold() in exclude_tags_cf for tag in tags):
        return True
    if not token_patterns:
        return False
    if _matches_any_token(str(node.get("id", "")), token_patterns):
        return True
    if _matches_any_token(str(node.get("display_path", "")), token_patterns):
        return True
    if _matches_any_token(str(node.get("title", "")), token_patterns):
        return True
    return any(_matches_any_token(str(tag), token_patterns) for tag in tags)


_REF_ID_CONT_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-.")


def _ref_mentions_excluded(
    ref: str,
    dropped_ids_cf: set[str],
    token_patterns: tuple[re.Pattern[str], ...],
) -> bool:
    if token_patterns and _matches_any_token(ref, token_patterns):
        return True
    if not dropped_ids_cf:
        return False
    cf = ref.casefold()
    for did in dropped_ids_cf:
        start = 0
        while True:
            pos = cf.find(did, start)
            if pos == -1:
                break
            before_ok = pos == 0 or cf[pos - 1] not in _REF_ID_CONT_CHARS
            end = pos + len(did)
            after_ok = end == len(cf) or cf[end] not in _REF_ID_CONT_CHARS
            if before_ok and after_ok:
                return True
            start = pos + 1
    return False


def _is_excluded_edge(
    edge: dict[str, Any],
    dropped_ids_cf: set[str],
    token_patterns: tuple[re.Pattern[str], ...],
) -> bool:
    if edge["src"].casefold() in dropped_ids_cf or edge["dst"].casefold() in dropped_ids_cf:
        return True
    for hop in edge.get("path", ()):
        if hop.get("src", "").casefold() in dropped_ids_cf:
            return True
        if hop.get("dst", "").casefold() in dropped_ids_cf:
            return True
        if _ref_mentions_excluded(hop.get("evidence_ref", ""), dropped_ids_cf, token_patterns):
            return True
    for ref in edge.get("evidence_refs", ()):
        if _ref_mentions_excluded(ref, dropped_ids_cf, token_patterns):
            return True
    return False


def _scrub_display_text(
    text: str,
    scrub_terms: tuple[tuple[str, str], ...],
    scrub_home_paths: bool,
) -> str:
    result = text
    for old, new in scrub_terms:
        if old in result:
            result = result.replace(old, new)
    if scrub_home_paths:
        result = _WIN_HOME_RE.sub(lambda m: f"~{m.group('sep')}" if m.group("sep") else "~", result)
        result = _UNIX_HOME_RE.sub(lambda m: "~/" if m.group("sep") else "~", result)
    return result


def _check_display_leaks(
    value: str,
    field_path: str,
    policy: VizPolicy,
    violations: list[str],
) -> None:
    for old, _new in policy.scrub_terms:
        if old in value:
            violations.append(f"{field_path}: unscrubbed term")
    if policy.scrub_home_paths:
        if _UNIX_HOME_RE.search(value):
            violations.append(f"{field_path}: Unix home path")
        if _WIN_HOME_RE.search(value):
            violations.append(f"{field_path}: Windows home path")


def _verify_no_leaks(
    data: dict[str, Any],
    policy: VizPolicy,
    exclude_tags_cf: frozenset[str],
    token_patterns: tuple[re.Pattern[str], ...],
) -> None:
    violations: list[str] = []

    if exclude_tags_cf or token_patterns:
        if token_patterns:
            if _matches_any_token(str(data.get("kb_label", "")), token_patterns):
                violations.append("kb_label: excluded token")
            for idx, diag in enumerate(data.get("rule_diagnostics", ())):
                if _matches_any_token(str(diag.get("message", "")), token_patterns):
                    violations.append(f"rule_diagnostics[{idx}].message: excluded token")
                if _matches_any_token(str(diag.get("rel", "")), token_patterns):
                    violations.append(f"rule_diagnostics[{idx}].rel: excluded token")

        for idx, node in enumerate(data.get("nodes", ())):
            tags = node.get("tags", ())
            if exclude_tags_cf and any(str(t).strip().casefold() in exclude_tags_cf for t in tags):
                violations.append(f"nodes[{idx}].tags: excluded tag")
            if token_patterns:
                for field in ("id", "display_path", "title"):
                    if _matches_any_token(str(node.get(field, "")), token_patterns):
                        violations.append(f"nodes[{idx}].{field}: excluded token")
                if any(_matches_any_token(str(t), token_patterns) for t in tags):
                    violations.append(f"nodes[{idx}].tags: excluded token")

        if token_patterns:
            for idx, edge in enumerate(data.get("edges", ())):
                for field in ("src", "dst"):
                    if _matches_any_token(str(edge.get(field, "")), token_patterns):
                        violations.append(f"edges[{idx}].{field}: excluded token")
                for h_idx, hop in enumerate(edge.get("path", ())):
                    for field in ("src", "dst", "evidence_ref"):
                        if _matches_any_token(str(hop.get(field, "")), token_patterns):
                            violations.append(f"edges[{idx}].path[{h_idx}].{field}: excluded token")
                for r_idx, ref in enumerate(edge.get("evidence_refs", ())):
                    if _matches_any_token(str(ref), token_patterns):
                        violations.append(f"edges[{idx}].evidence_refs[{r_idx}]: excluded token")

    if policy.scrub_terms or policy.scrub_home_paths:
        _check_display_leaks(str(data.get("kb_label", "")), "kb_label", policy, violations)
        for idx, diag in enumerate(data.get("rule_diagnostics", ())):
            _check_display_leaks(str(diag.get("message", "")), f"rule_diagnostics[{idx}].message", policy, violations)
        for idx, node in enumerate(data.get("nodes", ())):
            _check_display_leaks(str(node.get("title", "")), f"nodes[{idx}].title", policy, violations)
            _check_display_leaks(str(node.get("display_path", "")), f"nodes[{idx}].display_path", policy, violations)
            for t_idx, tag in enumerate(node.get("tags", ())):
                _check_display_leaks(str(tag), f"nodes[{idx}].tags[{t_idx}]", policy, violations)
        for idx, stub in enumerate(data.get("stub_gaps", ())):
            _check_display_leaks(str(stub.get("title", "")), f"stub_gaps[{idx}].title", policy, violations)
            _check_display_leaks(str(stub.get("display_path", "")), f"stub_gaps[{idx}].display_path", policy, violations)
        timeline = data.get("timeline", {})
        for bucket in ("known_events", "unknown_events"):
            for idx, item in enumerate(timeline.get(bucket, ())):
                _check_display_leaks(
                    str(item.get("title", "")),
                    f"timeline.{bucket}[{idx}].title",
                    policy,
                    violations,
                )

    if violations:
        suffix = f" (+{len(violations) - 10} more)" if len(violations) > 10 else ""
        raise VizPolicyError(
            f"viz export leak self-check failed: {'; '.join(violations[:10])}{suffix}"
        )


def _event_sort_key(node: dict[str, Any]) -> tuple[Any, ...]:
    et = parse_event_time(node["event_at"])
    assert et is not None
    return (
        et.year,
        et.month or 0,
        et.day or 0,
        PRECISION_ORDER.get(et.precision, 0),
        et.raw,
        node["id"],
    )


def _rebuild_pulls(
    edges: list[dict[str, Any]],
    stub_ids: set[str],
) -> list[dict[str, Any]]:
    by_target: dict[str, dict[str, Any]] = {}
    for edge in edges:
        if edge["origin"] not in _PULL_ORIGINS:
            continue
        dst = edge["dst"]
        entry = by_target.setdefault(
            dst,
            {
                "target": dst,
                "is_virtual_stub": dst in stub_ids,
                "pull_count": 0,
                "introduces_count": 0,
                "pulled_by": [],
            },
        )
        entry["pulled_by"].append({
            "src": edge["src"],
            "rel": edge["canonical_rel"],
            "origin": edge["origin"],
            "evidence_refs": list(edge["evidence_refs"]),
        })

    pulls = list(by_target.values())
    for entry in pulls:
        entry["pulled_by"].sort(key=lambda p: (p["src"], p["rel"], p["origin"]))
        entry["pull_count"] = len(entry["pulled_by"])
        entry["introduces_count"] = sum(
            1 for p in entry["pulled_by"] if p["rel"] == "introduces"
        )
    pulls.sort(key=lambda p: (-p["pull_count"], -p["introduces_count"], p["target"]))
    return pulls


def _rebuild_stub_gaps(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    prov_by_stub: dict[str, list[dict[str, Any]]] = {}
    for edge in edges:
        if edge["is_inferred"]:
            continue
        if not edge["dst_is_stub"]:
            continue
        ev_ref = edge["evidence_refs"][0] if edge["evidence_refs"] else ""
        if edge["path"]:
            ev_ref = edge["path"][0].get("evidence_ref") or ev_ref
        prov_by_stub.setdefault(edge["dst"], []).append({
            "src": edge["src"],
            "rel": edge["source_relation"],
            "canonical_rel": edge["canonical_rel"],
            "event_at": edge["event_at"],
            "event_precision": edge["event_precision"],
            "evidence_ref": ev_ref,
        })

    stub_gaps: list[dict[str, Any]] = []
    for node in nodes:
        if not node["is_virtual_stub"]:
            continue
        prov = sorted(
            prov_by_stub.get(node["id"], []),
            key=lambda p: (p["src"], p["canonical_rel"], p["rel"], p["evidence_ref"]),
        )
        stub_gaps.append({
            "id": node["id"],
            "display_path": node["display_path"],
            "title": node["title"],
            "in_degree": node["in_degree"],
            "provenance": prov,
        })
    stub_gaps.sort(key=lambda s: (-s["in_degree"], s["id"]))
    return stub_gaps


def _rebuild_timeline(nodes: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    known: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []

    for node in nodes:
        if node["is_virtual_stub"]:
            continue
        raw_ev = node["event_at"]
        et = None
        if raw_ev is not None:
            try:
                et = parse_event_time(raw_ev)
            except ValueError:
                et = None
        if et is not None:
            known.append({
                "id": node["id"],
                "title": node["title"],
                "doc_type": node["doc_type"],
                "event_at": et.raw,
                "event_precision": et.precision,
                "recorded_at": node["recorded_at"],
            })
        else:
            unknown.append({
                "id": node["id"],
                "title": node["title"],
                "doc_type": node["doc_type"],
                "event_at": None,
                "event_precision": None,
                "recorded_at": node["recorded_at"],
            })

    known.sort(key=_event_sort_key)
    unknown.sort(key=lambda n: n["id"])
    return {"known_events": known, "unknown_events": unknown}


def build_viz_data(
    kb_dir: str | Path,
    *,
    label: str | None = None,
    policy: VizPolicy | None = None,
    refuse_kb_tokens: Iterable[str] = (),
    exclude_tags: Iterable[str] = (),
    exclude_tokens: Iterable[str] = (),
    scrub_terms: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
    scrub_home_paths: bool = False,
    include_transitive: bool = True,
    max_depth: int = 3,
) -> dict[str, Any]:
    """Read a KB read-only via a temp SQLite DB and return deterministic viz data.

    Never reads host policy config implicitly; callers pass ``policy`` and/or
    additive override parameters. KB self-refusal is always enforced.
    """
    eff_policy = _merge_policy(
        policy,
        refuse_kb_tokens=refuse_kb_tokens,
        exclude_tags=exclude_tags,
        exclude_tokens=exclude_tokens,
        scrub_terms=scrub_terms,
        scrub_home_paths=scrub_home_paths,
    )
    root = _check_refused_kb(kb_dir, label, eff_policy)
    kb_label = label if label is not None else root.name
    depth_limit = max(1, min(int(max_depth), MAX_TRANSITIVE_DEPTH))

    exclude_tags_cf = frozenset(t.casefold() for t in eff_policy.exclude_tags)
    token_patterns = _compile_token_patterns(eff_policy.exclude_tokens)
    has_exclusions = bool(exclude_tags_cf or token_patterns)

    ruleset = load_relation_rules(root)
    rule_diagnostics = sorted(
        (d.as_dict() for d in ruleset.diagnostics),
        key=lambda d: (d["severity"], d["code"], d["rel"], d["message"]),
    )

    with tempfile.TemporaryDirectory(prefix="okf_viz_") as tmp_dir:
        db_path = Path(tmp_dir) / "index.sqlite3"
        backend = SQLiteSearchBackend(root, db_path=db_path, auto_sync=True)
        try:
            all_nodes = _load_nodes_from_db(root, db_path)
            base_result = query_relations(
                backend,
                include_stubs=True,
                transitive=False,
            )
            raw_records: list[dict[str, Any]] = list(base_result["relations"])

            if include_transitive and ruleset.present:
                active_transitive = sorted(
                    rel_name
                    for rel_name, rule in ruleset.rules.items()
                    if not rule.disabled and rule.transitive
                )
                real_ids = sorted(
                    n["id"] for n in all_nodes if not n["is_virtual_stub"]
                )
                for rel_name in active_transitive:
                    for src_id in real_ids:
                        raw_records.extend(
                            expand_transitive(
                                backend,
                                src_id,
                                rel_name,
                                max_depth=depth_limit,
                                include_stubs=True,
                            )
                        )

            merged_records = dedup_and_merge_relations(raw_records, ruleset)
        finally:
            backend.close()

    all_edges = [_normalize_edge(r) for r in merged_records]
    all_edges.sort(
        key=lambda e: (
            e["src"],
            e["canonical_rel"],
            e["dst"],
            ORIGIN_PRIORITY.get(e["origin"], 99),
            e["source_relation"],
        )
    )
    # Final deterministic dedup by (src, canonical_rel, dst, origin)
    deduped_edges: list[dict[str, Any]] = []
    seen_edge_keys: set[tuple[str, str, str, str]] = set()
    for edge in all_edges:
        ekey = (edge["src"], edge["canonical_rel"], edge["dst"], edge["origin"])
        if ekey in seen_edge_keys:
            continue
        seen_edge_keys.add(ekey)
        deduped_edges.append(edge)

    excluded_nodes = 0
    excluded_edges = 0
    if has_exclusions:
        dropped_ids_cf = {
            n["id"].casefold()
            for n in all_nodes
            if _is_excluded_node(n, exclude_tags_cf, token_patterns)
        }
        surviving_nodes = [
            n for n in all_nodes if n["id"].casefold() not in dropped_ids_cf
        ]
        excluded_nodes += len(all_nodes) - len(surviving_nodes)

        surviving_edges: list[dict[str, Any]] = []
        for edge in deduped_edges:
            if _is_excluded_edge(edge, dropped_ids_cf, token_patterns):
                excluded_edges += 1
            else:
                surviving_edges.append(edge)
    else:
        surviving_nodes = list(all_nodes)
        surviving_edges = list(deduped_edges)

    # Recompute explicit in_degree / out_degree from surviving explicit edges
    in_deg: Counter[str] = Counter()
    out_deg: Counter[str] = Counter()
    for edge in surviving_edges:
        if not edge["is_inferred"]:
            out_deg[edge["src"]] += 1
            in_deg[edge["dst"]] += 1

    # Drop virtual stubs left with in_degree == 0 (when exclusions removed their only referrer)
    final_nodes: list[dict[str, Any]] = []
    dropped_stub_ids: set[str] = set()
    for node in surviving_nodes:
        nd = dict(node)
        nd["in_degree"] = int(in_deg.get(nd["id"], 0))
        nd["out_degree"] = int(out_deg.get(nd["id"], 0))
        if nd["is_virtual_stub"] and nd["in_degree"] == 0:
            dropped_stub_ids.add(nd["id"])
            if has_exclusions:
                excluded_nodes += 1
            continue
        final_nodes.append(nd)

    if dropped_stub_ids:
        final_edges = [
            e for e in surviving_edges
            if e["src"] not in dropped_stub_ids and e["dst"] not in dropped_stub_ids
        ]
        if has_exclusions:
            excluded_edges += len(surviving_edges) - len(final_edges)
    else:
        final_edges = surviving_edges

    final_nodes.sort(key=lambda n: n["id"])
    final_edges.sort(
        key=lambda e: (
            e["src"],
            e["canonical_rel"],
            e["dst"],
            ORIGIN_PRIORITY.get(e["origin"], 99),
            e["source_relation"],
        )
    )

    node_ids = {n["id"] for n in final_nodes}
    stub_ids = {n["id"] for n in final_nodes if n["is_virtual_stub"]}
    for edge in final_edges:
        edge["dst_is_stub"] = edge["dst"] in stub_ids

    # Keep only edges whose endpoints exist in surviving nodes
    final_edges = [
        e for e in final_edges if e["src"] in node_ids and e["dst"] in node_ids
    ]

    pulls = _rebuild_pulls(final_edges, stub_ids)
    stub_gaps = _rebuild_stub_gaps(final_nodes, final_edges)
    timeline = _rebuild_timeline(final_nodes)

    inferred_by_type = {
        "inverse": 0,
        "symmetric": 0,
        "parent_rollup": 0,
        "transitive": 0,
    }
    explicit_edges = 0
    explicit_both_edges = 0
    inferred_edges = 0
    for edge in final_edges:
        if edge["is_inferred"]:
            inferred_edges += 1
            itype = edge.get("inferred_type")
            if itype in inferred_by_type:
                inferred_by_type[itype] += 1
        else:
            explicit_edges += 1
            if edge["origin"] == "explicit_both":
                explicit_both_edges += 1

    real_nodes = sum(1 for n in final_nodes if not n["is_virtual_stub"])
    virtual_stubs = sum(1 for n in final_nodes if n["is_virtual_stub"])

    if eff_policy.scrub_terms or eff_policy.scrub_home_paths:
        st = eff_policy.scrub_terms
        sh = eff_policy.scrub_home_paths
        kb_label = _scrub_display_text(kb_label, st, sh)
        for diag in rule_diagnostics:
            diag["message"] = _scrub_display_text(str(diag.get("message", "")), st, sh)
        for node in final_nodes:
            node["title"] = _scrub_display_text(node["title"], st, sh)
            node["display_path"] = _scrub_display_text(node["display_path"], st, sh)
            node["tags"] = [_scrub_display_text(str(t), st, sh) for t in node.get("tags", ())]
        for stub in stub_gaps:
            stub["title"] = _scrub_display_text(stub["title"], st, sh)
            stub["display_path"] = _scrub_display_text(stub["display_path"], st, sh)
        for bucket in ("known_events", "unknown_events"):
            for item in timeline[bucket]:
                item["title"] = _scrub_display_text(item["title"], st, sh)

    summary = {
        "real_nodes": real_nodes,
        "virtual_stubs": virtual_stubs,
        "explicit_edges": explicit_edges,
        "explicit_both_edges": explicit_both_edges,
        "inferred_edges": inferred_edges,
        "inferred_by_type": inferred_by_type,
        "pull_targets": len(pulls),
        "known_event_nodes": len(timeline["known_events"]),
        "unknown_event_nodes": len(timeline["unknown_events"]),
        "excluded_nodes": excluded_nodes,
        "excluded_edges": excluded_edges,
    }

    data = {
        "kb_label": kb_label,
        "rules_present": bool(ruleset.present),
        "rule_diagnostics": rule_diagnostics,
        "summary": summary,
        "nodes": final_nodes,
        "edges": final_edges,
        "pulls": pulls,
        "stub_gaps": stub_gaps,
        "timeline": timeline,
    }
    _verify_no_leaks(data, eff_policy, exclude_tags_cf, token_patterns)
    return data


def _safe_json_for_html(data: dict[str, Any]) -> str:
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def render_viz_html(data: dict[str, Any]) -> str:
    """Render deterministic standalone single-file HTML from ``build_viz_data`` output."""
    kb_label_esc = html.escape(str(data.get("kb_label", "")), quote=True)
    summary = data.get("summary", {})
    inferred_by_type = summary.get("inferred_by_type", {})
    rules_present = bool(data.get("rules_present", False))
    diag_count = len(data.get("rule_diagnostics", ()))
    rules_badge = "rules: present" if rules_present else "rules: absent"
    if diag_count:
        rules_badge += f" ({diag_count} diag)"
    rules_badge_esc = html.escape(rules_badge, quote=True)

    summary_cards = [
        ("Real Nodes", int(summary.get("real_nodes", 0))),
        ("Virtual Stubs", int(summary.get("virtual_stubs", 0))),
        ("Explicit Edges", int(summary.get("explicit_edges", 0))),
        ("Explicit Both", int(summary.get("explicit_both_edges", 0))),
        ("Inferred Edges", int(summary.get("inferred_edges", 0))),
        ("Inverse / Sym", f"{int(inferred_by_type.get('inverse', 0))} / {int(inferred_by_type.get('symmetric', 0))}"),
        ("Parent / Trans", f"{int(inferred_by_type.get('parent_rollup', 0))} / {int(inferred_by_type.get('transitive', 0))}"),
        ("Pull Targets", int(summary.get("pull_targets", 0))),
        ("Known Events", int(summary.get("known_event_nodes", 0))),
        ("Unknown Events", int(summary.get("unknown_event_nodes", 0))),
        ("Excluded", f"{int(summary.get('excluded_nodes', 0))}n / {int(summary.get('excluded_edges', 0))}e"),
    ]
    cards_html = "\n".join(
        f'<div class="stat"><div class="stat-label">{html.escape(str(k), quote=True)}</div>'
        f'<div class="stat-value">{html.escape(str(v), quote=True)}</div></div>'
        for k, v in summary_cards
    )

    embedded_json = _safe_json_for_html(data)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{kb_label_esc} — OKF Relation &amp; Time-Axis Visualizer</title>
<style>
  :root {{
    --bg: #f6f7f9;
    --surface: #ffffff;
    --ink: #17202a;
    --muted: #566573;
    --border: #d5dce3;
    --accent: #1d4ed8;
    --ref-bg: #eef2ff;
    --ref-stroke: #4338ca;
    --real-bg: #ecfdf5;
    --real-stroke: #047857;
    --stub-bg: #fff7ed;
    --stub-stroke: #c2410c;
    --edge-explicit: #1f2937;
    --edge-both: #0f766e;
    --edge-inv: #7c3aed;
    --edge-sym: #2563eb;
    --edge-parent: #0891b2;
    --edge-trans: #b45309;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: var(--sans);
    background: var(--bg);
    color: var(--ink);
    line-height: 1.45;
  }}
  header {{
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 16px 24px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }}
  header h1 {{
    margin: 0;
    font-size: 1.25rem;
    font-weight: 700;
  }}
  .badge {{
    font-family: var(--mono);
    font-size: 0.75rem;
    padding: 3px 8px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: #f1f5f9;
    color: var(--muted);
  }}
  main {{
    max-width: 1360px;
    margin: 0 auto;
    padding: 20px 24px 48px;
  }}
  .stats {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
    gap: 10px;
    margin-bottom: 20px;
  }}
  .stat {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
  }}
  .stat-label {{
    font-size: 0.72rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
  }}
  .stat-value {{
    font-size: 1.15rem;
    font-weight: 700;
    font-family: var(--mono);
    margin-top: 2px;
  }}
  section {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px 18px;
    margin-bottom: 18px;
  }}
  section h2 {{
    margin: 0 0 12px;
    font-size: 1rem;
    font-weight: 700;
    display: flex;
    align-items: center;
    gap: 8px;
  }}
  .controls {{
    display: flex;
    flex-wrap: wrap;
    gap: 12px 18px;
    align-items: center;
    padding-bottom: 12px;
    border-bottom: 1px solid var(--border);
    margin-bottom: 12px;
    font-size: 0.85rem;
  }}
  .control-group {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px 12px;
    align-items: center;
  }}
  .control-group label {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    cursor: pointer;
    user-select: none;
  }}
  select, input[type="text"] {{
    font-family: var(--sans);
    font-size: 0.85rem;
    padding: 4px 8px;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: var(--surface);
    color: var(--ink);
  }}
  .graph-wrap {{
    overflow-x: auto;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: #fcfcfd;
  }}
  svg#graph {{
    display: block;
    min-width: 820px;
  }}
  .legend {{
    display: flex;
    flex-wrap: wrap;
    gap: 14px;
    margin-top: 10px;
    font-size: 0.78rem;
    color: var(--muted);
  }}
  .legend-item {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }}
  .swatch-line {{
    width: 24px;
    height: 0;
    border-top-width: 2px;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 0.84rem;
  }}
  th, td {{
    text-align: left;
    padding: 7px 10px;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
  }}
  th {{
    background: #f8fafc;
    font-weight: 600;
    font-size: 0.78rem;
    text-transform: uppercase;
    letter-spacing: 0.03em;
    color: var(--muted);
  }}
  .mono {{ font-family: var(--mono); font-size: 0.8rem; }}
  .pill {{
    display: inline-block;
    font-family: var(--mono);
    font-size: 0.72rem;
    padding: 2px 6px;
    border-radius: 4px;
    border: 1px solid var(--border);
    background: #f1f5f9;
    white-space: nowrap;
  }}
  .pill-explicit_both {{ background: #ccfbf1; border-color: #14b8a6; color: #0f766e; }}
  .pill-explicit_src {{ background: #e5e7eb; border-color: #9ca3af; color: #1f2937; }}
  .pill-inferred_inverse {{ background: #ede9fe; border-color: #a78bfa; color: #5b21b6; }}
  .pill-inferred_symmetric {{ background: #dbeafe; border-color: #60a5fa; color: #1e40af; }}
  .pill-inferred_parent {{ background: #cffafe; border-color: #22d3ee; color: #155e75; }}
  .pill-inferred_transitive {{ background: #fef3c7; border-color: #f59e0b; color: #92400e; }}
  .pill-stub {{ background: #ffedd5; border-color: #fb923c; color: #9a3412; }}
  .pill-year {{ background: #fef9c3; border-color: #eab308; color: #854d0e; }}
  .pill-month {{ background: #e0f2fe; border-color: #38bdf8; color: #075985; }}
  .pill-day {{ background: #dcfce7; border-color: #4ade80; color: #166534; }}
  .pill-datetime {{ background: #f3e8ff; border-color: #c084fc; color: #6b21a8; }}
  .muted {{ color: var(--muted); }}
  .table-scroll {{ overflow-x: auto; }}
</style>
</head>
<body>
<header>
  <h1>{kb_label_esc}</h1>
  <span class="badge">{rules_badge_esc}</span>
</header>
<main>
  <div class="stats">{cards_html}</div>

  <section id="sec-graph">
    <h2>Relation Graph (Refs / Real Notes / Virtual Stubs)</h2>
    <div class="controls">
      <div class="control-group" id="origin-filters"></div>
      <div class="control-group">
        <label for="rel-filter">Relation:</label>
        <select id="rel-filter"><option value="">All</option></select>
      </div>
      <div class="control-group">
        <label><input type="checkbox" id="toggle-stubs" checked> Show stubs</label>
      </div>
    </div>
    <div class="graph-wrap">
      <svg id="graph" width="960" height="320" role="img" aria-label="OKF Relation Graph"></svg>
    </div>
    <div class="legend">
      <span class="legend-item"><span class="swatch-line" style="border-top:2px solid #0f766e"></span>explicit_both</span>
      <span class="legend-item"><span class="swatch-line" style="border-top:2px solid #1f2937"></span>explicit_src</span>
      <span class="legend-item"><span class="swatch-line" style="border-top:2px dashed #7c3aed"></span>inferred_inverse</span>
      <span class="legend-item"><span class="swatch-line" style="border-top:2px dashed #2563eb"></span>inferred_symmetric</span>
      <span class="legend-item"><span class="swatch-line" style="border-top:2px dotted #0891b2"></span>inferred_parent</span>
      <span class="legend-item"><span class="swatch-line" style="border-top:2px dotted #b45309"></span>inferred_transitive</span>
    </div>
  </section>

  <section id="sec-pulls">
    <h2>Reference Pulls (牽引)</h2>
    <div class="table-scroll"><table id="tbl-pulls"></table></div>
  </section>

  <section id="sec-edges">
    <h2>Explicit vs Inferred Edges</h2>
    <div class="table-scroll"><table id="tbl-edges"></table></div>
  </section>

  <section id="sec-stubs">
    <h2>Stub Gaps</h2>
    <div class="table-scroll"><table id="tbl-stubs"></table></div>
  </section>

  <section id="sec-timeline-known">
    <h2>Timeline — Known Events (Raw Precision Preserved)</h2>
    <div class="table-scroll"><table id="tbl-timeline-known"></table></div>
  </section>

  <section id="sec-timeline-unknown">
    <h2>Timeline — Unknown Event Time</h2>
    <div class="table-scroll"><table id="tbl-timeline-unknown"></table></div>
  </section>

  <section id="sec-diagnostics" hidden>
    <h2>Rule Diagnostics</h2>
    <div class="table-scroll"><table id="tbl-diagnostics"></table></div>
  </section>
</main>
<script type="application/json" id="okf-viz-data">{embedded_json}</script>
<script>
(function() {{
  "use strict";
  var SVG_NS = "http://www.w3.org/2000/svg";
  var ORIGINS = [
    "explicit_both",
    "explicit_src",
    "inferred_inverse",
    "inferred_symmetric",
    "inferred_parent",
    "inferred_transitive"
  ];
  var ORIGIN_STYLE = {{
    explicit_both: {{ color: "#0f766e", dash: "", width: 2.0 }},
    explicit_src: {{ color: "#1f2937", dash: "", width: 1.6 }},
    inferred_inverse: {{ color: "#7c3aed", dash: "6,4", width: 1.5 }},
    inferred_symmetric: {{ color: "#2563eb", dash: "6,4", width: 1.5 }},
    inferred_parent: {{ color: "#0891b2", dash: "2,3", width: 1.5 }},
    inferred_transitive: {{ color: "#b45309", dash: "2,3", width: 1.6 }}
  }};

  var rawEl = document.getElementById("okf-viz-data");
  var DATA = JSON.parse(rawEl ? rawEl.textContent : "{{}}");

  function el(tag, attrs, text) {{
    var node = document.createElement(tag);
    if (attrs) {{
      Object.keys(attrs).forEach(function(k) {{
        node.setAttribute(k, String(attrs[k]));
      }});
    }}
    if (text !== undefined && text !== null) {{
      node.textContent = String(text);
    }}
    return node;
  }}

  function svgEl(tag, attrs, text) {{
    var node = document.createElementNS(SVG_NS, tag);
    if (attrs) {{
      Object.keys(attrs).forEach(function(k) {{
        node.setAttribute(k, String(attrs[k]));
      }});
    }}
    if (text !== undefined && text !== null) {{
      node.textContent = String(text);
    }}
    return node;
  }}

  function isRefNode(n) {{
    if (n.is_virtual_stub) return false;
    var dt = String(n.doc_type || "").toLowerCase();
    return dt === "reference" || dt === "ref" || String(n.id || "").indexOf("refs/") === 0;
  }}

  function shortLabel(text, maxLen) {{
    var s = String(text || "");
    if (s.length <= maxLen) return s;
    return s.slice(0, maxLen - 1) + "\u2026";
  }}

  function buildControls() {{
    var originWrap = document.getElementById("origin-filters");
    ORIGINS.forEach(function(origin) {{
      var cb = el("input", {{ type: "checkbox", "data-origin": origin, checked: "checked" }});
      cb.addEventListener("change", renderFiltered);
      var lbl = el("label");
      lbl.appendChild(cb);
      lbl.appendChild(el("span", {{ class: "pill pill-" + origin }}, origin));
      originWrap.appendChild(lbl);
    }});

    var relSel = document.getElementById("rel-filter");
    var relSet = {{}};
    (DATA.edges || []).forEach(function(e) {{
      if (e.canonical_rel) relSet[e.canonical_rel] = true;
    }});
    Object.keys(relSet).sort().forEach(function(r) {{
      relSel.appendChild(el("option", {{ value: r }}, r));
    }});
    relSel.addEventListener("change", renderFiltered);
    document.getElementById("toggle-stubs").addEventListener("change", renderFiltered);
  }}

  function getFilters() {{
    var enabledOrigins = {{}};
    document.querySelectorAll("#origin-filters input[data-origin]").forEach(function(cb) {{
      if (cb.checked) enabledOrigins[cb.getAttribute("data-origin")] = true;
    }});
    var rel = document.getElementById("rel-filter").value;
    var showStubs = document.getElementById("toggle-stubs").checked;
    return {{ enabledOrigins: enabledOrigins, rel: rel, showStubs: showStubs }};
  }}

  function renderGraph(filters) {{
    var svg = document.getElementById("graph");
    while (svg.firstChild) svg.removeChild(svg.firstChild);

    var nodes = (DATA.nodes || []).filter(function(n) {{
      return filters.showStubs || !n.is_virtual_stub;
    }});
    var nodeMap = {{}};
    var colRef = [];
    var colReal = [];
    var colStub = [];
    nodes.forEach(function(n) {{
      if (n.is_virtual_stub) colStub.push(n);
      else if (isRefNode(n)) colRef.push(n);
      else colReal.push(n);
    }});

    var boxW = 210;
    var boxH = 42;
    var gapY = 18;
    var topPad = 44;
    var botPad = 24;
    var colX = [30, 375, 720];
    var maxRows = Math.max(colRef.length, colReal.length, colStub.length, 1);
    var height = topPad + maxRows * (boxH + gapY) + botPad;
    var width = 960;

    svg.setAttribute("width", String(width));
    svg.setAttribute("height", String(height));
    svg.setAttribute("viewBox", "0 0 " + width + " " + height);

    var defs = svgEl("defs");
    ORIGINS.forEach(function(origin) {{
      var st = ORIGIN_STYLE[origin];
      var marker = svgEl("marker", {{
        id: "arr-" + origin,
        viewBox: "0 0 10 10",
        refX: "9",
        refY: "5",
        markerWidth: "6",
        markerHeight: "6",
        orient: "auto-start-reverse"
      }});
      marker.appendChild(svgEl("path", {{ d: "M 0 1 L 10 5 L 0 9 z", fill: st.color }}));
      defs.appendChild(marker);
    }});
    svg.appendChild(defs);

    var titles = [
      ["REFERENCES", colX[0] + boxW / 2],
      ["REAL NOTES", colX[1] + boxW / 2],
      ["VIRTUAL STUBS", colX[2] + boxW / 2]
    ];
    titles.forEach(function(t) {{
      svg.appendChild(svgEl("text", {{
        x: t[1], y: 24,
        "text-anchor": "middle",
        "font-size": "11",
        "font-weight": "700",
        fill: "#566573",
        "letter-spacing": "0.06em"
      }}, t[0]));
    }});

    function layoutCol(list, x, colIdx) {{
      list.forEach(function(n, idx) {{
        nodeMap[n.id] = {{
          node: n,
          col: colIdx,
          x: x,
          y: topPad + idx * (boxH + gapY),
          w: boxW,
          h: boxH
        }};
      }});
    }}
    layoutCol(colRef, colX[0], 0);
    layoutCol(colReal, colX[1], 1);
    layoutCol(colStub, colX[2], 2);

    var edgeGroup = svgEl("g");
    var pairCounts = {{}};
    (DATA.edges || []).forEach(function(e) {{
      if (!filters.enabledOrigins[e.origin]) return;
      if (filters.rel && e.canonical_rel !== filters.rel) return;
      var s = nodeMap[e.src];
      var d = nodeMap[e.dst];
      if (!s || !d) return;

      var pk = e.src < e.dst ? e.src + "|" + e.dst : e.dst + "|" + e.src;
      var idx = pairCounts[pk] || 0;
      pairCounts[pk] = idx + 1;
      var offset = (idx % 2 === 0 ? 1 : -1) * Math.ceil(idx / 2) * 14;

      var st = ORIGIN_STYLE[e.origin] || ORIGIN_STYLE.explicit_src;
      var pathD;
      if (s.col === d.col) {{
        var sideX = s.col === 1 ? s.x + s.w + 34 + Math.abs(offset) : s.x - 34 - Math.abs(offset);
        var sx = s.col === 1 ? s.x + s.w : s.x;
        var sy = s.y + s.h / 2 + (offset ? offset * 0.2 : 0);
        var dx = d.col === 1 ? d.x + d.w : d.x;
        var dy = d.y + d.h / 2 - (offset ? offset * 0.2 : 0);
        pathD = "M " + sx + " " + sy + " C " + sideX + " " + sy + ", " + sideX + " " + dy + ", " + dx + " " + dy;
      }} else {{
        var leftToRight = s.col < d.col;
        var sx2 = leftToRight ? s.x + s.w : s.x;
        var dx2 = leftToRight ? d.x : d.x + d.w;
        var sy2 = s.y + s.h / 2;
        var dy2 = d.y + d.h / 2;
        var midX = (sx2 + dx2) / 2;
        pathD = "M " + sx2 + " " + sy2 + " C " + midX + " " + (sy2 + offset) + ", " + midX + " " + (dy2 + offset) + ", " + dx2 + " " + dy2;
      }}

      var pAttrs = {{
        d: pathD,
        fill: "none",
        stroke: st.color,
        "stroke-width": st.width,
        "marker-end": "url(#arr-" + e.origin + ")",
        opacity: "0.86"
      }};
      if (st.dash) pAttrs["stroke-dasharray"] = st.dash;
      var pathEl = svgEl("path", pAttrs);
      pathEl.appendChild(svgEl("title", null, e.src + " --" + e.canonical_rel + "--> " + e.dst + " [" + e.origin + "]"));
      edgeGroup.appendChild(pathEl);
    }});
    svg.appendChild(edgeGroup);

    var nodeGroup = svgEl("g");
    Object.keys(nodeMap).sort().forEach(function(id) {{
      var pos = nodeMap[id];
      var n = pos.node;
      var fill = "#ecfdf5";
      var stroke = "#047857";
      var dash = "";
      if (n.is_virtual_stub) {{
        fill = "#fff7ed";
        stroke = "#c2410c";
        dash = "5,3";
      }} else if (pos.col === 0) {{
        fill = "#eef2ff";
        stroke = "#4338ca";
      }}
      var g = svgEl("g");
      var rAttrs = {{
        x: pos.x, y: pos.y, width: pos.w, height: pos.h,
        rx: 6, ry: 6, fill: fill, stroke: stroke, "stroke-width": "1.5"
      }};
      if (dash) rAttrs["stroke-dasharray"] = dash;
      g.appendChild(svgEl("rect", rAttrs));
      g.appendChild(svgEl("title", null, n.id + " — " + n.title + (n.event_at ? " (" + n.event_at + ")" : "")));
      var mainText = n.is_virtual_stub ? "[STUB] " + n.title : n.title;
      g.appendChild(svgEl("text", {{
        x: pos.x + 8, y: pos.y + 17,
        "font-size": "11.5", "font-weight": "600", fill: "#17202a"
      }}, shortLabel(mainText, 26)));
      var subText = n.event_at ? n.event_at + " · " + n.id : n.id;
      g.appendChild(svgEl("text", {{
        x: pos.x + 8, y: pos.y + 32,
        "font-size": "9.5", fill: "#566573", "font-family": "monospace"
      }}, shortLabel(subText, 30)));
      nodeGroup.appendChild(g);
    }});
    svg.appendChild(nodeGroup);
  }}

  function setTableHeader(table, headers) {{
    while (table.firstChild) table.removeChild(table.firstChild);
    var thead = el("thead");
    var tr = el("tr");
    headers.forEach(function(h) {{ tr.appendChild(el("th", null, h)); }});
    thead.appendChild(tr);
    table.appendChild(thead);
    var tbody = el("tbody");
    table.appendChild(tbody);
    return tbody;
  }}

  function renderPulls() {{
    var tbody = setTableHeader(
      document.getElementById("tbl-pulls"),
      ["Target", "Type", "Pull Count", "Introduces", "Pulled By"]
    );
    var pulls = DATA.pulls || [];
    if (!pulls.length) {{
      var empty = el("tr");
      empty.appendChild(el("td", {{ colspan: 5, class: "muted" }}, "No reference pulls."));
      tbody.appendChild(empty);
      return;
    }}
    pulls.forEach(function(p) {{
      var tr = el("tr");
      tr.appendChild(el("td", {{ class: "mono" }}, p.target));
      var typeTd = el("td");
      typeTd.appendChild(el("span", {{ class: p.is_virtual_stub ? "pill pill-stub" : "pill" }}, p.is_virtual_stub ? "STUB" : "real"));
      tr.appendChild(typeTd);
      tr.appendChild(el("td", {{ class: "mono" }}, p.pull_count));
      tr.appendChild(el("td", {{ class: "mono" }}, p.introduces_count));
      var byTd = el("td");
      (p.pulled_by || []).forEach(function(b, idx) {{
        if (idx > 0) byTd.appendChild(document.createElement("br"));
        byTd.appendChild(el("span", {{ class: "mono" }}, b.src + " (" + b.rel + ") "));
        byTd.appendChild(el("span", {{ class: "pill pill-" + b.origin }}, b.origin));
      }});
      tr.appendChild(byTd);
      tbody.appendChild(tr);
    }});
  }}

  function renderEdgesTable(filters) {{
    var tbody = setTableHeader(
      document.getElementById("tbl-edges"),
      ["Source", "Canonical Rel", "Target", "Origin", "Type", "Hops", "Event Time", "Evidence"]
    );
    var edges = (DATA.edges || []).filter(function(e) {{
      if (!filters.enabledOrigins[e.origin]) return false;
      if (filters.rel && e.canonical_rel !== filters.rel) return false;
      if (!filters.showStubs && e.dst_is_stub) return false;
      return true;
    }});
    if (!edges.length) {{
      var empty = el("tr");
      empty.appendChild(el("td", {{ colspan: 8, class: "muted" }}, "No matching edges."));
      tbody.appendChild(empty);
      return;
    }}
    edges.forEach(function(e) {{
      var tr = el("tr");
      tr.appendChild(el("td", {{ class: "mono" }}, e.src));
      tr.appendChild(el("td", {{ class: "mono" }}, e.canonical_rel));
      var dstTd = el("td", {{ class: "mono" }}, e.dst);
      if (e.dst_is_stub) {{
        dstTd.appendChild(document.createTextNode(" "));
        dstTd.appendChild(el("span", {{ class: "pill pill-stub" }}, "STUB"));
      }}
      tr.appendChild(dstTd);
      var origTd = el("td");
      origTd.appendChild(el("span", {{ class: "pill pill-" + e.origin }}, e.origin));
      tr.appendChild(origTd);
      tr.appendChild(el("td", {{ class: "mono" }}, e.inferred_type || "explicit"));
      tr.appendChild(el("td", {{ class: "mono" }}, e.hop_count));
      var evTd = el("td");
      if (e.event_at) {{
        evTd.appendChild(el("span", {{ class: "mono" }}, e.event_at));
        if (e.event_precision) {{
          evTd.appendChild(document.createTextNode(" "));
          evTd.appendChild(el("span", {{ class: "pill pill-" + e.event_precision }}, e.event_precision));
        }}
      }} else {{
        evTd.appendChild(el("span", {{ class: "muted" }}, "—"));
      }}
      tr.appendChild(evTd);
      tr.appendChild(el("td", {{ class: "mono muted" }}, (e.evidence_refs || []).join("; ")));
      tbody.appendChild(tr);
    }});
  }}

  function renderStubs() {{
    var tbody = setTableHeader(
      document.getElementById("tbl-stubs"),
      ["Stub", "In-Degree", "Provenance"]
    );
    var stubs = DATA.stub_gaps || [];
    if (!stubs.length) {{
      var empty = el("tr");
      empty.appendChild(el("td", {{ colspan: 3, class: "muted" }}, "No virtual stub gaps."));
      tbody.appendChild(empty);
      return;
    }}
    stubs.forEach(function(s) {{
      var tr = el("tr");
      var idTd = el("td", {{ class: "mono" }}, s.id + " ");
      idTd.appendChild(el("span", {{ class: "pill pill-stub" }}, "STUB"));
      tr.appendChild(idTd);
      tr.appendChild(el("td", {{ class: "mono" }}, s.in_degree));
      var pTd = el("td");
      (s.provenance || []).forEach(function(pr, idx) {{
        if (idx > 0) pTd.appendChild(document.createElement("br"));
        var line = pr.src + " --" + pr.canonical_rel + "-->";
        if (pr.event_at) line += " [" + pr.event_at + "]";
        if (pr.evidence_ref) line += " (" + pr.evidence_ref + ")";
        pTd.appendChild(el("span", {{ class: "mono" }}, line));
      }});
      tr.appendChild(pTd);
      tbody.appendChild(tr);
    }});
  }}

  function renderTimelines() {{
    var tl = DATA.timeline || {{}};
    var knownBody = setTableHeader(
      document.getElementById("tbl-timeline-known"),
      ["Event Time", "Precision", "Recorded At", "Title", "Path", "Type"]
    );
    var known = tl.known_events || [];
    if (!known.length) {{
      var ke = el("tr");
      ke.appendChild(el("td", {{ colspan: 6, class: "muted" }}, "No known event times."));
      knownBody.appendChild(ke);
    }} else {{
      known.forEach(function(item) {{
        var tr = el("tr");
        tr.appendChild(el("td", {{ class: "mono" }}, item.event_at));
        var prTd = el("td");
        prTd.appendChild(el("span", {{ class: "pill pill-" + item.event_precision }}, item.event_precision));
        tr.appendChild(prTd);
        tr.appendChild(el("td", {{ class: "mono muted" }}, item.recorded_at || "—"));
        tr.appendChild(el("td", null, item.title));
        tr.appendChild(el("td", {{ class: "mono" }}, item.id));
        tr.appendChild(el("td", null, item.doc_type));
        knownBody.appendChild(tr);
      }});
    }}

    var unkBody = setTableHeader(
      document.getElementById("tbl-timeline-unknown"),
      ["Recorded At", "Title", "Path", "Type"]
    );
    var unk = tl.unknown_events || [];
    if (!unk.length) {{
      var ue = el("tr");
      ue.appendChild(el("td", {{ colspan: 4, class: "muted" }}, "No undated real notes."));
      unkBody.appendChild(ue);
    }} else {{
      unk.forEach(function(item) {{
        var tr = el("tr");
        tr.appendChild(el("td", {{ class: "mono muted" }}, item.recorded_at || "—"));
        tr.appendChild(el("td", null, item.title));
        tr.appendChild(el("td", {{ class: "mono" }}, item.id));
        tr.appendChild(el("td", null, item.doc_type));
        unkBody.appendChild(tr);
      }});
    }}
  }}

  function renderDiagnostics() {{
    var diags = DATA.rule_diagnostics || [];
    if (!diags.length) return;
    document.getElementById("sec-diagnostics").hidden = false;
    var tbody = setTableHeader(
      document.getElementById("tbl-diagnostics"),
      ["Severity", "Code", "Relation", "Message"]
    );
    diags.forEach(function(d) {{
      var tr = el("tr");
      tr.appendChild(el("td", {{ class: "mono" }}, d.severity));
      tr.appendChild(el("td", {{ class: "mono" }}, d.code));
      tr.appendChild(el("td", {{ class: "mono" }}, d.rel));
      tr.appendChild(el("td", null, d.message));
      tbody.appendChild(tr);
    }});
  }}

  function renderFiltered() {{
    var filters = getFilters();
    renderGraph(filters);
    renderEdgesTable(filters);
  }}

  buildControls();
  renderFiltered();
  renderPulls();
  renderStubs();
  renderTimelines();
  renderDiagnostics();
}})();
</script>
</body>
</html>
"""


def export_viz_html(
    kb_dir: str | Path,
    out_path: str | Path,
    *,
    label: str | None = None,
    policy: VizPolicy | None = None,
    refuse_kb_tokens: Iterable[str] = (),
    exclude_tags: Iterable[str] = (),
    exclude_tokens: Iterable[str] = (),
    scrub_terms: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
    scrub_home_paths: bool = False,
    include_transitive: bool = True,
    max_depth: int = 3,
    json_out: str | Path | None = None,
) -> dict[str, Any]:
    """Build viz data, write standalone HTML (and optional JSON), and return summary."""
    data = build_viz_data(
        kb_dir,
        label=label,
        policy=policy,
        refuse_kb_tokens=refuse_kb_tokens,
        exclude_tags=exclude_tags,
        exclude_tokens=exclude_tokens,
        scrub_terms=scrub_terms,
        scrub_home_paths=scrub_home_paths,
        include_transitive=include_transitive,
        max_depth=max_depth,
    )
    html_text = render_viz_html(data)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_text, encoding="utf-8")

    if json_out is not None:
        jp = Path(json_out)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(
            json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
    return data["summary"]


def _parse_cli_scrub_terms(raw_items: list[str]) -> dict[str, str]:
    terms: dict[str, str] = {}
    for item in raw_items:
        if "=" not in item:
            raise VizPolicyError(f"invalid --scrub-term {item!r}: expected OLD=NEW")
        old, new = item.split("=", 1)
        if not old:
            raise VizPolicyError(f"invalid --scrub-term {item!r}: OLD must be non-empty")
        terms[old] = new
    return terms


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="okf_kb_agent.wiki.viz_export",
        description="Export a standalone static HTML visualizer for an OKF KB.",
    )
    parser.add_argument("kb_dir", help="Path to the OKF KB directory")
    parser.add_argument("-o", "--output", required=True, help="Output HTML file path")
    parser.add_argument("--label", default=None, help="Display label for the KB")
    parser.add_argument(
        "--policy-config",
        default=None,
        help="Path to a version=1 TOML/JSON viz policy config file",
    )
    parser.add_argument(
        "--no-policy-config",
        action="store_true",
        help="Ignore policy config discovery",
    )
    parser.add_argument(
        "--allow-unconfigured",
        action="store_true",
        help="Allow running without a discovered viz policy config",
    )
    parser.add_argument(
        "--refuse-kb-token",
        action="append",
        default=[],
        help="Refuse KBs whose path or label contains TOKEN (casefold substring; repeatable)",
    )
    parser.add_argument(
        "--exclude-tag",
        action="append",
        default=[],
        help="Exclude notes carrying TAG (exact casefold; repeatable)",
    )
    parser.add_argument(
        "--exclude-token",
        action="append",
        default=[],
        help="Exclude notes/edges matching TOKEN on token boundaries (repeatable)",
    )
    parser.add_argument(
        "--scrub-term",
        action="append",
        default=[],
        help="Scrub display text using OLD=NEW longest-first (repeatable)",
    )
    parser.add_argument(
        "--scrub-home-paths",
        action="store_true",
        help="Scrub Unix/Windows home directory paths from display fields",
    )
    parser.add_argument(
        "--no-transitive",
        action="store_true",
        help="Disable transitive relation expansion",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=3,
        help="Maximum transitive BFS depth (capped at 6)",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional path to also write the viz data JSON",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.policy_config is not None and args.no_policy_config:
            raise VizPolicyError("--policy-config and --no-policy-config are mutually exclusive")
        if args.policy_config is not None and not args.policy_config.strip():
            raise VizPolicyError("--policy-config must be a non-empty path")
        scrub_terms = _parse_cli_scrub_terms(args.scrub_term)

        policy_path = None if args.no_policy_config else discover_viz_policy_path(args.policy_config)
        if policy_path is None:
            if not args.allow_unconfigured:
                raise VizPolicyError(
                    "No viz policy config found (provide --policy-config, "
                    f"set {POLICY_CONFIG_ENV}, place XDG/home .config/{POLICY_CONFIG_RELATIVE_PATH}, "
                    "or pass --allow-unconfigured)"
                )
            base_policy = VizPolicy()
        else:
            base_policy = load_viz_policy(policy_path)

        summary = export_viz_html(
            args.kb_dir,
            args.output,
            label=args.label,
            policy=base_policy,
            refuse_kb_tokens=args.refuse_kb_token,
            exclude_tags=args.exclude_tag,
            exclude_tokens=args.exclude_token,
            scrub_terms=scrub_terms or None,
            scrub_home_paths=args.scrub_home_paths,
            include_transitive=not args.no_transitive,
            max_depth=args.max_depth,
            json_out=args.json_out,
        )
    except (RefusedKBError, VizPolicyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
