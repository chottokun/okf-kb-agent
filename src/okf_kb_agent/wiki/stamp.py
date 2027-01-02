"""Deterministic provenance stamping helpers (OKF v0.3 U9)."""
from __future__ import annotations

import copy
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .frontmatter import parse_frontmatter
from .graph import build_graph
from .model import is_special, resolve_relation_target, write_concept

__all__ = [
    "StampReport",
    "clear_needs_reaudit",
    "propagate_needs_reaudit",
    "stamp_generated",
    "stamp_verified",
]


@dataclass
class StampReport:
    """Summary of a ``stamp-generated`` or ``stamp-verified`` run."""

    command: str
    root: str
    by: str
    at: str
    changed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "root": self.root,
            "by": self.by,
            "at": self.at,
            "changed": list(self.changed),
            "unchanged": list(self.unchanged),
        }

    def format_text(self) -> str:
        lines = [
            f"{self.command}: root={self.root} by={self.by} at={self.at} "
            f"changed={len(self.changed)} unchanged={len(self.unchanged)}"
        ]
        for rel in self.changed:
            lines.append(f"  changed: {rel}")
        for rel in self.unchanged:
            lines.append(f"  unchanged: {rel}")
        return "\n".join(lines)


def _resolve_at(at: str | None) -> str:
    if at is None:
        return datetime.now(timezone.utc).date().isoformat()
    value = at.strip()
    if not value:
        raise ValueError("--at must not be empty")
    try:
        date.fromisoformat(value)
        return value
    except ValueError:
        pass
    try:
        datetime.fromisoformat(value)
        return value
    except ValueError as exc:
        raise ValueError(f"invalid ISO date/timestamp for --at: {at!r}") from exc


def _resolve_by(by: str | None) -> str:
    if not isinstance(by, str) or not by.strip():
        raise ValueError("--by <actor> is required")
    return by.strip()


def _load_and_validate_targets(
    wiki_dir: str | Path,
    note_rels: Sequence[str],
) -> tuple[Path, list[tuple[str, Path, dict[str, Any], str]]]:
    wiki = Path(wiki_dir).resolve()
    if not wiki.exists() or not wiki.is_dir():
        raise FileNotFoundError(f"wiki root directory not found: {wiki_dir}")
    if not note_rels:
        raise ValueError("at least one note relative path is required")

    loaded: list[tuple[str, Path, dict[str, Any], str]] = []
    for raw_rel in note_rels:
        rel_path = Path(raw_rel)
        if rel_path.is_absolute():
            raise ValueError(f"note path must be relative to wiki root: {raw_rel}")
        target = (wiki / rel_path).resolve()
        try:
            rel = target.relative_to(wiki).as_posix()
        except ValueError as exc:
            raise ValueError(f"note path escapes wiki root: {raw_rel}") from exc
        if not target.is_file():
            raise FileNotFoundError(f"note not found: {raw_rel}")
        raw_text = target.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(raw_text)
        loaded.append((rel, target, meta, body))
    return wiki, loaded


def stamp_generated(
    wiki_dir: str | Path,
    note_rels: Sequence[str],
    *,
    by: str | None,
    at: str | None = None,
) -> StampReport:
    """Set ``generated: {by, at}`` on each named note, preserving other content."""
    actor = _resolve_by(by)
    stamp_at = _resolve_at(at)
    wiki, targets = _load_and_validate_targets(wiki_dir, note_rels)
    report = StampReport(
        command="stamp-generated",
        root=str(wiki),
        by=actor,
        at=stamp_at,
    )
    event = {"by": actor, "at": stamp_at}
    for rel, target, meta, body in targets:
        existing = meta.get("generated")
        if isinstance(existing, Mapping) and dict(existing) == event:
            report.unchanged.append(rel)
            continue
        new_meta = copy.deepcopy(meta)
        new_meta["generated"] = dict(event)
        write_concept(target, new_meta, body)
        report.changed.append(rel)
    return report


def stamp_verified(
    wiki_dir: str | Path,
    note_rels: Sequence[str],
    *,
    by: str | None,
    at: str | None = None,
) -> StampReport:
    """Append ``{by, at}`` to ``verified`` on each named note (idempotent)."""
    actor = _resolve_by(by)
    stamp_at = _resolve_at(at)
    wiki, targets = _load_and_validate_targets(wiki_dir, note_rels)
    report = StampReport(
        command="stamp-verified",
        root=str(wiki),
        by=actor,
        at=stamp_at,
    )
    event = {"by": actor, "at": stamp_at}
    for rel, target, meta, body in targets:
        existing_raw = meta.get("verified")
        events: list[dict[str, Any]] = []
        if isinstance(existing_raw, Mapping):
            events.append(dict(existing_raw))
        elif isinstance(existing_raw, list):
            for item in existing_raw:
                if isinstance(item, Mapping):
                    events.append(dict(item))
        if any(ev.get("by") == actor and ev.get("at") == stamp_at for ev in events):
            report.unchanged.append(rel)
            continue
        events.append(dict(event))
        new_meta = copy.deepcopy(meta)
        new_meta["verified"] = events
        write_concept(target, new_meta, body)
        report.changed.append(rel)
    return report


