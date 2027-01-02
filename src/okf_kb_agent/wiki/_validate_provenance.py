"""Provenance rule checks (P1..P9) for OKF wiki validation."""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any

from .model import (
    BASIS_VALUES,
    KNOWN_SOURCE_KINDS,
    NEWS_SOURCE_KINDS,
    SourceEntry,
    WEB_SOURCE_KINDS,
    _ANY_HEADING_RE,
    _ARXIV_RESOURCE_RE,
    _DOI_RESOURCE_RE,
    _INLINE_CODE_RE,
    _ISO_DATE_STRICT_RE,
    _LINK_RE,
    _PATENT_RESOURCE_RE,
    _SCHEME_RE,
    coerce_source_entry,
    resolve_link,
)

__all__ = [
    "KNOWN_VALIDATION_RULES",
    "STRICT_PROVENANCE_RULES",
    "validate_provenance",
]

STRICT_PROVENANCE_RULES = frozenset({"P2", "P4", "P5", "E1", "P9"})
KNOWN_VALIDATION_RULES = frozenset({
    "P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8", "P9",
    "E1", "E2", "E3", "E4",
    "M1", "M2",
    "R1", "R2", "R3", "R4", "R5",
    "S1", "S2",
    "D1", "D2",
})

_UNVERIFIED_ALERT_START_RE = re.compile(
    r"^>\s*\[!NOTE\]\s*(?:一般知識（未検証）|General Knowledge \(Unverified\))\s*$",
    re.IGNORECASE,
)
_UNVERIFIED_HEADING_RE = re.compile(
    r"^(#{2,6})\s*(?:一般知識（未検証）|General Knowledge \(Unverified\))\s*$",
    re.IGNORECASE,
)
_UNVERIFIED_COL_RE = re.compile(
    r"(?:（一般知識・未検証）|\(unverified\))",
    re.IGNORECASE,
)

_PATENT_NUM_RE = re.compile(r"\b[A-Z]{2}\d+[A-Z0-9]*\b")
_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_VERSION_RE = re.compile(r"\bv\d+(?:\.\d+)*\b")
_UNIT_NUMBER_RE = re.compile(
    r"(?:\d+(?:\.\d+)?(?:\s*[–\-~〜]\s*\d+(?:\.\d+)?)?)\s*"
    r"(?:"
    r"W/(?:m[·*]?K)|W/m[·*]?K|ppm/K|J/(?:g[·*]?K)|J/g[·*]?K|g/cm[3³]|"
    r"MPa[·*]?m(?:1/2|½)|ppm|ppb|wt%|vol%|mol%|[%℃°C]|"
    r"GPa|MPa|kPa|mPa[·*]?s|Pa[·*]?s|Pa|kV|mV|V(?![A-Za-z])|"
    r"mA|kA|A(?![A-Za-z])|GHz|MHz|kHz|Hz|nm|µm|um|mm|cm|m(?![A-Za-z])|"
    r"kJ|J(?![A-Za-z])|mg|kg|g(?![A-Za-z])|[kK]?Ω[·*]?cm|[kK]?Ω|K(?![A-Za-z])"
    r")"
)


def _normalize_fail_on(fail_on: Iterable[str] | str | None) -> frozenset[str]:
    """Parse repeatable/comma-separated validation rule IDs and reject unknowns."""
    if fail_on is None:
        return frozenset()
    raw_items: Iterable[str] = [fail_on] if isinstance(fail_on, str) else fail_on
    normalized: set[str] = set()
    for item in raw_items:
        for part in str(item).split(","):
            rule = part.strip().upper()
            if rule:
                normalized.add(rule)
    unknown = normalized - KNOWN_VALIDATION_RULES
    if unknown:
        raise ValueError(
            f"unknown validation rule(s): {', '.join(sorted(unknown))} "
            f"(known: {', '.join(sorted(KNOWN_VALIDATION_RULES))})"
        )
    return frozenset(normalized)


def _coerce_source_entry(item: Any) -> SourceEntry | None:
    """Convert a legacy string or v0.3 mapping source into a :class:`SourceEntry`."""
    return coerce_source_entry(item, normalize_id=False)


