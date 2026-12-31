"""Stable JSON tool contracts shared by the CLI and MCP server.

The CLI remains the human-facing interface.  This module defines the small,
deterministic tool surface an LLM runtime may call, plus a single dispatcher so
the MCP server does not duplicate CLI logic.
"""
from __future__ import annotations

import copy
import os
from collections import Counter
from pathlib import Path
from typing import Any

from .._common import OkfError
from ._tooling_specs import TOOL_SPECS

__all__ = [
    "TOOL_SPECS",
    "ToolError",
    "dispatch_tool",
    "tool_specs",
    "wiki_stats",
]


class ToolError(OkfError, RuntimeError):
    """A caller-correctable tool error (bad argument, unknown seed, ...)."""


def tool_specs() -> list[dict[str, Any]]:
    """Return the declared tool contracts."""
    return copy.deepcopy(TOOL_SPECS)


def wiki_stats(root: str | Path) -> dict[str, Any]:
    """Compute the stats payload shared by ``okf stats`` and MCP."""
    from .graph import build_graph
    from .model import BASIS_VALUES, iter_concepts
    from .search import pattern_for

    parse_errors: list[tuple[str, str]] = []
    concepts = iter_concepts(root, errors=parse_errors)
    graph = build_graph(root)
    types = Counter(concept.type or "(none)" for concept in concepts)
    scopes = Counter(concept.scope for concept in concepts)
    basis_counts = {value: 0 for value in BASIS_VALUES}
    basis_counts["undeclared"] = 0
    for concept in concepts:
        if concept.basis in BASIS_VALUES:
            basis_counts[concept.basis] += 1
        else:
            basis_counts["undeclared"] += 1
    return {
        "concept_count": len(concepts),
        "types": dict(sorted(types.items())),
        "scopes": dict(sorted(scopes.items())),
        "basis": basis_counts,
        "links": sum(len(targets) for targets in graph.edges.values()),
        "broken_links": len(graph.broken),
        "skipped_files": len(parse_errors),
        "parse_errors": [{"rel": rel, "error": msg} for rel, msg in parse_errors],
        "pattern": pattern_for(len(concepts)),
    }


