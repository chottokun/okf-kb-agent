"""KB-bundled relation rule loader, single-parent inheritance, and R1-R5 diagnostics.

Reads ``<KB_ROOT>/okfkb-relations.yaml`` via the dependency-free
:func:`okf_kb_agent.wiki.frontmatter.parse_yaml_mapping`. When the file is
absent, returns an empty :class:`RelationRuleSet` so every relation behaves
as a flat, unregistered relation without errors.

Conflict and cycle diagnostics disable only the affected rules and their
descendants (fail-closed) without blocking reading of canonical notes or
unrelated rules.
"""
from __future__ import annotations

import hashlib
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .frontmatter import FrontmatterError, parse_yaml_mapping

__all__ = [
    "RELATIONS_FILENAME",
    "RULE_CODES",
    "EffectiveRule",
    "RelationRuleSet",
    "RuleDiagnostic",
    "load_relation_rules",
]

RELATIONS_FILENAME = "okfkb-relations.yaml"
RULE_CODES = frozenset({"R1", "R2", "R3", "R4", "R5"})


@dataclass(frozen=True)
class RuleDiagnostic:
    """One diagnostic emitted while loading or resolving relation rules."""

    code: str
    severity: str  # "error" | "warning"
    rel: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "rel": self.rel,
            "message": self.message,
        }


@dataclass(frozen=True)
class EffectiveRule:
    """Inheritance-resolved rule for one relation name."""

    rel: str
    canonical_rel: str
    parent: str | None = None
    inverse: str | None = None
    transitive: bool = False
    symmetric: bool = False
    aliases: tuple[str, ...] = ()
    disabled: bool = False
    disable_reason: str | None = None
    description: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "rel": self.rel,
            "canonical_rel": self.canonical_rel,
            "parent": self.parent,
            "inverse": self.inverse,
            "transitive": self.transitive,
            "symmetric": self.symmetric,
            "aliases": list(self.aliases),
            "disabled": self.disabled,
            "disable_reason": self.disable_reason,
            "description": self.description,
        }


@dataclass
class RelationRuleSet:
    """Resolved relation rule snapshot for one KB root."""

    rules: dict[str, EffectiveRule] = field(default_factory=dict)
    alias_to_canonical: dict[str, str] = field(default_factory=dict)
    children: dict[str, list[str]] = field(default_factory=dict)
    diagnostics: list[RuleDiagnostic] = field(default_factory=list)
    rules_sha1: str = ""
    present: bool = False

    def canonicalize(self, rel: str) -> str:
        """Resolve an alias to its canonical relation name if active."""
        cleaned = rel.strip()
        return self.alias_to_canonical.get(cleaned, cleaned)

    def effective(self, rel: str) -> EffectiveRule | None:
        """Return the effective rule for ``rel`` (alias-resolved) or ``None``."""
        canonical = self.canonicalize(rel)
        return self.rules.get(canonical)

    def is_active(self, rel: str) -> bool:
        """Return True when ``rel`` has an enabled effective rule."""
        rule = self.effective(rel)
        return rule is not None and not rule.disabled

    def descendants(self, rel: str) -> list[str]:
        """Return sorted non-disabled descendant relation names (BFS, cycle-safe)."""
        canonical = self.canonicalize(rel)
        root_rule = self.rules.get(canonical)
        if root_rule is not None and root_rule.disabled:
            return []
        result: list[str] = []
        visited: set[str] = {canonical}
        queue: deque[str] = deque([canonical])
        while queue:
            current = queue.popleft()
            for child in sorted(self.children.get(current, ())):
                if child in visited:
                    continue
                visited.add(child)
                child_rule = self.rules.get(child)
                if child_rule is None or child_rule.disabled:
                    continue
                result.append(child)
                queue.append(child)
        return sorted(result)

    def errors(self) -> list[RuleDiagnostic]:
        return [d for d in self.diagnostics if d.severity == "error"]

    def warnings(self) -> list[RuleDiagnostic]:
        return [d for d in self.diagnostics if d.severity == "warning"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "present": self.present,
            "rules_sha1": self.rules_sha1,
            "rules": {k: v.as_dict() for k, v in sorted(self.rules.items())},
            "alias_to_canonical": dict(sorted(self.alias_to_canonical.items())),
            "diagnostics": [d.as_dict() for d in self.diagnostics],
        }


