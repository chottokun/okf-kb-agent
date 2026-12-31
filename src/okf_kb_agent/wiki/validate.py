"""Structural validation for an OKF wiki."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from ._validate_evidence import (
    EvidenceReport,
    _check_evidence_sha256,
    validate_evidence,
)
from ._validate_provenance import (
    KNOWN_VALIDATION_RULES,
    STRICT_PROVENANCE_RULES,
    _calc_body_offset,
    _coerce_source_entry,
    _normalize_fail_on,
    validate_provenance,
)
from .frontmatter import FrontmatterError, parse_frontmatter, parse_yaml_mapping
from .model import (
    SUPPORTED_OKF_VERSIONS,
    extract_links,
    find_wikilinks,
    is_special,
    validate_meta,
    validate_meta_warnings,
)

__all__ = [
    "EvidenceReport",
    "KNOWN_VALIDATION_RULES",
    "STRICT_PROVENANCE_RULES",
    "ValidationReport",
    "validate_evidence",
    "validate_provenance",
    "validate_relations_file",
    "validate_wiki",
]

RELATIONS_FILENAME = "okfkb-relations.yaml"


def validate_relations_file(root: str | Path) -> list[str]:
    """Validate optional ``<KB_ROOT>/okfkb-relations.yaml`` syntax and semantics.

    Checks structure (version, relation mappings, single-parent constraint,
    and field types) plus semantic rules R1-R5 (undefined parent, parent
    cycles, symmetric/inverse conflicts, asymmetric inverses, alias collisions).
    """
    rel_path = Path(root) / RELATIONS_FILENAME
    if not rel_path.exists():
        return []
    try:
        text = rel_path.read_text(encoding="utf-8")
        data = parse_yaml_mapping(text)
    except (OSError, FrontmatterError) as exc:
        return [f"{RELATIONS_FILENAME}: {exc}"]

    errors: list[str] = []
    version = data.get("version")
    if isinstance(version, bool) or version != 1 or not isinstance(version, int):
        errors.append(
            f"{RELATIONS_FILENAME}: version must be integer 1 (got {version!r})"
        )

    relations = data.get("relations")
    if not isinstance(relations, Mapping):
        errors.append(f"{RELATIONS_FILENAME}: relations must be a mapping")
        return errors

    for rel_name, rule in relations.items():
        if not isinstance(rel_name, str) or not rel_name.strip():
            errors.append(
                f"{RELATIONS_FILENAME}: relation key must be a non-empty string"
            )
            continue
        prefix = f"{RELATIONS_FILENAME}: relations.{rel_name}"
        if not isinstance(rule, Mapping):
            errors.append(f"{prefix} must be a mapping")
            continue
        if "parent" in rule and rule["parent"] is not None:
            parent_val = rule["parent"]
            if not isinstance(parent_val, str) or not parent_val.strip():
                errors.append(
                    f"{prefix}.parent must be a non-empty string "
                    "(single-parent tree only)"
                )
        if "inverse" in rule and rule["inverse"] is not None:
            inv_val = rule["inverse"]
            if not isinstance(inv_val, str) or not inv_val.strip():
                errors.append(f"{prefix}.inverse must be a non-empty string")
        if "transitive" in rule and rule["transitive"] is not None:
            if not isinstance(rule["transitive"], bool):
                errors.append(f"{prefix}.transitive must be a boolean")
        if "symmetric" in rule and rule["symmetric"] is not None:
            if not isinstance(rule["symmetric"], bool):
                errors.append(f"{prefix}.symmetric must be a boolean")
        if "description" in rule and rule["description"] is not None:
            if not isinstance(rule["description"], str):
                errors.append(f"{prefix}.description must be a string")
        if "aliases" in rule and rule["aliases"] is not None:
            aliases = rule["aliases"]
            if (
                not isinstance(aliases, list)
                or not all(isinstance(a, str) and a.strip() for a in aliases)
            ):
                errors.append(
                    f"{prefix}.aliases must be a list of non-empty strings"
                )
    if not errors:
        from .relations_rules import load_relation_rules

        ruleset = load_relation_rules(root)
        for diag in ruleset.errors():
            errors.append(diag.message)
    return errors


@dataclass
class ValidationReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    concept_count: int = 0
    evidence: EvidenceReport | None = None

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self) -> dict:
        d: dict[str, Any] = {
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "concept_count": self.concept_count,
        }
        if self.evidence is not None:
            d["evidence"] = self.evidence.as_dict()
        return d


def validate_wiki(
    root: str | Path,
    *,
    check_orphans: bool = True,
    today: date | None = None,
    stale_days: int | None = None,
    strict_provenance: bool = False,
    fail_on: Iterable[str] | str | None = None,
    check_evidence: bool = False,
    evidence_dir: str | Path | None = None,
) -> ValidationReport:
    if stale_days is not None and stale_days < 0:
        raise ValueError("stale_days must be >= 0")
    promoted_rules = set(_normalize_fail_on(fail_on))
    if strict_provenance:
        promoted_rules.update(STRICT_PROVENANCE_RULES)
    root = Path(root)
    report = ValidationReport()
    root_index = root / "index.md"
    if not root_index.exists():
        report.warnings.append(
            "missing index.md (run `okf index` to generate progressive indexes)"
        )
    else:
        index_text = root_index.read_text(encoding="utf-8")
        index_lines = index_text.lstrip("\ufeff").splitlines()
        if index_lines and index_lines[0].strip() == "---":
            try:
                index_meta, _ = parse_frontmatter(index_text)
            except FrontmatterError as exc:
                report.errors.append(f"index.md: {exc}")
            else:
                ver = index_meta.get("okf_version")
                if ver is None:
                    report.errors.append(
                        "index.md: missing required field: okf_version"
                    )
                elif not isinstance(ver, str) or ver not in SUPPORTED_OKF_VERSIONS:
                    report.errors.append(
                        f"index.md: unsupported okf_version {ver!r} "
                        f"(expected one of {SUPPORTED_OKF_VERSIONS})"
                    )

    parsed: dict[str, tuple[dict[str, Any], str, list[Any]]] = {}
    if not root.exists():
        report.errors.append(f"wiki root does not exist: {root}")
        return report

    report.errors.extend(validate_relations_file(root))
    from .relations_rules import load_relation_rules

    ruleset = load_relation_rules(root)
    for diag in ruleset.warnings():
        if diag.code in promoted_rules:
            report.errors.append(diag.message)
        else:
            report.warnings.append(diag.message)

    special_links: dict[str, list[Any]] = {}
    for path in sorted(root.rglob("*.md")):
        rel = path.relative_to(root).as_posix()
        if is_special(rel):
            # Index/special files are not concepts, but their links
            # must still resolve (a stale index entry is a broken
            # link even though the index itself is generated).
            text = path.read_text(encoding="utf-8")
            if text.lstrip("\ufeff").startswith("---"):
                try:
                    _, text = parse_frontmatter(text)
                except FrontmatterError:
                    pass
            special_links[rel] = extract_links(text, rel)
            continue
        raw_text = path.read_text(encoding="utf-8")
        try:
            meta, body = parse_frontmatter(raw_text)
        except FrontmatterError as exc:
            report.errors.append(f"{rel}: {exc}")
            continue
        body_offset = _calc_body_offset(raw_text)
        for message in validate_meta(meta):
            report.errors.append(f"{rel}: {message}")
        for rule_id, message in validate_meta_warnings(meta):
            full_msg = f"{rel}: {message}"
            if rule_id in promoted_rules:
                report.errors.append(full_msg)
            else:
                report.warnings.append(full_msg)
        for line, wikilink in find_wikilinks(body):
            report.warnings.append(
                f"{rel}:{line}: unsupported WikiLink syntax {wikilink}; "
                "use [text](relative/path.md)"
            )
        parsed[rel] = (meta, body, extract_links(body, rel), body_offset)
        report.concept_count += 1

    inbound = {rel: 0 for rel in parsed}
    outbound = {rel: 0 for rel in parsed}
    for rel, entry in parsed.items():
        links = entry[2]
        for link in links:
            if link.external:
                continue
            if link.resolved is None:
                report.errors.append(
                    f"{rel}: link escapes the wiki root: {link.target}"
                )
                continue
            if link.resolved == rel:
                continue
            if link.resolved not in parsed:
                if (root / link.resolved).is_file():
                    # Link to a special/index file: valid target,
                    # but not a concept-graph edge.
                    outbound[rel] += 1
                    continue
                report.errors.append(f"{rel}: broken link: {link.target}")
                continue
            outbound[rel] += 1
            inbound[link.resolved] += 1

    for rel in sorted(special_links):
        for link in special_links[rel]:
            if link.external:
                continue
            if link.resolved is None:
                report.errors.append(
                    f"{rel}: link escapes the wiki root: {link.target}"
                )
                continue
            if not (root / link.resolved).is_file():
                report.errors.append(f"{rel}: broken link: {link.target}")

    if check_orphans:
        for rel in sorted(parsed):
            if inbound[rel] == 0 and outbound[rel] == 0:
                report.warnings.append(f"orphan concept (no links): {rel}")

    # Pass 2: provenance checks
    prov_results = validate_provenance(parsed, today=today, stale_days=stale_days)
    for rule_id, message in prov_results:
        if rule_id in promoted_rules:
            report.errors.append(message)
        else:
            report.warnings.append(message)

    # Pass 3: evidence checks
    if check_evidence:
        if evidence_dir:
            ev_dir = Path(evidence_dir)
        elif (root / "evidence").is_dir():
            ev_dir = root / "evidence"
        else:
            from . import verify as _verify_mod

            ev_dir = _verify_mod.DEFAULT_CACHE_DIR
        ev_report, ev_warnings = validate_evidence(parsed, ev_dir)
        report.evidence = ev_report
        for rule_id, message in ev_warnings:
            if rule_id in promoted_rules:
                report.errors.append(message)
            else:
                report.warnings.append(message)

    return report