def _p4_keys_for_source(item: Any, parsed_entry: SourceEntry | None) -> set[str]:
    """Collect body-matching identifiers for a legacy or v0.3 source item."""
    keys: set[str] = set()
    if isinstance(item, str):
        if parsed_entry and parsed_entry.id:
            keys.add(parsed_entry.id)
        return keys
    if isinstance(item, Mapping):
        entry_id = item.get("id")
        if isinstance(entry_id, str) and entry_id.strip():
            keys.add(entry_id.strip())
        resource = item.get("resource")
        if isinstance(resource, str) and resource.strip():
            res = resource.strip()
            keys.add(res)
            for pattern in (_ARXIV_RESOURCE_RE, _DOI_RESOURCE_RE, _PATENT_RESOURCE_RE):
                match = pattern.match(res)
                if match:
                    keys.add(match.group(1))
                    break
    return keys


def _parse_event_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip()
    if _is_valid_iso_date(cleaned):
        try:
            return date.fromisoformat(cleaned)
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(cleaned.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _extract_verification(meta: Mapping[str, Any]) -> tuple[bool, date | None]:
    """Return ``(has_verification, latest_verified_date)`` across v0.3 & legacy keys."""
    dates: list[date] = []
    verified_raw = meta.get("verified")
    has_verified_event = False
    if isinstance(verified_raw, Mapping):
        verified_items: list[Any] = [verified_raw]
    elif isinstance(verified_raw, list):
        verified_items = verified_raw
    else:
        verified_items = []
    for item in verified_items:
        if not isinstance(item, Mapping):
            continue
        by = item.get("by")
        parsed_at = _parse_event_date(item.get("at"))
        if isinstance(by, str) and by.strip() and parsed_at is not None:
            has_verified_event = True
            dates.append(parsed_at)

    x_verified_at = meta.get("x-okfkb-verified-at")
    verified_at = meta.get("verified_at")
    has_legacy_date = False
    for raw_date in (x_verified_at, verified_at):
        parsed_d = _parse_event_date(raw_date)
        if parsed_d is not None:
            has_legacy_date = True
            dates.append(parsed_d)

    has_verification = has_verified_event or has_legacy_date
    return has_verification, (max(dates) if dates else None)


def _is_stub(meta: dict[str, Any]) -> bool:
    """Return True for a real Markdown note tagged ``stub``.

    Distinct from derived-index virtual stub nodes (missing target files
    referenced by ``relations[].target``).
    """
    tags = meta.get("tags")
    if isinstance(tags, list):
        return any(str(tag).strip().casefold() == "stub" for tag in tags)
    return False


def _is_valid_iso_date(value: str) -> bool:
    if not isinstance(value, str) or not _ISO_DATE_STRICT_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _calc_body_offset(text: str) -> int:
    """Return line count of frontmatter header before body."""
    text = text.lstrip("\ufeff")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return 0
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            return idx + 1
    return 0


def _has_unit_number(text: str) -> bool:
    cleaned = _INLINE_CODE_RE.sub(" ", text)
    cleaned = _LINK_RE.sub(r" \1 ", cleaned)
    cleaned = _PATENT_NUM_RE.sub(" ", cleaned)
    cleaned = _DATE_RE.sub(" ", cleaned)
    cleaned = _VERSION_RE.sub(" ", cleaned)
    return bool(_UNIT_NUMBER_RE.search(cleaned))


def _has_source_backing(
    rel: str,
    text: str,
    external_nodes: set[str],
    source_ids: set[str],
) -> bool:
    for match in _LINK_RE.finditer(_INLINE_CODE_RE.sub("", text)):
        target = match.group(2).strip()
        if target.startswith("<") and target.endswith(">"):
            target = target[1:-1].strip()
        if not target or target.startswith("#"):
            continue
        if bool(_SCHEME_RE.match(target)) or target.startswith("//"):
            return True
        resolved = resolve_link(rel, target)
        if resolved and resolved in external_nodes:
            return True
    for sid in source_ids:
        if sid and sid in text:
            return True
    return False


def _check_p4_blocks(
    rel: str,
    body: str,
    external_nodes: set[str],
    source_ids: set[str],
    line_offset: int = 0,
) -> list[tuple[str, str]]:
    lines = body.splitlines()
    fenced_lines: set[int] = set()
    unverified_lines: set[int] = set()

    fence: str | None = None
    for idx, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        if fence:
            fenced_lines.add(idx)
            if stripped.startswith(fence):
                fence = None
            continue
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = stripped[:3]
            fenced_lines.add(idx)

    in_alert = False
    unverified_heading_level: int | None = None

    for idx, line in enumerate(lines, start=1):
        if idx in fenced_lines:
            continue
        stripped = line.strip()

        if in_alert:
            if stripped.startswith(">"):
                unverified_lines.add(idx)
                continue
            in_alert = False

        heading_m = _ANY_HEADING_RE.match(line)
        if heading_m:
            lvl = len(heading_m.group(1))
            if unverified_heading_level is not None and lvl <= unverified_heading_level:
                unverified_heading_level = None

        if _UNVERIFIED_ALERT_START_RE.match(stripped):
            in_alert = True
            unverified_lines.add(idx)
            continue

        if heading_m and _UNVERIFIED_HEADING_RE.match(stripped):
            unverified_heading_level = len(heading_m.group(1))
            unverified_lines.add(idx)
            continue

        if unverified_heading_level is not None:
            unverified_lines.add(idx)

    # Group non-fenced lines into blocks
    warnings: list[tuple[str, str]] = []
    current_block: list[tuple[int, str]] = []
    in_table = False

    def process_block(blk: list[tuple[int, str]], is_tbl: bool) -> None:
        if not blk:
            return
        if is_tbl and len(blk) >= 2:
            header_line = blk[0][1]
            divider_line = blk[1][1]
            if re.match(r"^\|?[\s:|-]+\|[\s:|-]*$", divider_line.strip()):
                raw_headers = [
                    c.strip()
                    for c in re.split(r"(?<!\\)\|", header_line.strip().lstrip("|").rstrip("|"))
                ]
                unverified_cols = {
                    i
                    for i, h in enumerate(raw_headers)
                    if _UNVERIFIED_COL_RE.search(h)
                }
                for line_no, row_text in blk[2:]:
                    if line_no in unverified_lines:
                        continue
                    cells = [
                        c.strip()
                        for c in re.split(r"(?<!\\)\|", row_text.strip().lstrip("|").rstrip("|"))
                    ]
                    has_num = False
                    for c_idx, cell in enumerate(cells):
                        if c_idx not in unverified_cols and _has_unit_number(cell):
                            has_num = True
                            break
                    if has_num:
                        if not _has_source_backing(rel, row_text, external_nodes, source_ids):
                            warnings.append(
                                ("P4", f"{rel}:{line_no + line_offset}: [P4] unverified numeric value in table row without source backing")
                            )
                return

        # Non-table block
        first_num_line: int | None = None
        for line_no, text in blk:
            if line_no in unverified_lines:
                continue
            if _has_unit_number(text):
                first_num_line = line_no
                break
        if first_num_line is not None:
            block_text = "\n".join(t for _, t in blk)
            if not _has_source_backing(rel, block_text, external_nodes, source_ids):
                warnings.append(
                    ("P4", f"{rel}:{first_num_line + line_offset}: [P4] numeric claim with units outside unverified marker lacks block-local source")
                )

    for idx, line in enumerate(lines, start=1):
        if idx in fenced_lines:
            if current_block:
                process_block(current_block, in_table)
                current_block = []
                in_table = False
            continue

        stripped = line.strip()
        is_heading = bool(_ANY_HEADING_RE.match(line))
        is_empty = not stripped
        line_is_table = bool(stripped.startswith("|") and ("|" in stripped[1:]))

        if is_empty or is_heading:
            if current_block:
                process_block(current_block, in_table)
                current_block = []
                in_table = False
            continue

        if line_is_table != in_table:
            if current_block:
                process_block(current_block, in_table)
                current_block = []
            in_table = line_is_table

        current_block.append((idx, line))

    if current_block:
        process_block(current_block, in_table)

    return warnings


def validate_provenance(
    parsed: dict[str, tuple[dict[str, Any], str, list[Any]]],
    *,
    today: date | None = None,
    stale_days: int | None = None,
) -> list[tuple[str, str]]:
    """Validate OKF provenance rules (P1..P9), returning (rule_id, message).

    P8 (volatile-source age check) is disabled unless the caller supplies
    ``stale_days`` (non-negative integer threshold in days).
    """
    if stale_days is not None and stale_days < 0:
        raise ValueError("stale_days must be >= 0")
    ref_today = today or date.today()
    warnings: list[tuple[str, str]] = []

    external_nodes = {
        rel
        for rel, entry in parsed.items()
        if entry[0].get("basis") == "external" and not _is_stub(entry[0])
    }

    for rel, entry in sorted(parsed.items()):
        meta = entry[0]
        body = entry[1]
        links = entry[2]
        body_offset = entry[3] if len(entry) > 3 else 0
        stub = _is_stub(meta)
        basis = meta.get("basis")
        raw_sources = meta.get("sources")
        valid_sources: list[SourceEntry] = []
        source_ids: set[str] = set()
        if isinstance(raw_sources, list):
            for s in raw_sources:
                coerced = _coerce_source_entry(s)
                if coerced is not None:
                    valid_sources.append(coerced)
                source_ids.update(_p4_keys_for_source(s, coerced))
        has_verification, verified_date = _extract_verification(meta)

        # P1
        if not stub and basis is None:
            warnings.append(("P1", f"{rel}: [P1] missing basis"))

        # P2
        if not stub and basis in ("external", "mixed") and not valid_sources:
            has_ext_link = any(
                link.resolved != rel and link.resolved in external_nodes
                for link in links
            )
            if not has_ext_link:
                warnings.append(
                    ("P2", f"{rel}: [P2] basis={basis} requires sources or a link to an external concept")
                )

        # P3
        if not stub and basis == "external" and not has_verification:
            warnings.append((
                "P3",
                f"{rel}: [P3] basis=external without verified (or fallback x-okfkb-verified-at)",
            ))

        # P4
        if not stub and basis in ("external", "mixed", None):
            if not (basis == "external" and valid_sources):
                warnings.extend(
                    _check_p4_blocks(
                        rel, body, external_nodes, source_ids, line_offset=body_offset
                    )
                )

        # P5
        if basis == "external":
            has_unverified = False
            fence = None
            for line in body.splitlines():
                stripped = line.strip()
                if fence:
                    if stripped.startswith(fence):
                        fence = None
                    continue
                if stripped.startswith("```") or stripped.startswith("~~~"):
                    fence = stripped[:3]
                    continue
                if _UNVERIFIED_ALERT_START_RE.match(stripped) or _UNVERIFIED_HEADING_RE.match(stripped):
                    has_unverified = True
                    break
            if has_unverified:
                warnings.append(
                    ("P5", f"{rel}: [P5] basis=external cannot contain unverified knowledge markers")
                )

        # P6
        for entry in valid_sources:
            if entry.kind in WEB_SOURCE_KINDS and "retrieved" not in entry.attrs:
                warnings.append(
                    ("P6", f"{rel}: [P6] web source {entry.kind}:{entry.id} requires retrieved=YYYY-MM-DD")
                )

        # P7
        for entry in valid_sources:
            if entry.kind not in KNOWN_SOURCE_KINDS:
                warnings.append(
                    ("P7", f"{rel}: [P7] unknown source kind: {entry.kind}")
                )

        # P8 (opt-in: caller supplies stale_days threshold)
        if stale_days is not None and basis in ("external", "mixed") and valid_sources:
            if all(entry.kind in NEWS_SOURCE_KINDS for entry in valid_sources):
                dates: list[date] = []
                for entry in valid_sources:
                    d_val = entry.attrs.get("issued") or entry.attrs.get("retrieved")
                    if d_val and _is_valid_iso_date(d_val):
                        try:
                            dates.append(date.fromisoformat(d_val))
                        except ValueError:
                            pass
                if dates:
                    latest_source_date = max(dates)
                    if (ref_today - latest_source_date).days >= stale_days:
                        if verified_date is None or (ref_today - verified_date).days >= stale_days:
                            warnings.append(
                                ("P8", f"{rel}: [P8] volatile sources ({latest_source_date.isoformat()}) are >= {stale_days} days old as of {ref_today.isoformat()}")
                            )

        # P9
        if not stub and isinstance(basis, str) and basis not in BASIS_VALUES:
            warnings.append(("P9", f"{rel}: [P9] unknown basis: {basis}"))

    return warnings
