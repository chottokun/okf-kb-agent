"""Core wiki subcommand handlers for ``okf_kb_agent.wiki.cli``."""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ._cli_scaffold import discover_skills, initialize_wiki

__all__ = ["CORE_HANDLERS", "_backend_from_args"]

def _backend_from_args(args: argparse.Namespace, root: str | Path,
                       *, backend: str | None = None,
                       auto_sync: bool = True):
    from . import cli as _cli

    name = backend or args.backend
    if name == "qdrant":
        if not args.embedding_url:
            raise ValueError("--embedding-url is required for Qdrant")
        from .embeddings import HttpEmbedder
        embedder = HttpEmbedder(
            args.embedding_url,
            model=args.embedding_model,
            api_key=args.embedding_api_key,
            style=args.embedding_style,
        )
        base = _cli.get_backend(
            "qdrant", root, embedder=embedder, url=args.qdrant_url,
            collection=args.collection, api_key=args.qdrant_api_key,
            auto_sync=auto_sync)
    else:
        base = _cli.get_backend(name, root, db_path=getattr(args, "db", None))
    if getattr(args, "expand", False):
        from .synonyms import ExpandedSearchBackend, SynonymIndex

        path = (Path(args.synonyms) if getattr(args, "synonyms", None)
                else Path(root) / "synonyms.json")
        base = ExpandedSearchBackend(base, SynonymIndex.from_path(path))
    return base



def _cmd_init(args: argparse.Namespace) -> int:
    paths = initialize_wiki(Path(args.dir), skills_dir=args.skills_dir)
    if args.json:
        print(json.dumps({label: str(path)
                          for label, path in paths.items()},
                         ensure_ascii=False, indent=2))
    else:
        for label, path in paths.items():
            print(f"{label}: {path}")
    return 0



def _cmd_index(args: argparse.Namespace) -> int:
    from .index import stale_indexes, write_indexes

    stale = stale_indexes(args.dir, max_entries=args.max_entries)
    if args.check:
        if args.json:
            print(json.dumps({"ok": not stale, "stale": stale},
                             ensure_ascii=False, indent=2))
        else:
            for rel in stale:
                print(f"stale: {rel}")
        return 1 if stale else 0
    written = write_indexes(args.dir, max_entries=args.max_entries)
    if args.json:
        print(json.dumps({"ok": True, "written": written,
                          "count": len(written)},
                         ensure_ascii=False, indent=2))
    else:
        print(f"wrote {len(written)} index page(s)")
    return 0



def _cmd_validate(args: argparse.Namespace) -> int:
    from .validate import validate_wiki

    try:
        report = validate_wiki(
            args.dir,
            stale_days=args.stale_days,
            strict_provenance=args.strict_provenance,
            fail_on=args.fail_on,
            check_evidence=args.check_evidence,
            evidence_dir=args.evidence_dir,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"{'OK' if report.ok else 'FAILED'}: "
              f"{report.concept_count} concept(s)")
        if report.evidence:
            ev = report.evidence
            with_reason = ev.orphan_count - ev.unexplained_orphan_count
            print(
                f"EVIDENCE: {ev.referenced_count} referenced ({ev.missing_count} missing), "
                f"{ev.orphan_count} orphan(s) ({with_reason} with reason, {ev.unexplained_orphan_count} unexplained), "
                f"{ev.tombstone_count} tombstone(s)"
            )
            for o in ev.orphans:
                if o.get("orphan_reason"):
                    url_part = f" ({o['url']})" if o.get("url") else ""
                    print(f"ORPHAN: {o['key']}{url_part} — {o['orphan_reason']}")
        for warning in report.warnings:
            print(f"WARN: {warning}")
        for error in report.errors:
            print(f"ERROR: {error}")
    return 0 if report.ok else 1