def _collect_raw_children(
    raw_parents: dict[str, str | None],
) -> dict[str, list[str]]:
    raw_children: dict[str, list[str]] = {}
    for rel, parent in raw_parents.items():
        if parent is not None and parent in raw_parents:
            raw_children.setdefault(parent, []).append(rel)
    for children in raw_children.values():
        children.sort()
    return raw_children


def _mark_disabled_with_descendants(
    seeds: set[str],
    reason: str,
    raw_children: dict[str, list[str]],
    disabled: dict[str, str],
) -> None:
    queue: deque[str] = deque(sorted(seeds))
    visited: set[str] = set()
    while queue:
        node = queue.popleft()
        if node in visited:
            continue
        visited.add(node)
        disabled.setdefault(node, reason)
        for child in raw_children.get(node, ()):
            if child not in visited:
                queue.append(child)


def load_relation_rules(root: str | Path) -> RelationRuleSet:
    """Load, validate (R1-R5), and resolve inheritance for ``okfkb-relations.yaml``.

    Never raises for missing file or semantic rule conflicts. Syntax/type errors
    record a diagnostic and return an empty/partial rule set cleanly.
    """
    rel_path = Path(root) / RELATIONS_FILENAME
    if not rel_path.exists():
        return RelationRuleSet()

    try:
        raw_bytes = rel_path.read_bytes()
        sha1 = hashlib.sha1(raw_bytes).hexdigest()
        data = parse_yaml_mapping(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, FrontmatterError) as exc:
        return RelationRuleSet(
            present=True,
            rules_sha1="",
            diagnostics=[
                RuleDiagnostic(
                    code="R1",
                    severity="error",
                    rel="",
                    message=f"{RELATIONS_FILENAME}: {exc}",
                )
            ],
        )

    diagnostics: list[RuleDiagnostic] = []
    relations_raw = data.get("relations")
    if not isinstance(relations_raw, Mapping):
        return RelationRuleSet(
            present=True,
            rules_sha1=sha1,
            diagnostics=[
                RuleDiagnostic(
                    code="R1",
                    severity="error",
                    rel="",
                    message=f"{RELATIONS_FILENAME}: relations must be a mapping",
                )
            ],
        )

    raw_defs: dict[str, Mapping[str, Any]] = {}
    raw_parents: dict[str, str | None] = {}
    raw_aliases: dict[str, list[str]] = {}
    raw_desc: dict[str, str] = {}

    for key, val in sorted(relations_raw.items()):
        if not isinstance(key, str) or not key.strip():
            continue
        rel_name = key.strip()
        if not isinstance(val, Mapping):
            continue
        raw_defs[rel_name] = val
        parent_val = val.get("parent")
        if isinstance(parent_val, str) and parent_val.strip():
            raw_parents[rel_name] = parent_val.strip()
        else:
            raw_parents[rel_name] = None
        aliases_val = val.get("aliases")
        if isinstance(aliases_val, list):
            raw_aliases[rel_name] = [
                a.strip()
                for a in aliases_val
                if isinstance(a, str) and a.strip()
            ]
        else:
            raw_aliases[rel_name] = []
        desc_val = val.get("description")
        raw_desc[rel_name] = desc_val if isinstance(desc_val, str) else ""

    raw_children = _collect_raw_children(raw_parents)
    disabled: dict[str, str] = {}

    # R1: undefined parent reference
    for rel_name, parent_name in sorted(raw_parents.items()):
        if parent_name is not None and parent_name not in raw_defs:
            msg = (
                f"{RELATIONS_FILENAME}: [R1] relations.{rel_name}.parent "
                f"references undefined relation {parent_name!r}"
            )
            diagnostics.append(
                RuleDiagnostic(code="R1", severity="error", rel=rel_name, message=msg)
            )
            _mark_disabled_with_descendants(
                {rel_name}, f"R1: undefined parent {parent_name}",
                raw_children, disabled,
            )

    # R2: parent cycles (3-color DFS: 0=white, 1=gray, 2=black)
    color: dict[str, int] = {r: 0 for r in raw_defs}
    cycle_nodes: set[str] = set()
    stack: list[str] = []

    def _dfs(node: str) -> None:
        color[node] = 1
        stack.append(node)
        parent = raw_parents.get(node)
        if parent is not None and parent in raw_defs:
            state = color[parent]
            if state == 1:
                idx = stack.index(parent)
                cycle_nodes.update(stack[idx:])
            elif state == 0:
                _dfs(parent)
        stack.pop()
        color[node] = 2

    for rel_name in sorted(raw_defs):
        if color[rel_name] == 0:
            _dfs(rel_name)

    if cycle_nodes:
        for node in sorted(cycle_nodes):
            msg = (
                f"{RELATIONS_FILENAME}: [R2] parent cycle detected involving "
                f"{node!r}"
            )
            diagnostics.append(
                RuleDiagnostic(code="R2", severity="error", rel=node, message=msg)
            )
        _mark_disabled_with_descendants(
            cycle_nodes, "R2: parent cycle", raw_children, disabled
        )

    # R3: symmetric: true with inverse pointing to another relation name
    for rel_name, rule in sorted(raw_defs.items()):
        sym = rule.get("symmetric") is True
        inv_raw = rule.get("inverse")
        inv = inv_raw.strip() if isinstance(inv_raw, str) and inv_raw.strip() else None
        if sym and inv is not None and inv != rel_name:
            msg = (
                f"{RELATIONS_FILENAME}: [R3] relations.{rel_name} is symmetric "
                f"but declares distinct inverse {inv!r}"
            )
            diagnostics.append(
                RuleDiagnostic(code="R3", severity="error", rel=rel_name, message=msg)
            )
            _mark_disabled_with_descendants(
                {rel_name}, f"R3: symmetric conflicts with inverse {inv}",
                raw_children, disabled,
            )

    # R4: inverse asymmetry conflict (A.inverse=B and defined B.inverse=C, C!=A)
    for rel_name, rule in sorted(raw_defs.items()):
        inv_raw = rule.get("inverse")
        inv = inv_raw.strip() if isinstance(inv_raw, str) and inv_raw.strip() else None
        if inv is None or inv == rel_name:
            continue
        if inv in raw_defs:
            inv_rule = raw_defs[inv]
            back_raw = inv_rule.get("inverse")
            back = (
                back_raw.strip()
                if isinstance(back_raw, str) and back_raw.strip()
                else None
            )
            if back is not None and back != rel_name:
                msg = (
                    f"{RELATIONS_FILENAME}: [R4] asymmetric inverse conflict: "
                    f"{rel_name}.inverse={inv!r} but {inv}.inverse={back!r}"
                )
                diagnostics.append(
                    RuleDiagnostic(
                        code="R4", severity="error", rel=rel_name, message=msg
                    )
                )
                _mark_disabled_with_descendants(
                    {rel_name, inv},
                    f"R4: inverse conflict ({rel_name}->{inv}->{back})",
                    raw_children,
                    disabled,
                )
        else:
            msg = (
                f"{RELATIONS_FILENAME}: [R4] relations.{rel_name}.inverse "
                f"references undefined relation {inv!r} "
                "(treated as implicit inverse)"
            )
            diagnostics.append(
                RuleDiagnostic(
                    code="R4", severity="warning", rel=rel_name, message=msg
                )
            )

    # R5: alias collisions (with another alias or an existing canonical relation)
    alias_owners: dict[str, list[str]] = {}
    for rel_name, aliases in sorted(raw_aliases.items()):
        if rel_name in disabled:
            continue
        for alias in aliases:
            alias_owners.setdefault(alias, []).append(rel_name)

    alias_to_canonical: dict[str, str] = {}
    for alias, owners in sorted(alias_owners.items()):
        if alias in raw_defs:
            msg = (
                f"{RELATIONS_FILENAME}: [R5] alias {alias!r} (declared on "
                f"{', '.join(owners)}) collides with canonical relation {alias!r}"
            )
            diagnostics.append(
                RuleDiagnostic(
                    code="R5", severity="error", rel=owners[0], message=msg
                )
            )
            continue
        unique_owners = sorted(set(owners))
        if len(unique_owners) > 1:
            msg = (
                f"{RELATIONS_FILENAME}: [R5] alias {alias!r} collides across "
                f"multiple relations: {', '.join(unique_owners)}"
            )
            diagnostics.append(
                RuleDiagnostic(
                    code="R5",
                    severity="error",
                    rel=unique_owners[0],
                    message=msg,
                )
            )
            continue
        alias_to_canonical[alias] = unique_owners[0]

    # Single-parent inheritance resolution via BFS from roots
    resolved_inv: dict[str, str | None] = {}
    resolved_trans: dict[str, bool] = {}
    resolved_sym: dict[str, bool] = {}

    roots = sorted(
        r for r, p in raw_parents.items()
        if p is None and r not in disabled
    )
    queue: deque[str] = deque(roots)
    visited: set[str] = set()
    while queue:
        node = queue.popleft()
        if node in visited or node in disabled:
            continue
        visited.add(node)
        rule = raw_defs[node]
        parent = raw_parents[node]
        if parent is not None and parent in visited:
            p_inv = resolved_inv[parent]
            p_trans = resolved_trans[parent]
            p_sym = resolved_sym[parent]
        else:
            p_inv = None
            p_trans = False
            p_sym = False

        if "inverse" in rule and rule["inverse"] is not None:
            inv_val = rule["inverse"]
            resolved_inv[node] = (
                inv_val.strip()
                if isinstance(inv_val, str) and inv_val.strip()
                else None
            )
        else:
            resolved_inv[node] = p_inv

        if "transitive" in rule and rule["transitive"] is not None:
            resolved_trans[node] = bool(rule["transitive"])
        else:
            resolved_trans[node] = p_trans

        if "symmetric" in rule and rule["symmetric"] is not None:
            resolved_sym[node] = bool(rule["symmetric"])
        else:
            resolved_sym[node] = p_sym

        for child in raw_children.get(node, ()):
            if child not in disabled and child not in visited:
                queue.append(child)

    effective_rules: dict[str, EffectiveRule] = {}
    active_children: dict[str, list[str]] = {}
    for rel_name in sorted(raw_defs):
        if rel_name in disabled:
            effective_rules[rel_name] = EffectiveRule(
                rel=rel_name,
                canonical_rel=rel_name,
                parent=raw_parents.get(rel_name),
                inverse=(
                    raw_defs[rel_name].get("inverse").strip()
                    if isinstance(raw_defs[rel_name].get("inverse"), str)
                    and raw_defs[rel_name].get("inverse").strip()
                    else None
                ),
                transitive=raw_defs[rel_name].get("transitive") is True,
                symmetric=raw_defs[rel_name].get("symmetric") is True,
                aliases=tuple(raw_aliases.get(rel_name, ())),
                disabled=True,
                disable_reason=disabled[rel_name],
                description=raw_desc.get(rel_name, ""),
            )
        else:
            parent = raw_parents.get(rel_name)
            effective_rules[rel_name] = EffectiveRule(
                rel=rel_name,
                canonical_rel=rel_name,
                parent=parent,
                inverse=resolved_inv.get(rel_name),
                transitive=resolved_trans.get(rel_name, False),
                symmetric=resolved_sym.get(rel_name, False),
                aliases=tuple(raw_aliases.get(rel_name, ())),
                disabled=False,
                disable_reason=None,
                description=raw_desc.get(rel_name, ""),
            )
            if parent is not None and parent not in disabled:
                active_children.setdefault(parent, []).append(rel_name)

    for children_list in active_children.values():
        children_list.sort()

    return RelationRuleSet(
        rules=effective_rules,
        alias_to_canonical=alias_to_canonical,
        children=active_children,
        diagnostics=diagnostics,
        rules_sha1=sha1,
        present=True,
    )
