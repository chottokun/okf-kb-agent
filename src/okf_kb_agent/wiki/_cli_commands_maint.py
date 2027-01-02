"""Phase 4 maintenance CLI handlers (``suppress``, ``correct``, ``maint-report``)."""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .correction import (
    CorrectionError,
    apply_correction,
    list_correction_records,
    load_correction_spec,
    render_correction_text,
)
from .maintenance import (
    build_maintenance_report,
    find_candidate_evidence,
    render_maintenance_report_text,
)
from .suppression import DEFAULT_TTL_DAYS, SuppressionStore

__all__ = ["MAINT_HANDLERS"]


def _cmd_suppress(args: argparse.Namespace) -> int:
    action = getattr(args, "suppress_command", None)
    if action == "list":
        return _cmd_suppress_list(args)
    if action == "add":
        return _cmd_suppress_add(args)
    if action == "remove":
        return _cmd_suppress_remove(args)
    if action == "prune":
        return _cmd_suppress_prune(args)
    print(f"error: unknown suppress action: {action!r}", file=sys.stderr)
    return 2


def _cmd_suppress_list(args: argparse.Namespace) -> int:
    store = SuppressionStore(args.dir, maint_db=args.maint_db)
    entries = store.list(kind=args.kind, status=args.status)
    payload = [e.as_dict() for e in entries]
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif not payload:
        print("no suppressions")
    else:
        for item in payload:
            exp = item["expires_at"] or item["ttl_mode"]
            print(
                f"{item['candidate_key']} [{item['ttl_mode']}, "
                f"reject_count={item['reject_count']}, expires={exp}] "
                f"— {item['reason']}"
            )
    return 0


def _resolve_ttl_and_rules(
    args: argparse.Namespace,
) -> tuple[str, int | None, dict[str, Any] | None]:
    reeval_rules: dict[str, Any] = {}
    if getattr(args, "reeval_min_usage", None) is not None:
        reeval_rules["min_usage_count"] = int(args.reeval_min_usage)
    if getattr(args, "reeval_on_rules_change", False):
        reeval_rules["on_rules_change"] = True

    if getattr(args, "permanent", False):
        return ("permanent", None, reeval_rules or None)
    if getattr(args, "ttl_days", None) is not None:
        return ("ttl", int(args.ttl_days), reeval_rules or None)
    if reeval_rules:
        return ("conditional", None, reeval_rules)
    return ("ttl", DEFAULT_TTL_DAYS, None)