def _cmd_search(args: argparse.Namespace) -> int:
    if getattr(args, "claims", False):
        from .sqlite_backend import SQLiteSearchBackend
        from .temporal_query import search_claims

        backend = SQLiteSearchBackend(args.dir, db_path=args.db, auto_sync=True)
        payload = search_claims(
            backend,
            args.query,
            limit=args.limit,
            as_of=getattr(args, "as_of", None),
            event_as_of=getattr(args, "event_as_of", None),
            event_from=getattr(args, "event_from", None),
            event_to=getattr(args, "event_to", None),
            strict_precision=getattr(args, "strict_precision", False),
            exclude_unknown_time=getattr(args, "exclude_unknown_time", False),
            include_admin=getattr(args, "include_admin", False),
        )
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            hits = payload["hits"]
            unknown = payload["unknown_event_time"]
            if not hits and not unknown:
                print("no matches")
                return 0
            for hit in hits:
                ev = hit["event_at"] or "unknown"
                print(
                    f"[{hit['event_time_match']}] {hit['note_path']} "
                    f"(recorded={hit['recorded_at']}, event={ev}, "
                    f"reason={hit['replace_reason']})"
                )
                if hit["snippet"]:
                    print(f"        {hit['snippet']}")
            if unknown:
                print(f"-- unknown event time ({len(unknown)}) --")
                for hit in unknown:
                    print(
                        f"[unknown] {hit['note_path']} "
                        f"(recorded={hit['recorded_at']}, event=unknown)"
                    )
        return 0

    from .search import attach_link_counts

    backend = _backend_from_args(args, args.dir)
    doc_types = []
    if getattr(args, "type", None):
        for t_arg in args.type:
            for item in t_arg.split(","):
                item_clean = item.strip().casefold()
                if item_clean:
                    doc_types.append(item_clean)
    scopes = getattr(args, "scope", None)
    include_admin = getattr(args, "include_admin", False)

    search_kwargs: dict[str, Any] = {"limit": args.limit}
    if doc_types:
        search_kwargs["doc_type"] = doc_types
    if scopes:
        search_kwargs["scope"] = scopes
    if include_admin:
        search_kwargs["include_admin"] = include_admin

    try:
        hits = backend.search(args.query, **search_kwargs)
    except TypeError:
        hits = backend.search(args.query, limit=args.limit)
    if args.json:
        from .tooling import _attach_trust_tier

        hits = attach_link_counts(hits, args.dir)
        payload = _attach_trust_tier(
            Path(args.dir), [hit.as_dict() for hit in hits]
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif not hits:
        print("no matches")
    else:
        for hit in hits:
            print(f"{hit.score:6.2f}  {hit.node}  {hit.title}")
            if hit.snippet:
                print(f"        {hit.snippet}")
    return 0



def _cmd_traverse(args: argparse.Namespace) -> int:
    from .graph import build_graph

    graph = build_graph(args.dir)
    try:
        hits = graph.traverse(
            [args.seed], depth=args.depth, gamma=args.gamma,
            direction=args.direction, max_nodes=args.max_nodes,
            scopes=set(args.scope) if args.scope else None,
            query=args.query, min_relevance=args.min_relevance)
    except KeyError:
        print(f"error: seed not found: {args.seed}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([hit.as_dict() for hit in hits],
                         ensure_ascii=False, indent=2))
    else:
        for number, hit in enumerate(hits, start=1):
            title = graph.nodes[hit.node].title
            print(f"{number}. {hit.node} "
                  f"(score={hit.score:.3f}, depth={hit.depth}) — {title}")
    return 0



def _cmd_context(args: argparse.Namespace) -> int:
    from .context import ContextResolver

    resolver = ContextResolver(
        args.dir, damping_factor=args.gamma,
        token_limit=args.token_limit,
        min_relevance=args.min_relevance,
        backend=_backend_from_args(args, args.dir))
    if args.phases:
        phases = resolver.progressive(args.query, max_nodes=args.max_nodes)
        if args.json:
            print(json.dumps(phases, ensure_ascii=False, indent=2))
        else:
            for name in ("phase1", "phase2", "phase3"):
                phase = phases[name]
                print(f"== {name} "
                      f"({phase['tokens']}/{phase['token_limit']} tokens)"
                      f" ==")
                print(phase["text"])
        return 0

    bundle = resolver.resolve(
        args.query, max_nodes=args.max_nodes, depth=args.depth,
        token_limit=args.token_limit)
    if args.json:
        print(json.dumps(bundle.as_dict(), ensure_ascii=False, indent=2))
    else:
        if not bundle.nodes:
            print("no matches")
            return 0
        print(f"seeds: {', '.join(bundle.seeds)}")
        for number, node in enumerate(bundle.nodes, start=1):
            print(f"{number}. {node.node} "
                  f"(score={node.score:.3f}, depth={node.depth}) — "
                  f"{node.title}")
        if bundle.pruned:
            print(f"pruned by Gotchas: {', '.join(bundle.pruned)}")
        print()
        print(bundle.text)
        print(f"\n[{bundle.tokens}/{bundle.token_limit} tokens]")
    return 0



