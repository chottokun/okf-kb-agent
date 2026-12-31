"""Ingestion, verification, export, and stamping subcommand handlers for ``okf_kb_agent.wiki.cli``."""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path

__all__ = ["OPS_HANDLERS"]

def _cmd_evolve(args: argparse.Namespace) -> int:
    from .evolution import (
        analyse_flows,
        append_learned,
        apply_cluster,
        load_history,
        propose_cluster,
        render_skill,
    )

    if args.dry_run and args.apply:
        raise ValueError("--dry-run and --apply are mutually exclusive")
    if args.dry_run and args.propose:
        raise ValueError("--dry-run and --propose are mutually exclusive")
    if args.learn and not args.apply:
        raise ValueError("--learn requires --apply")
    if args.force and not (args.apply or args.propose):
        raise ValueError("--force requires --apply or --propose")
    wiki = Path(args.dir)
    history = (Path(args.history) if args.history
               else wiki / ".agents" / "flow_history.jsonl")
    if not history.exists():
        raise OSError(f"flow history not found: {history}")
    records = load_history(history)
    clusters = analyse_flows(
        records,
        min_support=args.min_support,
        ngram=args.ngram,
        max_clusters=args.max_clusters,
    )
    results = []
    written = []
    proposals = []
    for cluster in clusters:
        item = cluster.as_dict()
        item["path"] = str(
            wiki / ".agents" / "skills" / cluster.slug / "SKILL.md")
        item["draft"] = render_skill(cluster)
        if args.apply:
            result = apply_cluster(wiki, cluster, force=args.force)
            item.update(result)
            if result["written"]:
                written.append(result["path"])
        if args.propose:
            proposal = propose_cluster(wiki, cluster, force=args.force)
            item["proposal"] = proposal
            if proposal["written"]:
                proposals.append(proposal["path"])
        results.append(item)
    learned = None
    if args.learn:
        learned = append_learned(wiki, [
            f"- Flow distilled: {item['slug']} "
            f"(support {item['support']}, "
            f"success {item['success_rate']:.0%})"
            for item in results
        ])
    payload = {
        "history": str(history),
        "records": len(records),
        "clusters": results,
        "written": written,
        "proposals": proposals,
        "learned": learned,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"records: {len(records)}  clusters: {len(results)}  "
              f"written: {len(written)}  proposals: {len(proposals)}")
        for item in results:
            print(f"- {item['slug']}  support={item['support']}  "
                  f"success={item['success_rate']:.0%}  "
                  f"{item['path']}")
            for step in item["steps"]:
                print(f"    {step}")
        for path in written:
            print(f"wrote: {path}")
        for path in proposals:
            print(f"proposal: {path}")
        for item in results:
            proposal = item.get("proposal")
            if proposal and not proposal["written"]:
                print(f"proposal: {proposal['path']} "
                      f"(not written: {proposal['reason']})")
        if learned and not learned["written"]:
            print(f"learned: not written ({learned['reason']})")
    return 0



def _cmd_ingest_epo(args: argparse.Namespace) -> int:
    if bool(args.publication) == bool(args.query):
        print("error: pass either PUBLICATION or --query", file=sys.stderr)
        return 2
    from ..epo import EpsClient, OpsClient
    from .ingest import ingest_publication, ingest_query

    client = OpsClient(credentials_path=args.credentials,
                       cache_dir=args.cache_dir,
                       offline=args.offline)
    eps_client = (EpsClient(offline=args.offline)
                  if not args.no_claims else None)
    kwargs = {
        "include_family": not args.no_family,
        "include_claims": not args.no_claims,
        "create_stubs": not args.no_stubs,
        "eps_client": eps_client,
    }
    if args.query:
        summary = ingest_query(client, args.query, args.wiki,
                               max_results=args.max_results, **kwargs)
    else:
        summary = ingest_publication(client, args.publication,
                                     args.wiki, **kwargs)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        if "publications" in summary:
            print(f"ingested {summary['count']} publication(s)")
        else:
            print(f"ingested {summary['publication']} -> "
                  f"{summary['node']}")
        for warning in summary.get("warnings", []):
            print(f"WARN: {warning}")
    return 0