def _cmd_suppress_add(args: argparse.Namespace) -> int:
    wiki_dir = Path(args.dir)
    if not wiki_dir.is_dir():
        print(f"error: wiki root directory not found: {args.dir}", file=sys.stderr)
        return 2

    if args.evidence_hash is not None:
        ev_hash = args.evidence_hash.strip()
        if not ev_hash:
            print("error: --evidence-hash must not be empty", file=sys.stderr)
            return 2
        ev_json = "{}"
    else:
        found = find_candidate_evidence(
            wiki_dir,
            args.candidate_key,
            db_path=getattr(args, "db", None),
            auto_sync=True,
        )
        if found is None:
            print(
                f"error: candidate_key not found in current report: "
                f"{args.candidate_key!r} (pass --evidence-hash to suppress explicitly)",
                file=sys.stderr,
            )
            return 2
        ev_hash = found["evidence_hash"]
        ev_json = found["evidence_json"]

    ttl_mode, ttl_days, reeval_rules = _resolve_ttl_and_rules(args)
    store = SuppressionStore(wiki_dir, maint_db=args.maint_db)
    entry = store.add(
        args.candidate_key,
        args.kind,
        reason=args.reason,
        evidence_hash=ev_hash,
        evidence_json=ev_json,
        ttl_mode=ttl_mode,
        ttl_days=ttl_days,
        reeval_rules=reeval_rules,
        reeval_note=getattr(args, "reeval_note", None),
        actor=getattr(args, "actor", "operator") or "operator",
    )
    if args.json:
        print(json.dumps(entry.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(
            f"suppressed: {entry.candidate_key} "
            f"[{entry.ttl_mode}, reject_count={entry.reject_count}]"
        )
    return 0


def _cmd_suppress_remove(args: argparse.Namespace) -> int:
    store = SuppressionStore(args.dir, maint_db=args.maint_db)
    removed = store.remove(args.candidate_key)
    if args.json:
        print(
            json.dumps(
                {"candidate_key": args.candidate_key, "removed": removed},
                ensure_ascii=False,
                indent=2,
            )
        )
    elif removed:
        print(f"removed: {args.candidate_key}")
    else:
        print(f"not found: {args.candidate_key}", file=sys.stderr)
    return 0 if removed else 1


def _cmd_suppress_prune(args: argparse.Namespace) -> int:
    store = SuppressionStore(args.dir, maint_db=args.maint_db)
    apply_changes = bool(getattr(args, "apply", False))
    expired = store.prune(apply=apply_changes)
    payload = {
        "applied": apply_changes,
        "count": len(expired),
        "entries": [e.as_dict() for e in expired],
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif not expired:
        print("no expired suppressions")
    else:
        verb = "pruned" if apply_changes else "would prune"
        print(f"{verb}: {len(expired)} suppression(s)")
        for item in expired:
            print(f"  - {item.candidate_key} (expired={item.expires_at})")
    return 0


def _cmd_maint_report(args: argparse.Namespace) -> int:
    wiki_dir = Path(args.dir)
    if not wiki_dir.is_dir():
        print(f"error: wiki root directory not found: {args.dir}", file=sys.stderr)
        return 2
    report = build_maintenance_report(
        wiki_dir,
        db_path=getattr(args, "db", None),
        maint_db=getattr(args, "maint_db", None),
        include_suppressed=bool(getattr(args, "include_suppressed", False)),
        correction_window_days=int(args.correction_window_days),
        promotion_threshold=int(args.promotion_threshold),
        limit_per_section=int(args.limit_per_section),
        auto_sync=True,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_maintenance_report_text(report))
    return 0


def _cmd_correct(args: argparse.Namespace) -> int:
    wiki_dir = Path(args.dir)
    if not wiki_dir.is_dir():
        print(f"error: wiki root directory not found: {args.dir}", file=sys.stderr)
        return 2

    if getattr(args, "history", False):
        records = list_correction_records(
            wiki_dir,
            limit=int(args.limit),
            status=getattr(args, "status", None),
            maint_db=getattr(args, "maint_db", None),
        )
        if args.json:
            print(json.dumps(records, ensure_ascii=False, indent=2))
        elif not records:
            print("no correction records")
        else:
            for rec in records:
                targets = ", ".join(rec["target_files"])
                print(
                    f"{rec['record_id']} [{rec['status']}] "
                    f"{rec['created_at']} {targets} — {rec['reason']}"
                )
        return 0

    reason = getattr(args, "reason", None)
    if not reason or not str(reason).strip():
        print("error: --reason is required unless --history is specified", file=sys.stderr)
        return 2

    spec_path = getattr(args, "spec", None)
    note_path = getattr(args, "note_path", None)
    if spec_path:
        if note_path is not None:
            print("error: do not combine note_path with --spec", file=sys.stderr)
            return 2
        if any(
            getattr(args, opt, None) is not None
            for opt in ("old", "old_file", "new", "new_file")
        ):
            print(
                "error: do not combine --old/--old-file/--new/--new-file with --spec",
                file=sys.stderr,
            )
            return 2
        edits = load_correction_spec(spec_path)
    else:
        if not note_path:
            print("error: provide note_path or --spec", file=sys.stderr)
            return 2
        if args.old_file is not None:
            old_text = Path(args.old_file).read_text(encoding="utf-8")
        elif args.old is not None:
            old_text = args.old
        else:
            print("error: provide --old or --old-file", file=sys.stderr)
            return 2
        if args.new_file is not None:
            new_text = Path(args.new_file).read_text(encoding="utf-8")
        elif args.new is not None:
            new_text = args.new
        else:
            print("error: provide --new or --new-file", file=sys.stderr)
            return 2
        edits = [{"note": note_path, "old": old_text, "new": new_text}]

    try:
        result = apply_correction(
            wiki_dir,
            edits,
            reason=reason,
            dry_run=bool(getattr(args, "dry_run", False)),
            force_high_impact=bool(getattr(args, "force_high_impact", False)),
            strict_provenance=bool(getattr(args, "strict_provenance", False)),
            check_evidence=bool(getattr(args, "check_evidence", False)),
            evidence_dir=getattr(args, "evidence_dir", None),
            no_rebuild_db=bool(getattr(args, "no_rebuild_db", False)),
            db_path=getattr(args, "db", None),
            maint_db=getattr(args, "maint_db", None),
            commit=bool(getattr(args, "commit", False)),
            actor=getattr(args, "actor", "operator") or "operator",
            propagate_reaudit=bool(getattr(args, "propagate_reaudit", False)),
            reaudit_hops=int(getattr(args, "reaudit_hops", 1)),
        )
    except CorrectionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render_correction_text(result))

    if result["status"] in ("applied", "dry_run_ok"):
        return 0
    return 1


def _cmd_propagate_reaudit(args: argparse.Namespace) -> int:
    from .stamp import propagate_needs_reaudit

    result = propagate_needs_reaudit(
        args.dir,
        args.notes,
        reason=args.reason,
        at=args.at,
        hops=int(args.hops),
        dry_run=bool(args.dry_run),
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        verb = "would flag" if result["dry_run"] else "flagged"
        print(f"propagate-reaudit: {verb} {len(result['flagged'])} note(s), unchanged={len(result['unchanged'])}")
        for rel in result["flagged"]:
            print(f"  {verb}: {rel}")
    return 0


def _cmd_clear_reaudit(args: argparse.Namespace) -> int:
    from .stamp import clear_needs_reaudit

    result = clear_needs_reaudit(
        args.dir,
        args.notes,
        parent=args.parent,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"clear-reaudit: changed={len(result['changed'])} unchanged={len(result['unchanged'])}")
        for rel in result["changed"]:
            print(f"  cleared: {rel}")
    return 0


MAINT_HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    "suppress": _cmd_suppress,
    "correct": _cmd_correct,
    "maint-report": _cmd_maint_report,
    "propagate-reaudit": _cmd_propagate_reaudit,
    "clear-reaudit": _cmd_clear_reaudit,
}