def _cmd_sqlite(args: argparse.Namespace) -> int:
    from .sqlite_backend import SQLiteSearchBackend

    backend = SQLiteSearchBackend(args.dir, db_path=args.db, auto_sync=False)
    summary = backend.sync(force=args.force)
    stats = backend.stats()
    if args.json:
        print(json.dumps({**summary, **stats},
                         ensure_ascii=False, indent=2))
    else:
        print(f"indexed: {summary['indexed']}  "
              f"unchanged: {summary['unchanged']}  "
              f"removed: {summary['removed']}")
        print(f"db: {stats['db']}  documents: {stats['documents']}  "
              f"edges: {stats['edges']}")
    return 0



def _cmd_qdrant(args: argparse.Namespace) -> int:
    backend = _backend_from_args(
        args, args.dir, backend="qdrant", auto_sync=False)
    summary = backend.sync(force=args.force)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"indexed: {summary['indexed']}  "
              f"unchanged: {summary['unchanged']}  "
              f"removed: {summary['removed']}  "
              f"points: {summary.get('points', 0)}  "
              f"dimensions: {summary['dimensions']}")
    return 0



def _cmd_sync_synonyms(args: argparse.Namespace) -> int:
    from .synonyms import sync_synonyms

    summary = sync_synonyms(
        args.dir,
        synonyms_path=args.synonyms,
        exclude_tags=args.exclude_tag,
        check=args.check,
    )
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif args.check:
        status = "stale" if summary["stale"] else "ok"
        print(f"{status}: {summary['path']} "
              f"(groups={summary['group_count']})")
    else:
        action = "synced" if summary["written"] else "unchanged"
        print(f"{action}: {summary['path']} "
              f"(groups={summary['group_count']}, "
              f"generated={summary['generated_count']}, "
              f"manual={summary['manual_count']})")
    return 0 if summary["ok"] else 1



def _cmd_eval_synonyms(args: argparse.Namespace) -> int:
    from .synonyms import SynonymIndex, evaluate_synonyms, load_eval_queries

    wiki = Path(args.dir)
    queries_path = (Path(args.queries) if args.queries
                    else wiki / "eval_queries.json")
    synonyms_path = (Path(args.synonyms) if args.synonyms
                     else wiki / "synonyms.json")
    queries = load_eval_queries(queries_path)
    index = SynonymIndex.from_path(synonyms_path)
    result = evaluate_synonyms(
        wiki, _backend_from_args(args, wiki), index,
        queries=queries, limit=args.limit,
        failure_threshold=args.threshold)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"queries: {result['total']}  failures: "
              f"{result['failures']}  rate: "
              f"{result['failure_rate']:.1%}  "
              f"(baseline {result['baseline_failure_rate']:.1%})")
        print(f"improved: {result['improved']}  regressed: "
              f"{result['regressed']}")
        print(f"recommended pattern: {result['recommended_pattern']} "
              f"({result['pattern_reason']})")
        for row in result["rows"]:
            status = "ok" if row["expanded_ok"] else "FAIL"
            print(f"- {row['id']}: {status}  {row['query']}")
    if args.check and result["failure_rate"] > args.threshold:
        return 1
    return 0



def _cmd_stats(args: argparse.Namespace) -> int:
    from .tooling import wiki_stats

    stats = wiki_stats(args.dir)
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print(f"concepts: {stats['concept_count']}  "
              f"links: {stats['links']}  "
              f"broken: {stats['broken_links']}  "
              f"pattern: {stats['pattern']}")
        for scope, count in stats["scopes"].items():
            print(f"  {scope}: {count}")
        basis = stats["basis"]
        print("basis: " + "  ".join(f"{k}={v}" for k, v in basis.items()))
    return 0



def _cmd_skills(args: argparse.Namespace) -> int:
    specs = discover_skills(Path(args.dir), args.skills_dir)
    missing = [
        spec["path"] for spec in specs
        if spec.get("error") or not spec.get("name")
        or not spec.get("description") or not spec.get("triggers")
    ]
    if args.json:
        print(json.dumps({
            "ok": not missing,
            "skills": specs,
            "missing": missing,
        }, ensure_ascii=False, indent=2))
    else:
        for spec in specs:
            print(f"- {spec['name']}: {spec['description']}")
            print(f"  triggers: {spec['triggers'] or '—'}")
            print(f"  location: {spec['path']}")
            if spec.get("error"):
                print(f"  ERROR: {spec['error']}")
        if not specs:
            print("no skills discovered")
        for path in missing:
            print(f"WARN: invalid or incomplete skill: {path}")
    return 1 if args.check and missing else 0



def _cmd_schema(args: argparse.Namespace) -> int:
    from .tooling import TOOL_SPECS

    print(json.dumps(TOOL_SPECS, ensure_ascii=False, indent=2))
    return 0



