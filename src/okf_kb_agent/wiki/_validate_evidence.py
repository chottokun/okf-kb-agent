"""Evidence snapshot integrity checks (E1..E4) for OKF wiki validation."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from okf_kb_agent._common import _safe_name
from ._validate_provenance import _coerce_source_entry
from .model import SourceEntry, _DOI_RESOURCE_RE

__all__ = [
    "EvidenceReport",
    "validate_evidence",
]


@dataclass
class EvidenceReport:
    evidence_dir: str
    referenced_count: int = 0
    missing_count: int = 0
    orphan_count: int = 0
    unexplained_orphan_count: int = 0
    tombstone_count: int = 0
    unverifiable_count: int = 0
    missing: list[dict[str, Any]] = field(default_factory=list)
    orphans: list[dict[str, Any]] = field(default_factory=list)
    tombstones: list[dict[str, Any]] = field(default_factory=list)
    unverifiable: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "evidence_dir": self.evidence_dir,
            "referenced_count": self.referenced_count,
            "missing_count": self.missing_count,
            "orphan_count": self.orphan_count,
            "unexplained_orphan_count": self.unexplained_orphan_count,
            "tombstone_count": self.tombstone_count,
            "unverifiable_count": self.unverifiable_count,
            "missing": list(self.missing),
            "orphans": list(self.orphans),
            "tombstones": list(self.tombstones),
            "unverifiable": list(self.unverifiable),
        }


def _check_evidence_sha256(
    *,
    rel: str,
    source: str,
    key: str,
    meta_json: dict[str, Any],
    meta_path: Path,
    body_paths: list[Path],
    label: str,
    meta_rel_path: str,
    warnings: list[tuple[str, str]],
    missing: list[dict[str, Any]],
) -> None:
    expected_sha = meta_json.get("sha256")
    if expected_sha is None or not str(expected_sha).strip():
        warnings.append((
            "E1",
            f"{rel}: [E1] missing sha256 in {label} metadata for {source} ({meta_rel_path})",
        ))
        missing.append({
            "rel": rel,
            "source": source,
            "key": key,
            "reason": "missing_sha256",
            "meta_path": str(meta_path),
        })
        return

    expected_str = str(expected_sha).strip()
    expected_hex = expected_str.removeprefix("sha256:")
    matched = False
    actual_val = None
    for b_path in body_paths:
        try:
            b_bytes = b_path.read_bytes()
            b_hex = hashlib.sha256(b_bytes).hexdigest()
        except Exception:
            continue
        if actual_val is None:
            actual_val = (
                f"sha256:{b_hex}"
                if expected_str.startswith("sha256:")
                else b_hex
            )
        if b_hex == expected_hex:
            matched = True
            break
    if not matched:
        warnings.append((
            "E1",
            f"{rel}: [E1] {label} sha256 mismatch for {source} (expected {expected_str}, got {actual_val})",
        ))
        missing.append({
            "rel": rel,
            "source": source,
            "key": key,
            "reason": "sha256_mismatch",
            "expected": expected_str,
            "actual": actual_val,
            "meta_path": str(meta_path),
        })


def validate_evidence(
    parsed: dict[str, tuple[dict[str, Any], str, list[Any], int]],
    evidence_dir: Path | str,
) -> tuple[EvidenceReport, list[tuple[str, str]]]:
    """Validate snapshot evidence files corresponding to URL sources in parsed notes."""
    from .verify import classify_target, snapshot_key_for_url

    evidence_path = Path(evidence_dir)
    if not evidence_path.exists() or not evidence_path.is_dir():
        raise FileNotFoundError(f"evidence directory does not exist: {evidence_path}")

    snapshots_dir = evidence_path / "snapshots"
    meta_files: dict[str, Path] = {}
    body_files: dict[str, list[Path]] = {}
    extracted_files: dict[str, Path] = {}

    if snapshots_dir.is_dir():
        for p in snapshots_dir.iterdir():
            if not p.is_file() or p.name.endswith(".tmp"):
                continue
            if p.name.endswith(".meta.json"):
                k = p.name[:-len(".meta.json")]
                meta_files[k] = p
            elif p.name.endswith(".extracted.txt"):
                k = p.name[:-len(".extracted.txt")]
                extracted_files[k] = p
            else:
                k = p.name.rsplit(".", 1)[0]
                body_files.setdefault(k, []).append(p)

    warnings: list[tuple[str, str]] = []
    missing: list[dict[str, Any]] = []
    unverifiable: list[dict[str, Any]] = []

    arxiv_dir = evidence_path / "arxiv"
    arxiv_meta_files: dict[str, Path] = {}
    arxiv_body_files: dict[str, list[Path]] = {}

    if arxiv_dir.is_dir():
        for p in arxiv_dir.iterdir():
            if not p.is_file() or p.name.endswith(".tmp"):
                continue
            if p.name.endswith(".meta.json"):
                k = p.name[:-len(".meta.json")]
                arxiv_meta_files[k] = p
            else:
                k = p.name.rsplit(".", 1)[0]
                arxiv_body_files.setdefault(k, []).append(p)

    # Map snapshot key -> list of (rel, entry)
    referenced_by: dict[str, list[tuple[str, SourceEntry]]] = {}

    for rel, entry_tuple in sorted(parsed.items()):
        meta = entry_tuple[0]
        raw_sources = meta.get("sources")
        if not isinstance(raw_sources, list):
            continue
        for s in raw_sources:
            src_entry = _coerce_source_entry(s)
            if src_entry is None:
                continue

            if src_entry.kind in ("ops-record", "local-file") or "snapshot" in src_entry.attrs:
                snapshot_attr = src_entry.attrs.get("snapshot")
                if snapshot_attr is None:
                    warnings.append((
                        "E1",
                        f"{rel}: [E1] missing snapshot attribute for {src_entry.kind}:{src_entry.id}",
                    ))
                    missing.append({
                        "rel": rel,
                        "source": f"{src_entry.kind}:{src_entry.id}",
                        "reason": "missing_snapshot_attr",
                    })
                    continue

                key = snapshot_attr.strip()
                if not key or "/" in key or "\\" in key or ".." in key:
                    warnings.append((
                        "E1",
                        f"{rel}: [E1] invalid snapshot key {key!r} for {src_entry.kind}:{src_entry.id}",
                    ))
                    missing.append({
                        "rel": rel,
                        "source": f"{src_entry.kind}:{src_entry.id}",
                        "key": key,
                        "reason": "invalid_snapshot_key",
                    })
                    continue

                referenced_by.setdefault(key, []).append((rel, src_entry))

                meta_path = meta_files.get(key)
                if meta_path is None:
                    warnings.append((
                        "E1",
                        f"{rel}: [E1] missing snapshot metadata for {src_entry.kind}:{src_entry.id} (expected snapshots/{key}.meta.json)",
                    ))
                    missing.append({
                        "rel": rel,
                        "source": f"{src_entry.kind}:{src_entry.id}",
                        "key": key,
                        "reason": "missing_metadata",
                        "expected_meta_path": str(snapshots_dir / f"{key}.meta.json"),
                    })
                    continue

                try:
                    meta_json = json.loads(meta_path.read_text("utf-8"))
                except Exception:
                    meta_json = {}

                deleted_at = meta_json.get("deleted_at")
                if deleted_at and str(deleted_at).strip():
                    warnings.append((
                        "E1",
                        f"{rel}: [E1] source {src_entry.kind}:{src_entry.id} references tombstoned snapshot (snapshots/{key}.meta.json, deleted_at={deleted_at})",
                    ))
                    missing.append({
                        "rel": rel,
                        "source": f"{src_entry.kind}:{src_entry.id}",
                        "key": key,
                        "reason": "tombstone_referenced",
                        "deleted_at": str(deleted_at).strip(),
                        "meta_path": str(meta_path),
                    })
                    continue

                if key not in body_files or not body_files[key]:
                    warnings.append((
                        "E1",
                        f"{rel}: [E1] missing snapshot body file for {src_entry.kind}:{src_entry.id} (expected snapshots/{key}.<ext>)",
                    ))
                    missing.append({
                        "rel": rel,
                        "source": f"{src_entry.kind}:{src_entry.id}",
                        "key": key,
                        "reason": "missing_body",
                        "expected_body_pattern": str(snapshots_dir / f"{key}.<ext>"),
                    })
                    continue

                _check_evidence_sha256(
                    rel=rel,
                    source=f"{src_entry.kind}:{src_entry.id}",
                    key=key,
                    meta_json=meta_json,
                    meta_path=meta_path,
                    body_paths=body_files[key],
                    label="snapshot",
                    meta_rel_path=f"snapshots/{key}.meta.json",
                    warnings=warnings,
                    missing=missing,
                )
                continue

            if src_entry.kind.startswith("patent-") and "snapshot" not in src_entry.attrs:
                continue
            if (
                src_entry.kind == "paper"
                and _DOI_RESOURCE_RE.match(src_entry.id)
                and "snapshot" not in src_entry.attrs
            ):
                continue
            try:
                classified = classify_target(src_entry.id, kind=src_entry.kind)
            except ValueError:
                continue
            if classified.identifier_type == "arxiv":
                stem = _safe_name(classified.raw_id)
                referenced_by.setdefault(f"arxiv:{stem}", []).append((rel, src_entry))
                src_str = f"{src_entry.kind}:{src_entry.id}"
                meta_path = arxiv_meta_files.get(stem)
                b_list = arxiv_body_files.get(stem, [])
                has_body = bool(b_list)
                has_meta = meta_path is not None

                if not has_body and not has_meta:
                    warnings.append((
                        "E1",
                        f"{rel}: [E1] missing arXiv metadata for {src_str} (expected arxiv/{stem}.meta.json)",
                    ))
                    missing.append({
                        "rel": rel,
                        "source": src_str,
                        "key": stem,
                        "reason": "missing_metadata",
                        "expected_meta_path": str(arxiv_dir / f"{stem}.meta.json"),
                    })
                elif not has_body and has_meta:
                    warnings.append((
                        "E1",
                        f"{rel}: [E1] missing arXiv body file for {src_str} (expected arxiv/{stem}.<ext>)",
                    ))
                    missing.append({
                        "rel": rel,
                        "source": src_str,
                        "key": stem,
                        "reason": "missing_body",
                        "expected_body_pattern": str(arxiv_dir / f"{stem}.<ext>"),
                    })
                elif has_body and not has_meta:
                    sorted_bodies = sorted(b_list)
                    warnings.append((
                        "E4",
                        f"{rel}: [E4] legacy arXiv evidence without metadata for {src_str} (expected arxiv/{stem}.meta.json)",
                    ))
                    unverifiable.append({
                        "rel": rel,
                        "source": src_str,
                        "key": stem,
                        "reason": "legacy_no_metadata",
                        "body_path": str(sorted_bodies[0]),
                    })
                else:
                    try:
                        meta_json = json.loads(meta_path.read_text("utf-8"))
                    except Exception:
                        meta_json = {}

                    deleted_at = meta_json.get("deleted_at")
                    if deleted_at and str(deleted_at).strip():
                        warnings.append((
                            "E1",
                            f"{rel}: [E1] source {src_str} references tombstoned arXiv evidence (arxiv/{stem}.meta.json, deleted_at={deleted_at})",
                        ))
                        missing.append({
                            "rel": rel,
                            "source": src_str,
                            "key": stem,
                            "reason": "tombstone_referenced",
                            "deleted_at": str(deleted_at).strip(),
                            "meta_path": str(meta_path),
                        })
                        continue

                    _check_evidence_sha256(
                        rel=rel,
                        source=src_str,
                        key=stem,
                        meta_json=meta_json,
                        meta_path=meta_path,
                        body_paths=b_list,
                        label="arXiv",
                        meta_rel_path=f"arxiv/{stem}.meta.json",
                        warnings=warnings,
                        missing=missing,
                    )
                continue
            elif classified.identifier_type != "url":
                continue
            key = snapshot_key_for_url(classified)
            referenced_by.setdefault(key, []).append((rel, src_entry))

            # E1 Checks
            meta_path = meta_files.get(key)
            if meta_path is None:
                warnings.append((
                    "E1",
                    f"{rel}: [E1] missing snapshot metadata for {src_entry.kind}:{src_entry.id} (expected snapshots/{key}.meta.json)",
                ))
                missing.append({
                    "rel": rel,
                    "source": f"{src_entry.kind}:{src_entry.id}",
                    "key": key,
                    "reason": "missing_metadata",
                    "expected_meta_path": str(snapshots_dir / f"{key}.meta.json"),
                })
            else:
                try:
                    meta_json = json.loads(meta_path.read_text("utf-8"))
                except Exception:
                    meta_json = {}
                deleted_at = meta_json.get("deleted_at")
                if deleted_at and str(deleted_at).strip():
                    warnings.append((
                        "E1",
                        f"{rel}: [E1] source {src_entry.kind}:{src_entry.id} references tombstoned snapshot (snapshots/{key}.meta.json, deleted_at={deleted_at})",
                    ))
                    missing.append({
                        "rel": rel,
                        "source": f"{src_entry.kind}:{src_entry.id}",
                        "key": key,
                        "reason": "tombstone_referenced",
                        "deleted_at": str(deleted_at).strip(),
                        "meta_path": str(meta_path),
                    })
                elif key not in body_files or not body_files[key]:
                    warnings.append((
                        "E1",
                        f"{rel}: [E1] missing snapshot body file for {src_entry.kind}:{src_entry.id} (expected snapshots/{key}.<ext>)",
                    ))
                    missing.append({
                        "rel": rel,
                        "source": f"{src_entry.kind}:{src_entry.id}",
                        "key": key,
                        "reason": "missing_body",
                        "expected_body_pattern": str(snapshots_dir / f"{key}.<ext>"),
                    })
                else:
                    _check_evidence_sha256(
                        rel=rel,
                        source=f"{src_entry.kind}:{src_entry.id}",
                        key=key,
                        meta_json=meta_json,
                        meta_path=meta_path,
                        body_paths=body_files[key],
                        label="snapshot",
                        meta_rel_path=f"snapshots/{key}.meta.json",
                        warnings=warnings,
                        missing=missing,
                    )

    # Orphans and tombstones (non-referenced snapshots)
    orphans: list[dict[str, Any]] = []
    tombstones: list[dict[str, Any]] = []

    for key, meta_path in sorted(meta_files.items()):
        if key in referenced_by:
            continue
        try:
            meta_json = json.loads(meta_path.read_text("utf-8"))
        except Exception:
            meta_json = {}

        url = meta_json.get("url") or meta_json.get("original_filename", "")
        deleted_at = meta_json.get("deleted_at")
        orphan_reason = meta_json.get("orphan_reason")
        retrieved_at = meta_json.get("retrieved_at")
        sha256 = meta_json.get("sha256")
        has_body = key in body_files and bool(body_files[key])

        if has_body:
            clean_reason = orphan_reason.strip() if isinstance(orphan_reason, str) and orphan_reason.strip() else None
            orphans.append({
                "key": key,
                "url": url,
                "retrieved_at": retrieved_at,
                "sha256": sha256,
                "orphan_reason": clean_reason,
                "meta_path": str(meta_path),
            })
            if clean_reason is None:
                warnings.append((
                    "E2",
                    f"snapshots/{key}.meta.json: [E2] orphan snapshot without orphan_reason ({url})",
                ))
        else:
            if deleted_at and str(deleted_at).strip():
                clean_reason = orphan_reason.strip() if isinstance(orphan_reason, str) and orphan_reason.strip() else None
                tombstones.append({
                    "key": key,
                    "url": url,
                    "deleted_at": str(deleted_at).strip(),
                    "orphan_reason": clean_reason,
                    "meta_path": str(meta_path),
                })
            else:
                warnings.append((
                    "E3",
                    f"snapshots/{key}.meta.json: [E3] orphan snapshot metadata without body file",
                ))

    # Stray files in snapshots_dir (E3)
    for key, b_list in sorted(body_files.items()):
        if key not in meta_files:
            for b_path in sorted(b_list):
                warnings.append((
                    "E3",
                    f"snapshots/{b_path.name}: [E3] snapshot file without metadata (.meta.json missing)",
                ))
    for key, ext_path in sorted(extracted_files.items()):
        if key not in meta_files:
            warnings.append((
                "E3",
                f"snapshots/{ext_path.name}: [E3] snapshot file without metadata (.meta.json missing)",
            ))

    unexplained_orphan_count = sum(1 for o in orphans if not o.get("orphan_reason"))

    report = EvidenceReport(
        evidence_dir=str(evidence_path),
        referenced_count=len(referenced_by),
        missing_count=len(missing),
        orphan_count=len(orphans),
        unexplained_orphan_count=unexplained_orphan_count,
        tombstone_count=len(tombstones),
        unverifiable_count=len(unverifiable),
        missing=missing,
        orphans=orphans,
        tombstones=tombstones,
        unverifiable=unverifiable,
    )
    return report, warnings