def _cmd_verify_source(args: argparse.Namespace) -> int:
    has_target = args.target is not None and str(args.target).strip() != ""
    has_file = args.file is not None and str(args.file).strip() != ""
    if has_target == has_file:
        print(
            "error: specify exactly one of <target> or --file <path>",
            file=sys.stderr,
        )
        return 2

    from . import cli as _cli

    if getattr(args, "orphan_reason", None) is not None:
        cache_dir = Path(args.cache_dir or _cli.DEFAULT_CACHE_DIR)
        meta_path = _cli.set_snapshot_orphan_reason(
            cache_dir,
            args.target or "",
            args.orphan_reason,
            file_path=args.file,
        )
        if args.json:
            meta_json = json.loads(meta_path.read_text("utf-8"))
            print(json.dumps(meta_json, indent=2, ensure_ascii=False))
        else:
            print(f"updated: {meta_path}")
            print(f"orphan_reason: {args.orphan_reason.strip()}")
        return 0

    verifier = _cli.SourceVerifier(
        cache_dir=args.cache_dir,
        offline=args.offline,
        refresh=args.refresh,
        mailto=args.mailto,
        sleep=args.sleep,
        no_rate_state=args.no_rate_state,
    )
    if has_file:
        res = verifier.verify_file(
            args.file,
            kind=args.kind,
            genre=args.genre,
            issued=args.issued,
            expect_title=args.expect_title,
            expect_author=args.expect_author,
            expect_year=args.expect_year,
            check_claim=args.check_claim,
        )
    else:
        res = verifier.verify(
            args.target,
            kind=args.kind,
            genre=args.genre,
            issued=args.issued,
            expect_title=args.expect_title,
            expect_author=args.expect_author,
            expect_year=args.expect_year,
            check_claim=args.check_claim,
            verify_landing=args.verify_landing,
        )
    if args.json:
        print(json.dumps(res.as_dict(), indent=2, ensure_ascii=False))
    else:
        print(f"status: {res.status}")
        print(f"identifier: {res.identifier} ({res.identifier_type})")
        if res.metadata.title:
            print(f"title: {res.metadata.title}")
        if res.metadata.publisher:
            print(f"publisher: {res.metadata.publisher}")
        if res.issued:
            print(f"issued: {res.issued}")
        if res.okf_source:
            print(f"source: {res.okf_source}")
        if res.warnings:
            for w in res.warnings:
                print(f"warning: {w}")
        if res.error:
            print(f"error: {res.error}")
    return 0 if res.ok else 1