def _cmd_links(args: argparse.Namespace) -> int:
    from .graph import build_graph
    from .search import is_admin_file

    wiki = Path(args.dir)
    if not wiki.exists() or not wiki.is_dir():
        print(f"error: wiki root directory not found: {args.dir}", file=sys.stderr)
        return 1

    graph = build_graph(wiki)
    resolved_seeds: list[str] | None = None
    if args.seeds:
        resolved_seeds = []
        for seed in args.seeds:
            try:
                resolved = graph.resolve_seed(seed)
            except KeyError:
                print(f"error: seed concept not found: {seed}", file=sys.stderr)
                return 1
            if resolved not in resolved_seeds:
                resolved_seeds.append(resolved)

    exclude_nodes = (
        set()
        if args.include_admin
        else {rel for rel in graph.nodes if is_admin_file(rel)}
    )
    if resolved_seeds:
        exclude_nodes -= set(resolved_seeds)

    report = graph.diagnose_reachability(
        seeds=resolved_seeds,
        direction=args.direction,
        exclude_nodes=exclude_nodes,
    )
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(
            f"NODES: {report.node_count}, EDGES: {report.edge_count}, "
            f"COMPONENTS: {report.component_count}, BROKEN: {report.broken_link_count}"
        )
        print(
            f"ISOLATED: {report.isolated_count}, "
            f"ZERO_INBOUND: {report.zero_inbound_count}, "
            f"ZERO_OUTBOUND: {report.zero_outbound_count}"
        )
        for item in report.isolated:
            print(f"ISOLATED_NODE: {item['rel']} ({item['title']})")
        for item in report.zero_inbound:
            if not item.get("is_isolated"):
                print(f"ZERO_INBOUND: {item['rel']} (out={item['outbound_count']})")
        for item in report.zero_outbound:
            if not item.get("is_isolated"):
                print(f"ZERO_OUTBOUND: {item['rel']} (in={item['inbound_count']})")
        if report.component_count > 1:
            for idx, comp in enumerate(report.components, start=1):
                preview = ", ".join(comp["nodes"][:5])
                suffix = ", ..." if comp["size"] > 5 else ""
                print(f"COMPONENT[{idx}] size={comp['size']}: {preview}{suffix}")
        if report.seed_reachability:
            sr = report.seed_reachability
            seeds_str = ", ".join(sr["seeds"])
            print(
                f"SEED_REACHABILITY: {sr['reachable_count']} reachable, "
                f"{sr['unreachable_count']} unreachable from [{seeds_str}] "
                f"(direction={sr['direction']})"
            )
            for item in sr["unreachable"]:
                print(
                    f"UNREACHABLE: {item['rel']} "
                    f"(in={item['inbound_count']}, out={item['outbound_count']})"
                )
    return 0