def _normalize_reaudit_list(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    if raw is True:
        return [{"parent": "", "reason": "flagged", "at": ""}]
    return []


def propagate_needs_reaudit(
    wiki_dir: str | Path,
    parent_rels: Sequence[str],
    *,
    reason: str,
    at: str | None = None,
    hops: int = 1,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Flag dependent child notes referencing ``parent_rels`` with ``x-okfkb-needs-reaudit``."""
    reason_clean = reason.strip() if isinstance(reason, str) else ""
    if not reason_clean:
        raise ValueError("--reason must not be empty")
    if isinstance(hops, bool) or not isinstance(hops, int) or not (1 <= hops <= 3):
        raise ValueError("hops must be an integer between 1 and 3")
    resolved_at = _resolve_at(at)
    wiki, loaded_parents = _load_and_validate_targets(wiki_dir, parent_rels)
    parent_set = {rel for rel, _, _, _ in loaded_parents}
    normalized_parents = sorted(parent_set)

    graph = build_graph(wiki)

    # Reverse adjacency from Markdown backlinks plus frontmatter relations[].target
    reverse_adj: dict[str, set[str]] = {rel: set() for rel in graph.nodes}
    stem_to_rels: dict[str, list[str]] = {}
    for rel in sorted(graph.nodes):
        stem_to_rels.setdefault(Path(rel).stem, []).append(rel)
        for src in graph.backlinks.get(rel, ()):
            if src in graph.nodes and not is_special(src):
                reverse_adj[rel].add(src)

    for src_rel, concept in sorted(graph.nodes.items()):
        if is_special(src_rel):
            continue
        for entry in concept.relations:
            raw_target = entry.get("target")
            if not isinstance(raw_target, str):
                continue
            resolved = resolve_relation_target(raw_target)
            if resolved is None:
                continue
            matched_targets: list[str] = []
            if resolved in graph.nodes:
                matched_targets.append(resolved)
            elif f"{resolved}.md" in graph.nodes:
                matched_targets.append(f"{resolved}.md")
            else:
                stem = Path(resolved).stem
                matched_targets.extend(stem_to_rels.get(stem, ()))
            for dst_rel in matched_targets:
                reverse_adj.setdefault(dst_rel, set()).add(src_rel)

    # Deterministic BFS over reverse edges up to `hops`
    direct_parent_of: dict[str, str] = {}
    visited: set[str] = set(parent_set)
    queue: deque[tuple[str, int]] = deque((rel, 0) for rel in normalized_parents)
    while queue:
        current, depth = queue.popleft()
        if depth >= hops:
            continue
        for child in sorted(reverse_adj.get(current, ())):
            if child in visited or child in parent_set or is_special(child):
                continue
            visited.add(child)
            direct_parent_of[child] = current
            queue.append((child, depth + 1))

    flagged: list[str] = []
    unchanged: list[str] = []
    for child_rel in sorted(direct_parent_of):
        child_path = wiki / child_rel
        raw_text = child_path.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(raw_text)
        records = _normalize_reaudit_list(meta.get("x-okfkb-needs-reaudit"))
        direct_parent = direct_parent_of[child_rel]
        if any(
            rec.get("parent") == direct_parent and rec.get("reason") == reason_clean
            for rec in records
        ):
            unchanged.append(child_rel)
            continue
        records.append({
            "parent": direct_parent,
            "reason": reason_clean,
            "at": resolved_at,
        })
        if not dry_run:
            new_meta = copy.deepcopy(meta)
            new_meta["x-okfkb-needs-reaudit"] = records
            write_concept(child_path, new_meta, body)
        flagged.append(child_rel)

    return {
        "parents": normalized_parents,
        "flagged": flagged,
        "unchanged": unchanged,
        "hops": hops,
        "dry_run": dry_run,
        "at": resolved_at,
    }


def clear_needs_reaudit(
    wiki_dir: str | Path,
    note_rels: Sequence[str],
    *,
    parent: str | None = None,
) -> dict[str, Any]:
    """Clear ``x-okfkb-needs-reaudit`` entries (all or filtered by ``parent``)."""
    wiki, targets = _load_and_validate_targets(wiki_dir, note_rels)
    parent_filter = parent.strip() if isinstance(parent, str) and parent.strip() else None
    changed: list[str] = []
    unchanged: list[str] = []
    for rel, target, meta, body in targets:
        if "x-okfkb-needs-reaudit" not in meta:
            unchanged.append(rel)
            continue
        new_meta = copy.deepcopy(meta)
        if parent_filter is None:
            del new_meta["x-okfkb-needs-reaudit"]
            write_concept(target, new_meta, body)
            changed.append(rel)
            continue
        existing = _normalize_reaudit_list(meta.get("x-okfkb-needs-reaudit"))
        remaining = [rec for rec in existing if rec.get("parent") != parent_filter]
        if len(remaining) == len(existing):
            unchanged.append(rel)
            continue
        if remaining:
            new_meta["x-okfkb-needs-reaudit"] = remaining
        else:
            del new_meta["x-okfkb-needs-reaudit"]
        write_concept(target, new_meta, body)
        changed.append(rel)

    return {
        "root": str(wiki),
        "changed": changed,
        "unchanged": unchanged,
        "parent": parent_filter,
    }