def _cmd_candidate_check(args: argparse.Namespace) -> int:
    from .candidate import CandidateChecker

    wiki = Path(args.dir)
    if not wiki.exists():
        print(f"error: wiki root directory not found: {args.dir}", file=sys.stderr)
        return 1

    if args.proposal is not None:
        prop_path = Path(args.proposal)
        if not prop_path.exists():
            print(f"error: proposal file not found: {args.proposal}", file=sys.stderr)
            return 1

    if not args.proposal and not args.candidates:
        print("error: candidate slugs or --proposal required", file=sys.stderr)
        return 2

    checker = CandidateChecker(wiki)
    if args.proposal:
        result = checker.check_proposal(args.proposal)
    else:
        result = checker.check_candidates(args.candidates)

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        sc = result.scan_completeness
        inp = result.inputs_status
        print("=== Candidate Check Report ===")
        print(f"Wiki: {result.wiki_root}")
        print(
            f"Scanned: {sc.get('scanned_concept_files', 0)} concepts "
            f"({sc.get('scanned_concept_tags_total', 0)} tags: "
            f"{sc.get('scanned_fixed_vocabulary_tags', 0)} fixed vocabulary, "
            f"{sc.get('scanned_free_tags', 0)} free, "
            f"{sc.get('scanned_excluded_tags', 0)} excluded), "
            f"{sc.get('scanned_synonym_groups', 0)} synonym groups "
            f"({sc.get('scanned_synonym_groups_manual', 0)} manual, "
            f"{sc.get('scanned_synonym_groups_generated', 0)} generated)"
        )
        syn_st = "present" if inp.get("synonyms_json_present") else "missing"
        sv_st = "present" if inp.get("source_verify_cache_present") else "missing"
        print(f"Inputs: synonyms.json={syn_st}, source_verify={sv_st}")
        print()
        print("Candidates:")
        for i, cand in enumerate(result.candidates, start=1):
            role_label = (
                f" [{cand.established_or_niche}]"
                if cand.established_or_niche
                else ""
            )
            print(f"  {i}. **{cand.slug}**{role_label}")
            rel = cand.relations
            has_rel = bool(rel.name_occupied or rel.synonyms or rel.tag_on)
            if not has_rel:
                print("     - relations: none")
            else:
                if rel.name_occupied:
                    print(
                        f"     - name_occupied: matched '{rel.name_occupied['matched_name']}' "
                        f"in {rel.name_occupied['file']}"
                    )
                for s in rel.synonyms:
                    owner_str = f" (owner: {s['owner']})" if s.get("owner") else ""
                    print(
                        f"     - synonym ({s['kind']}): matched '{s['matched_term']}' "
                        f"in group {s['group']}{owner_str}"
                    )
                for t in rel.tag_on:
                    print(
                        f"     - tag_on: '{t['tag']}' on "
                        f"{t['file']} (provenance: {t['provenance']})"
                    )

            if cand.verbatim_check:
                vc = cand.verbatim_check
                if vc.get("parse_status") == "failed":
                    print(f"     - verbatim: parse-failed ({vc.get('snippet')})")
                elif not vc.get("claimed_emergence", True):
                    print("     - verbatim: taxonomy-gap (no emergence claimed)")
                elif vc.get("verbatim_found"):
                    print(
                        f"     - verbatim: match "
                        f"({vc.get('match_count')} hits in {vc.get('cited_target')}) {vc.get('snippet')}"
                    )
                else:
                    print(
                        f"     - verbatim: miss "
                        f"(term '{vc.get('quoted_term')}' in {vc.get('cited_target')}: {vc.get('snippet')})"
                    )
            print()

        sm = result.summary
        print(
            f"Summary: {sm.get('total_candidates', 0)} candidates "
            f"({sm.get('name_occupied_count', 0)} name occupied, "
            f"{sm.get('synonym_manual_count', 0)} synonym manual, "
            f"{sm.get('synonym_generated_count', 0)} synonym generated, "
            f"{sm.get('tag_relation_count', 0)} tag relations, "
            f"{sm.get('verbatim_miss_count', 0)} verbatim misses)"
        )
        print(
            "* Note: This tool returns neutral relations only; severity and weighting "
            "are caller decisions. Use --fail-on <kind> for automated assertions."
        )

    fail_kinds = set(args.fail_on or [])
    if fail_kinds:
        if "input-missing" in fail_kinds and (
            len(result.inputs_status.get("inputs_missing", [])) > 0
            or result.inputs_status.get("synonyms_json_parse_error") is not None
        ):
            return 1
        for cand in result.candidates:
            if "filename" in fail_kinds and cand.relations.name_occupied is not None:
                return 1
            if "synonym" in fail_kinds and len(cand.relations.synonyms) > 0:
                return 1
            if "synonym-manual" in fail_kinds and any(
                s.get("kind") == "manual" for s in cand.relations.synonyms
            ):
                return 1
            if "synonym-generated" in fail_kinds and any(
                s.get("kind") == "generated" for s in cand.relations.synonyms
            ):
                return 1
            if "tag" in fail_kinds and len(cand.relations.tag_on) > 0:
                return 1
            if "verbatim" in fail_kinds and (
                cand.verbatim_check is not None
                and cand.verbatim_check.get("verbatim_found") is False
            ):
                return 1
    return 0



def _parse_scrub_terms(raw_items: list[str] | None, *, allow_bare: bool = False) -> dict[str, str]:
    terms: dict[str, str] = {}
    for item in raw_items or []:
        if "=" in item:
            old, new = item.split("=", 1)
        elif allow_bare:
            old, new = item, ""
        else:
            raise ValueError(f"invalid --scrub-term {item!r}: expected OLD=NEW")
        if not old:
            raise ValueError(f"invalid --scrub-term {item!r}: OLD must be non-empty")
        terms[old] = new
    return terms