def dispatch_tool(name: str, arguments: dict[str, Any],
                  *, root: str | Path | None = None) -> Any:
    """Run one declared tool and return a JSON-serialisable result."""
    if not isinstance(arguments, dict):
        raise ToolError("arguments must be an object")
    known = {spec["name"] for spec in TOOL_SPECS}
    if name not in known:
        raise ToolError(f"unknown tool: {name}")
    root_path = _resolve_root(root)
    wiki = _resolve_wiki(arguments.get("wiki", "."), root_path)

    if name == "okf_search":
        from .search import attach_link_counts

        query = _required_string(arguments, "query")
        limit = _bounded_int(arguments, "limit", 10, 1, 100)
        doc_types = _string_filters(arguments, "type")
        scopes = _string_filters(arguments, "scope")
        include_admin = _boolean(arguments, "include_admin", False)

        search_kwargs: dict[str, Any] = {"limit": limit}
        if doc_types:
            search_kwargs["doc_type"] = doc_types
        if scopes:
            allowed = {"taxonomy", "workflow", "synergistic", "gotchas"}
            unknown = sorted(set(scopes) - allowed)
            if unknown:
                raise ToolError(f"unknown scope(s): {', '.join(unknown)}")
            search_kwargs["scope"] = scopes
        if include_admin:
            search_kwargs["include_admin"] = include_admin

        backend = _tool_backend(arguments, wiki, root=root_path)
        try:
            hits = backend.search(query, **search_kwargs)
        except TypeError:
            hits = backend.search(query, limit=limit)
        hits = attach_link_counts(hits, wiki)
        return _attach_trust_tier(wiki, [hit.as_dict() for hit in hits])

    if name == "okf_context":
        from .context import ContextResolver

        query = _required_string(arguments, "query")
        resolver = ContextResolver(
            wiki,
            token_limit=_bounded_int(
                arguments, "token_limit", 4000, 1, 100000),
            min_relevance=_bounded_float(
                arguments, "min_relevance", 0.05, 0.0, 1.0),
            damping_factor=_bounded_float(
                arguments, "gamma", 0.85, 0.000001, 1.0),
            backend=_tool_backend(arguments, wiki, root=root_path),
        )
        if _boolean(arguments, "phases", False):
            return resolver.progressive(
                query,
                max_nodes=_bounded_int(arguments, "max_nodes", 5, 1, 50))
        bundle = resolver.resolve(
            query,
            max_nodes=_bounded_int(arguments, "max_nodes", 5, 1, 50),
            depth=_bounded_int(arguments, "depth", 2, 0, 100),
            token_limit=_bounded_int(
                arguments, "token_limit", 4000, 1, 100000),
        ).as_dict()
        _attach_trust_tier(wiki, bundle.get("nodes", []))
        return bundle

    if name == "okf_traverse":
        from .graph import build_graph

        seed = _required_string(arguments, "seed")
        graph = build_graph(wiki)
        scopes = arguments.get("scopes")
        if scopes is not None:
            if not isinstance(scopes, list) or not all(
                    isinstance(scope, str) for scope in scopes):
                raise ToolError("scopes must be an array of strings")
            allowed = {"taxonomy", "workflow", "synergistic", "gotchas"}
            unknown = sorted(set(scopes) - allowed)
            if unknown:
                raise ToolError(
                    f"unknown scope(s): {', '.join(unknown)}")
        query = _optional_string(arguments, "query") or ""
        try:
            hits = graph.traverse(
                [seed],
                depth=_bounded_int(arguments, "depth", 2, 0, 100),
                gamma=_bounded_float(arguments, "gamma", 0.85, 0.000001, 1.0),
                direction=_choice(arguments, "direction",
                                  ("out", "in", "both"), "out"),
                max_nodes=_bounded_int(
                    arguments, "max_nodes", 50, 1, 500),
                scopes=set(scopes) if scopes else None,
                query=query,
                min_relevance=_bounded_float(
                    arguments, "min_relevance", 0.05, 0.0, 1.0),
            )
        except KeyError as exc:
            raise ToolError(f"seed not found: {seed}") from exc
        return [hit.as_dict() for hit in hits]

    if name == "okf_neighbors":
        from .graph import build_graph
        from .search import is_admin_file

        anchor = _required_string(arguments, "anchor")
        hops = _min_int(arguments, "hops", 1, 1)
        direction = _choice(arguments, "direction", ("both", "out", "in"), "both")
        top_n = _min_int(arguments, "top_n", 10, 1)
        include_admin = _boolean(arguments, "include_admin", False)

        graph = build_graph(wiki)
        exclude_nodes = (
            set()
            if include_admin
            else {rel for rel in graph.nodes if is_admin_file(rel)}
        )
        return graph.neighbors(
            anchor,
            hops=hops,
            direction=direction,
            top_n=top_n,
            exclude_nodes=exclude_nodes,
        )

    if name == "okf_validate":
        from .validate import validate_wiki

        strict_provenance = _boolean(arguments, "strict_provenance", False)
        check_evidence = _boolean(arguments, "check_evidence", False)
        evidence_dir = _resolve_optional_path(
            arguments, "evidence_dir", root_path, kind="existing_dir"
        )
        if check_evidence and evidence_dir is None:
            evidence_dir = _resolve_confined_path(
                str(wiki / "evidence"), root_path, key="evidence_dir"
            )
            if not evidence_dir.is_dir():
                raise ToolError(
                    f"evidence_dir directory does not exist: {evidence_dir}"
                )
        return validate_wiki(
            wiki,
            strict_provenance=strict_provenance,
            check_evidence=check_evidence,
            evidence_dir=evidence_dir,
        ).as_dict()

    if name == "okf_candidate_check":
        from .candidate import CandidateChecker

        candidates = _optional_string_list(arguments, "candidates")
        if candidates is not None:
            for slug in candidates:
                if "/" in slug or "\\" in slug or ".." in slug:
                    raise ToolError(f"invalid candidate slug: {slug}")
        proposal_path = _resolve_optional_path(
            arguments, "proposal", root_path, kind="existing_file"
        )
        if candidates:
            checker = CandidateChecker(wiki)
            result = checker.check_candidates(
                candidates, proposal_path=proposal_path
            )
        elif proposal_path is not None:
            checker = CandidateChecker(wiki)
            result = checker.check_proposal(proposal_path)
        else:
            raise ToolError("pass candidates or proposal")
        return result.to_dict()

    if name == "okf_links":
        from .graph import build_graph
        from .search import is_admin_file

        raw_seeds = _optional_string_list(arguments, "from")
        direction = _choice(
            arguments, "direction", ("out", "in", "both"), "out"
        )
        include_admin = _boolean(arguments, "include_admin", False)

        graph = build_graph(wiki)
        resolved_seeds: list[str] | None = None
        if raw_seeds:
            resolved_seeds = []
            for seed in raw_seeds:
                try:
                    resolved = graph.resolve_seed(seed)
                except KeyError as exc:
                    raise ToolError(f"seed concept not found: {seed}") from exc
                if resolved not in resolved_seeds:
                    resolved_seeds.append(resolved)

        exclude_nodes = (
            set()
            if include_admin
            else {rel for rel in graph.nodes if is_admin_file(rel)}
        )
        if resolved_seeds:
            exclude_nodes -= set(resolved_seeds)

        return graph.diagnose_reachability(
            seeds=resolved_seeds,
            direction=direction,
            exclude_nodes=exclude_nodes,
        ).as_dict()

    if name == "okf_claims":
        from .claims import extract_claims

        raw_sample = arguments.get("sample")
        if raw_sample is None:
            sample = None
        elif isinstance(raw_sample, bool) or not isinstance(raw_sample, int):
            raise ToolError("sample must be an integer")
        elif raw_sample < 0:
            raise ToolError("sample must be non-negative")
        else:
            sample = raw_sample

        raw_seed = arguments.get("seed", 0)
        if isinstance(raw_seed, bool) or not isinstance(raw_seed, int):
            raise ToolError("seed must be an integer")

        notes = _optional_string_list(arguments, "notes")
        return extract_claims(
            wiki,
            sample=sample,
            seed=raw_seed,
            notes=notes,
        ).to_dict()

    if name == "okf_stats":
        return wiki_stats(wiki)

    if name == "okf_index":
        from .index import stale_indexes, write_indexes

        if _boolean(arguments, "check", False):
            stale = stale_indexes(
                wiki, max_entries=_bounded_int(
                    arguments, "max_entries", 50, 1, 1000))
            return {"ok": not stale, "stale": stale}
        written = write_indexes(
            wiki, max_entries=_bounded_int(
                arguments, "max_entries", 50, 1, 1000))
        return {"ok": True, "written": written, "count": len(written)}

    if name == "okf_ingest_epo":
        return _ingest_epo(wiki, arguments, root=root_path)

    if name == "okf_maint_report":
        from .maintenance import build_maintenance_report

        db_path = _resolve_optional_path(
            arguments, "db_path", root_path, kind="file_or_new"
        )
        maint_db = _resolve_optional_path(
            arguments, "maint_db", root_path, kind="file_or_new"
        )
        return build_maintenance_report(
            wiki,
            db_path=db_path,
            maint_db=maint_db,
            include_suppressed=_boolean(arguments, "include_suppressed", False),
            correction_window_days=_bounded_int(
                arguments, "correction_window_days", 7, 0, 3650
            ),
            promotion_threshold=_bounded_int(
                arguments, "promotion_threshold", 3, 1, 1000
            ),
            limit_per_section=_bounded_int(
                arguments, "limit_per_section", 50, 1, 500
            ),
            auto_sync=True,
        )

    if name == "okf_suppress_list":
        from ._maint_schema import CANDIDATE_KINDS
        from .suppression import SuppressionStore

        kind = _optional_string(arguments, "kind")
        if kind is not None and kind not in CANDIDATE_KINDS:
            raise ToolError(
                f"kind must be one of {', '.join(CANDIDATE_KINDS)}"
            )
        status = _choice(arguments, "status", ("active", "expired", "all"), "all")
        maint_db = _resolve_optional_path(
            arguments, "maint_db", root_path, kind="file_or_new"
        )
        store = SuppressionStore(wiki, maint_db=maint_db)
        return [e.as_dict() for e in store.list(kind=kind, status=status)]

    if name == "okf_suppress_add":
        from ._maint_schema import CANDIDATE_KINDS
        from .maintenance import find_candidate_evidence
        from .suppression import DEFAULT_TTL_DAYS, SuppressionStore

        candidate_key = _required_string(arguments, "candidate_key")
        kind = _choice(arguments, "kind", CANDIDATE_KINDS, "")
        reason = _required_string(arguments, "reason")
        permanent = _boolean(arguments, "permanent", False)
        raw_ttl = arguments.get("ttl_days")
        if raw_ttl is not None and permanent:
            raise ToolError("ttl_days and permanent are mutually exclusive")
        ttl_days = (
            _bounded_int(arguments, "ttl_days", DEFAULT_TTL_DAYS, 1, 3650)
            if raw_ttl is not None
            else None
        )
        reeval_rules: dict[str, Any] = {}
        if arguments.get("reeval_min_usage") is not None:
            reeval_rules["min_usage_count"] = _min_int(
                arguments, "reeval_min_usage", 1, 1
            )
        if _boolean(arguments, "reeval_on_rules_change", False):
            reeval_rules["on_rules_change"] = True

        if permanent:
            ttl_mode = "permanent"
        elif ttl_days is not None:
            ttl_mode = "ttl"
        elif reeval_rules:
            ttl_mode = "conditional"
        else:
            ttl_mode = "ttl"
            ttl_days = DEFAULT_TTL_DAYS

        db_path = _resolve_optional_path(
            arguments, "db_path", root_path, kind="file_or_new"
        )
        maint_db = _resolve_optional_path(
            arguments, "maint_db", root_path, kind="file_or_new"
        )
        ev_hash = _optional_string(arguments, "evidence_hash")
        if ev_hash is not None:
            ev_hash = ev_hash.strip()
            if not ev_hash:
                raise ToolError("evidence_hash must not be empty")
            ev_json = "{}"
        else:
            found = find_candidate_evidence(
                wiki, candidate_key, db_path=db_path, auto_sync=True
            )
            if found is None:
                raise ToolError(
                    f"candidate_key not found in current report: {candidate_key}"
                )
            ev_hash = found["evidence_hash"]
            ev_json = found["evidence_json"]

        store = SuppressionStore(wiki, maint_db=maint_db)
        try:
            entry = store.add(
                candidate_key,
                kind,
                reason=reason,
                evidence_hash=ev_hash,
                evidence_json=ev_json,
                ttl_mode=ttl_mode,
                ttl_days=ttl_days,
                reeval_rules=reeval_rules or None,
                reeval_note=_optional_string(arguments, "reeval_note"),
                actor=_optional_string(arguments, "actor") or "operator",
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        return entry.as_dict()

    if name == "okf_suppress_remove":
        from .suppression import SuppressionStore

        candidate_key = _required_string(arguments, "candidate_key")
        maint_db = _resolve_optional_path(
            arguments, "maint_db", root_path, kind="file_or_new"
        )
        store = SuppressionStore(wiki, maint_db=maint_db)
        removed = store.remove(candidate_key)
        return {"candidate_key": candidate_key, "removed": removed}

    if name == "okf_correct":
        from .correction import CorrectionError, apply_correction

        if "force_high_impact" in arguments or "commit" in arguments:
            raise ToolError(
                "force_high_impact and commit are CLI-only and not allowed via MCP"
            )
        reason = _required_string(arguments, "reason")
        apply_flag = _boolean(arguments, "apply", False)
        raw_edits = arguments.get("edits")
        if raw_edits is not None:
            if not isinstance(raw_edits, list) or not raw_edits:
                raise ToolError("edits must be a non-empty array")
            edits: list[dict[str, str]] = []
            for item in raw_edits:
                if not isinstance(item, dict):
                    raise ToolError("each edit must be an object")
                note = _required_string(item, "note")
                old_val = _required_string(item, "old")
                new_val = item.get("new")
                if not isinstance(new_val, str):
                    raise ToolError("edit.new must be a string")
                edits.append({"note": note, "old": old_val, "new": new_val})
        else:
            note = _required_string(arguments, "note")
            old_val = _required_string(arguments, "old")
            new_val = arguments.get("new")
            if not isinstance(new_val, str):
                raise ToolError("new must be a string")
            edits = [{"note": note, "old": old_val, "new": new_val}]

        db_path = _resolve_optional_path(
            arguments, "db_path", root_path, kind="file_or_new"
        )
        maint_db = _resolve_optional_path(
            arguments, "maint_db", root_path, kind="file_or_new"
        )
        evidence_dir = _resolve_optional_path(
            arguments, "evidence_dir", root_path, kind="existing_dir"
        )
        try:
            return apply_correction(
                wiki,
                edits,
                reason=reason,
                dry_run=not apply_flag,
                force_high_impact=False,
                strict_provenance=_boolean(arguments, "strict_provenance", False),
                check_evidence=_boolean(arguments, "check_evidence", False),
                evidence_dir=evidence_dir,
                no_rebuild_db=_boolean(arguments, "no_rebuild_db", False),
                db_path=db_path,
                maint_db=maint_db,
                commit=False,
                actor=_optional_string(arguments, "actor") or "operator",
            )
        except CorrectionError as exc:
            raise ToolError(str(exc)) from exc

    raise ToolError(f"tool is declared but not dispatched: {name}")


def _attach_trust_tier(
    wiki: Path, items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach computed ``trust_tier`` to each item dict with a ``node`` path."""
    from .frontmatter import FrontmatterError, parse_frontmatter
    from .model import trust_tier

    for item in items:
        rel = item.get("node")
        if not isinstance(rel, str):
            continue
        target = wiki / rel
        tier = "unverified"
        if target.is_file():
            try:
                meta, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
                tier = trust_tier(meta)
            except (OSError, FrontmatterError):
                tier = "unverified"
        item["trust_tier"] = tier
    return items


def _tool_backend(arguments: dict[str, Any], wiki: Path, *, root: Path):
    from .search import get_backend

    backend = _choice(arguments, "backend",
                      ("auto", "local", "sqlite", "qdrant"), "auto")
    db_path = _resolve_optional_path(
        arguments, "db_path", root, kind="file_or_new")
    if backend == "qdrant":
        embedding_url = (_optional_string(arguments, "embedding_url")
                         or os.environ.get("OKF_EMBEDDING_URL"))
        if not embedding_url:
            raise ToolError("embedding_url is required for backend=qdrant")
        from .embeddings import HttpEmbedder
        try:
            embedder = HttpEmbedder(
                embedding_url,
                model=(_optional_string(arguments, "embedding_model")
                       or os.environ.get("OKF_EMBEDDING_MODEL")),
                api_key=(_optional_string(arguments, "embedding_api_key")
                         or os.environ.get("OKF_EMBEDDING_API_KEY")),
                style=_choice(
                    arguments, "embedding_style", ("openai", "gemini"),
                    os.environ.get("OKF_EMBEDDING_STYLE", "openai")),
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        base = get_backend(
            "qdrant", wiki, embedder=embedder,
            url=(_optional_string(arguments, "qdrant_url")
                 or os.environ.get("QDRANT_URL", "http://localhost:6333")),
            collection=(_optional_string(arguments, "collection")
                        or os.environ.get("QDRANT_COLLECTION")),
            api_key=(_optional_string(arguments, "qdrant_api_key")
                     or os.environ.get("QDRANT_API_KEY")),
        )
    else:
        base = get_backend(
            backend, wiki, db_path=db_path)
    expand = _boolean(arguments, "expand", False)
    if expand:
        from .synonyms import ExpandedSearchBackend, SynonymIndex
        path = wiki / "synonyms.json"
        if not path.is_file():
            raise ToolError(f"synonyms file not found: {path}")
        base = ExpandedSearchBackend(base, SynonymIndex.from_path(path))
    return base


def _ingest_epo(wiki: Path, arguments: dict[str, Any], *,
                root: Path) -> dict[str, Any]:
    publication = _optional_string(arguments, "publication") or ""
    query = _optional_string(arguments, "query") or ""
    if bool(publication) == bool(query):
        raise ToolError("pass exactly one of publication or query")
    from ..epo import EpsClient, OpsClient
    from .ingest import ingest_publication, ingest_query

    offline = _boolean(arguments, "offline", True)
    cache_dir = _resolve_optional_path(
        arguments, "cache_dir", root, kind="dir_or_new")
    credentials = _resolve_optional_path(
        arguments, "credentials", root, kind="existing_file")
    client = OpsClient(
        credentials_path=credentials,
        cache_dir=cache_dir,
        offline=offline,
    )
    include_claims = _boolean(arguments, "include_claims", True)
    eps_client = (EpsClient(cache_dir=cache_dir, offline=offline)
                  if include_claims else None)
    kwargs = {
        "include_family": _boolean(arguments, "include_family", True),
        "include_claims": include_claims,
        "create_stubs": _boolean(arguments, "create_stubs", True),
        "eps_client": eps_client,
    }
    if query:
        return ingest_query(
            client, query, wiki,
            max_results=_bounded_int(
                arguments, "max_results", 10, 1, 25),
            **kwargs,
        )
    return ingest_publication(client, publication, wiki, **kwargs)


def _resolve_root(root: str | Path | None) -> Path:
    return Path(root).resolve() if root is not None else Path.cwd().resolve()


def _resolve_confined_path(value: Any, root_path: Path, *, key: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{key} must be a non-empty path")
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root_path / candidate
    candidate = candidate.resolve()
    if candidate != root_path and root_path not in candidate.parents:
        raise ToolError(f"{key} escapes the allowed root: {value}")
    return candidate


def _resolve_wiki(value: Any, root_path: Path) -> Path:
    candidate = _resolve_confined_path(value, root_path, key="wiki")
    if not candidate.is_dir():
        raise ToolError(f"wiki directory does not exist: {candidate}")
    return candidate


def _resolve_optional_path(
    arguments: dict[str, Any],
    key: str,
    root_path: Path,
    *,
    kind: str,
) -> Path | None:
    raw = _optional_string(arguments, key)
    if raw is None:
        return None
    candidate = _resolve_confined_path(raw, root_path, key=key)
    if kind == "existing_file":
        if not candidate.is_file():
            raise ToolError(f"{key} file does not exist: {candidate}")
    elif kind == "existing_dir":
        if not candidate.is_dir():
            raise ToolError(f"{key} directory does not exist: {candidate}")
    elif kind == "file_or_new":
        if candidate.exists() and candidate.is_dir():
            raise ToolError(f"{key} must not be a directory: {candidate}")
    elif kind == "dir_or_new":
        if candidate.exists() and not candidate.is_dir():
            raise ToolError(f"{key} must be a directory: {candidate}")
    else:
        raise ValueError(f"unknown path kind: {kind}")
    return candidate


def _required_string(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{key} must be a non-empty string")
    return value


def _optional_string(arguments: dict[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolError(f"{key} must be a string")
    return value


def _optional_string_list(
    arguments: dict[str, Any], key: str
) -> list[str] | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ToolError(f"{key} must be an array of non-empty strings")
    return [item.strip() for item in value]


def _string_filters(arguments: dict[str, Any], key: str) -> list[str]:
    raw = _optional_string(arguments, key)
    if not raw:
        return []
    items: list[str] = []
    for item in raw.split(","):
        cleaned = item.strip().casefold()
        if cleaned:
            items.append(cleaned)
    return items


def _boolean(arguments: dict[str, Any], key: str, default: bool) -> bool:
    value = arguments.get(key, default)
    if not isinstance(value, bool):
        raise ToolError(f"{key} must be a boolean")
    return value


def _choice(arguments: dict[str, Any], key: str, choices: tuple[str, ...],
            default: str) -> str:
    value = arguments.get(key, default)
    if value not in choices:
        raise ToolError(f"{key} must be one of {', '.join(choices)}")
    return value


def _bounded_int(arguments: dict[str, Any], key: str, default: int,
                 minimum: int, maximum: int) -> int:
    value = arguments.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{key} must be an integer")
    if not minimum <= value <= maximum:
        raise ToolError(f"{key} must be between {minimum} and {maximum}")
    return value


def _min_int(arguments: dict[str, Any], key: str, default: int,
             minimum: int) -> int:
    value = arguments.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{key} must be an integer")
    if value < minimum:
        raise ToolError(f"{key} must be >= {minimum}")
    return value


def _bounded_float(arguments: dict[str, Any], key: str, default: float,
                   minimum: float, maximum: float) -> float:
    value = arguments.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"{key} must be a number")
    value = float(value)
    if not minimum <= value <= maximum:
        raise ToolError(f"{key} must be between {minimum} and {maximum}")
    return value