def _cmd_neighbors(args: argparse.Namespace) -> int:
    from .graph import build_graph
    from .search import is_admin_file

    wiki = Path(args.dir)
    if not wiki.exists() or not wiki.is_dir():
        print(f"error: wiki root directory not found: {args.dir}", file=sys.stderr)
        return 1
    if args.hops < 1:
        print("error: --hops must be >= 1", file=sys.stderr)
        return 1
    if args.top_n < 1:
        print("error: --top-n must be >= 1", file=sys.stderr)
        return 1

    graph = build_graph(wiki)
    exclude_nodes = (
        set()
        if args.include_admin
        else {rel for rel in graph.nodes if is_admin_file(rel)}
    )
    payload = graph.neighbors(
        args.anchor,
        hops=args.hops,
        direction=args.direction,
        top_n=args.top_n,
        exclude_nodes=exclude_nodes,
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload["found"] else 1
    if not payload["found"]:
        print(f"error: {payload['error']}", file=sys.stderr)
        return 1

    anc = payload["anchor"]
    eff = payload["effective"]
    req = payload["requested"]
    trunc = payload["truncated_params"]
    trunc_note = ""
    if any(trunc.values()):
        trunc_note = f" (clamped from hops={req['hops']}, top_n={req['top_n']})"
    print(f"ANCHOR: {anc['id']} — {anc['title']}")
    print(
        f"PARAMS: hops={eff['hops']} direction={eff['direction']} "
        f"top_n={eff['top_n']} total_reached={payload['total_reached']}{trunc_note}"
    )
    for idx, item in enumerate(payload["neighbors"], 1):
        path_str = " -> ".join(item["path"])
        print(
            f"  {idx}. {item['id']} (hop={item['hop']}, "
            f"paths={item['shortest_paths']}) — {item['title']}"
        )
        print(f"     path: {path_str}")
        for ctx in item["link_contexts"]:
            print(
                f"     ctx[{ctx['step']}:{ctx['direction']}]: "
                f"[{ctx['heading']}] {ctx['context']}"
            )
    return 0



def _cmd_history(args: argparse.Namespace) -> int:
    from .sqlite_backend import SQLiteSearchBackend
    from .temporal_query import claim_history

    backend = SQLiteSearchBackend(args.dir, db_path=args.db, auto_sync=True)
    history = claim_history(backend, args.target)
    if args.json:
        print(json.dumps(history, ensure_ascii=False, indent=2))
    elif not history:
        print("no history")
    else:
        for item in history:
            closed = item["valid_to"] or "open"
            print(
                f"{item['claim_id']} [{item['replace_reason']}] "
                f"{item['valid_from']} -> {closed} "
                f"(event={item['event_at'] or 'unknown'})"
            )
            if item["snippet"]:
                print(f"        {item['snippet']}")
    return 0


def _cmd_stubs(args: argparse.Namespace) -> int:
    from .sqlite_backend import SQLiteSearchBackend

    backend = SQLiteSearchBackend(args.dir, db_path=args.db, auto_sync=True)
    stubs = backend.list_stubs(limit=args.limit)
    if args.json:
        print(json.dumps(stubs, ensure_ascii=False, indent=2))
    elif not stubs:
        print("no virtual stubs")
    else:
        for item in stubs:
            print(f"{item['node_key']} (in_degree={item['in_degree']})")
            for prov in item["provenance"]:
                print(f"        <- {prov['src_note']} [{prov['canonical_rel']}]")
    return 0


def _cmd_relations(args: argparse.Namespace) -> int:
    from .relations_engine import query_relations
    from .sqlite_backend import SQLiteSearchBackend

    backend = SQLiteSearchBackend(args.dir, db_path=args.db, auto_sync=True)
    payload = query_relations(
        backend,
        src=args.src,
        dst=args.dst,
        rel=args.rel,
        explicit_only=args.explicit_only,
        include_stubs=args.include_stubs,
        as_of=args.as_of,
        event_as_of=args.event_as_of,
        strict_precision=args.strict_precision,
        exclude_unknown_time=args.exclude_unknown_time,
        transitive=args.transitive,
        max_depth=args.max_depth,
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        rels = payload["relations"]
        unknown = payload["unknown_event_time"]
        if not rels and not unknown:
            print("no relations")
            return 0
        for item in rels:
            print(
                f"{item['src']} --{item['canonical_rel']}--> {item['dst']} "
                f"[{item['origin']}, hops={item['hop_count']}, "
                f"event={item['event_at'] or 'unknown'}]"
            )
        if unknown:
            print(f"-- unknown event time ({len(unknown)}) --")
            for item in unknown:
                print(
                    f"{item['src']} --{item['canonical_rel']}--> {item['dst']} "
                    f"[{item['origin']}, event=unknown]"
                )
    return 0


def _cmd_pulls(args: argparse.Namespace) -> int:
    from .relations_engine import concept_pulls
    from .sqlite_backend import SQLiteSearchBackend

    backend = SQLiteSearchBackend(args.dir, db_path=args.db, auto_sync=True)
    pulls = concept_pulls(
        backend,
        note=args.note,
        include_stubs=args.include_stubs,
    )
    if args.json:
        print(json.dumps(pulls, ensure_ascii=False, indent=2))
    elif not pulls:
        print("no pulls")
    else:
        for item in pulls:
            kind = "virtual_stub" if item["is_virtual_stub"] else "real"
            print(f"{item['target']} [{kind}] (pulled_by={item['pull_count']})")
            for p in item["pulled_by"]:
                print(f"        <- {p['src']} [{p['rel']}, {p['origin']}]")
    return 0


CORE_HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    "init": _cmd_init,
    "index": _cmd_index,
    "validate": _cmd_validate,
    "search": _cmd_search,
    "traverse": _cmd_traverse,
    "context": _cmd_context,
    "sqlite": _cmd_sqlite,
    "qdrant": _cmd_qdrant,
    "sync-synonyms": _cmd_sync_synonyms,
    "eval-synonyms": _cmd_eval_synonyms,
    "stats": _cmd_stats,
    "skills": _cmd_skills,
    "schema": _cmd_schema,
    "links": _cmd_links,
    "neighbors": _cmd_neighbors,
    "history": _cmd_history,
    "stubs": _cmd_stubs,
    "relations": _cmd_relations,
    "pulls": _cmd_pulls,
}