def _cmd_export(args: argparse.Namespace) -> int:
    from .export import export_bundle, write_export_bundle

    labels = args.label or []
    if len(labels) > len(args.dirs):
        print("error: more --label options than KB directories", file=sys.stderr)
        return 2
    kb_specs: list[tuple[Path, str | None]] = []
    for idx, d in enumerate(args.dirs):
        p = Path(d)
        if not p.exists() or not p.is_dir():
            print(f"error: KB directory not found: {d}", file=sys.stderr)
            return 1
        kb_specs.append((p, labels[idx] if idx < len(labels) else None))

    exclude_tags = tuple(args.exclude_tag or ())
    scrub_terms = _parse_scrub_terms(args.scrub_term)

    cache_dirs = [Path(c) for c in args.cache_dir] if args.cache_dir else None
    if args.out:
        bundle = write_export_bundle(
            args.out,
            kb_specs,
            cache_dirs=cache_dirs,
            format_version=args.format_version,
            scope=args.scope,
            exclude_tags=exclude_tags,
            scrub_terms=scrub_terms or None,
            scrub_home_paths=args.scrub_home_paths,
        )
        if args.json:
            summary = {
                "out": str(Path(args.out)),
                "format_version": bundle["format_version"],
                "export_scope": bundle["export_scope"],
                "kbs": [
                    {"id": kb["id"], "label": kb["label"], "stats": kb["stats"]}
                    for kb in bundle["kbs"]
                ],
                "warnings_count": len(bundle.get("warnings", [])),
                "warnings": bundle.get("warnings", []),
            }
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            for kb in bundle["kbs"]:
                print(f"{kb['id']}: {kb['stats']}")
            if bundle.get("warnings"):
                print(f"warnings: {len(bundle['warnings'])}")
            print(f"wrote: {args.out}")
    else:
        bundle = export_bundle(
            kb_specs,
            cache_dirs=cache_dirs,
            format_version=args.format_version,
            scope=args.scope,
            exclude_tags=exclude_tags,
            scrub_terms=scrub_terms or None,
            scrub_home_paths=args.scrub_home_paths,
        )
        print(json.dumps(bundle, ensure_ascii=False, indent=1, default=str))
    return 0


def _cmd_check_export(args: argparse.Namespace) -> int:
    from .export_filter import check_export_bundle

    scrub_terms = _parse_scrub_terms(args.scrub_term, allow_bare=True)
    exclude_tags = tuple(args.exclude_tag or ())

    bundle_path = Path(args.file)
    if not bundle_path.is_file():
        print(f"error: export file not found: {args.file}", file=sys.stderr)
        return 1
    try:
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: failed to read export JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(bundle, dict):
        if args.json:
            print(json.dumps({"ok": False, "error": "expected top-level JSON object", "leftovers": []}))
        else:
            print("error: expected top-level JSON object", file=sys.stderr)
        return 1

    leftovers = check_export_bundle(
        bundle,
        exclude_tags=exclude_tags,
        scrub_terms=scrub_terms or None,
        scrub_home_paths=args.scrub_home_paths,
    )
    if args.json:
        print(json.dumps({"ok": not leftovers, "leftovers": leftovers}, ensure_ascii=False))
        return 1 if leftovers else 0
    if leftovers:
        for item in leftovers:
            print(item)
        return 1
    print("OK")
    return 0



def _cmd_claims(args: argparse.Namespace) -> int:
    from .claims import extract_claims

    wiki = Path(args.dir)
    if not wiki.exists() or not wiki.is_dir():
        print(f"error: wiki root directory not found: {args.dir}", file=sys.stderr)
        return 1
    result = extract_claims(
        wiki,
        sample=args.sample,
        seed=args.seed,
        notes=args.note,
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0



def _cmd_convert_v03(args: argparse.Namespace) -> int:
    from .convert import convert_wiki_v03

    wiki = Path(args.dir)
    if not wiki.exists() or not wiki.is_dir():
        print(f"error: wiki root directory not found: {args.dir}", file=sys.stderr)
        return 1
    report = convert_wiki_v03(
        wiki,
        write=args.write,
        verified_map_path=args.verified_map,
        normalize_tags=args.normalize_tags,
    )
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.format_text())
    if args.check_lossless and report.lossless_errors:
        return 1
    return 0



def _cmd_stamp(args: argparse.Namespace) -> int:
    from .frontmatter import FrontmatterError
    from .stamp import stamp_generated, stamp_verified

    fn = stamp_generated if args.command == "stamp-generated" else stamp_verified
    try:
        report = fn(args.dir, args.notes, by=args.by, at=args.at)
    except (FrontmatterError, FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.format_text())
    return 0



OPS_HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    "evolve": _cmd_evolve,
    "ingest-epo": _cmd_ingest_epo,
    "verify-source": _cmd_verify_source,
    "candidate-check": _cmd_candidate_check,
    "export": _cmd_export,
    "check-export": _cmd_check_export,
    "claims": _cmd_claims,
    "convert-v03": _cmd_convert_v03,
    "stamp-generated": _cmd_stamp,
    "stamp-verified": _cmd_stamp,
}
