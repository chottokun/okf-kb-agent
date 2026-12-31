"""JSON Schema tool contracts shared by the CLI and MCP server."""
from __future__ import annotations

from typing import Any

__all__ = ["TOOL_SPECS"]

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "okf_search",
        "description": (
            "Search an OKF wiki and return ranked hits with per-hit score "
            "breakdowns. type/scope/include_admin filter like the okf search "
            "CLI; expand adds synonyms.json aliases as 0.5x auxiliary terms."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "query": {"type": "string", "description": "Search query."},
                "limit": {
                    "type": "integer", "minimum": 1, "maximum": 100,
                    "default": 10,
                },
                "type": {
                    "type": "string",
                    "description": (
                        "Filter by note type (e.g. concept, patent); "
                        "comma-separated values allowed, mirroring okf search --type."
                    ),
                },
                "scope": {
                    "type": "string",
                    "description": (
                        "Filter by OKF scope (taxonomy, workflow, synergistic, "
                        "gotchas); comma-separated values allowed, mirroring okf search --scope."
                    ),
                },
                "backend": {
                    "type": "string",
                    "enum": ["auto", "local", "sqlite", "qdrant"],
                    "default": "auto",
                },
                "db_path": {
                    "type": "string",
                    "description": "Optional Pattern B SQLite path.",
                },
                "qdrant_url": {
                    "type": "string",
                    "description": "Qdrant REST URL (Pattern C).",
                },
                "collection": {"type": "string"},
                "qdrant_api_key": {"type": "string"},
                "embedding_url": {
                    "type": "string",
                    "description": "OpenAI-compatible or Gemini endpoint.",
                },
                "embedding_model": {"type": "string"},
                "embedding_api_key": {"type": "string"},
                "embedding_style": {
                    "type": "string", "enum": ["openai", "gemini"],
                    "default": "openai",
                },
                "expand": {
                    "type": "boolean",
                    "description": (
                        "Expand the query with <wiki>/synonyms.json aliases as "
                        "inline 0.5x auxiliary terms (same as okf search --expand)."
                    ),
                    "default": False,
                },
                "include_admin": {
                    "type": "boolean",
                    "description": (
                        "Include admin/aggregate notes (BUILDLOG, SUMMARY, index); "
                        "default false mirrors okf search --no-admin."
                    ),
                    "default": False,
                },
            },
            "required": ["wiki", "query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_context",
        "description": (
            "Resolve a query into token-bounded context with weighted graph "
            "expansion and Gotchas pruning."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string"},
                "query": {"type": "string"},
                "max_nodes": {
                    "type": "integer", "minimum": 1, "maximum": 50,
                    "default": 5,
                },
                "depth": {"type": "integer", "minimum": 0, "default": 2},
                "token_limit": {
                    "type": "integer", "minimum": 1, "maximum": 100000,
                    "default": 4000,
                },
                "min_relevance": {
                    "type": "number", "minimum": 0, "maximum": 1,
                    "default": 0.05,
                },
                "gamma": {
                    "type": "number", "exclusiveMinimum": 0,
                    "maximum": 1, "default": 0.85,
                },
                "backend": {
                    "type": "string",
                    "enum": ["auto", "local", "sqlite", "qdrant"],
                    "default": "auto",
                },
                "db_path": {"type": "string"},
                "qdrant_url": {"type": "string"},
                "collection": {"type": "string"},
                "qdrant_api_key": {"type": "string"},
                "embedding_url": {"type": "string"},
                "embedding_model": {"type": "string"},
                "embedding_api_key": {"type": "string"},
                "embedding_style": {
                    "type": "string", "enum": ["openai", "gemini"],
                    "default": "openai",
                },
                "expand": {
                    "type": "boolean",
                    "description": (
                        "Expand the seed search with <wiki>/synonyms.json "
                        "aliases as inline 0.5x auxiliary terms "
                        "(same as okf context --expand)."
                    ),
                    "default": False,
                },
                "phases": {
                    "type": "boolean",
                    "description": "Return phase1/phase2/phase3 instead of one bundle.",
                    "default": False,
                },
            },
            "required": ["wiki", "query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_traverse",
        "description": "Traverse the weighted link graph from one seed node.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string"},
                "seed": {"type": "string"},
                "depth": {"type": "integer", "minimum": 0, "default": 2},
                "gamma": {
                    "type": "number", "exclusiveMinimum": 0,
                    "maximum": 1, "default": 0.85,
                },
                "direction": {
                    "type": "string", "enum": ["out", "in", "both"],
                    "default": "out",
                },
                "max_nodes": {
                    "type": "integer", "minimum": 1, "maximum": 500,
                    "default": 50,
                },
                "scopes": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["taxonomy", "workflow", "synergistic",
                                 "gotchas"],
                    },
                },
                "query": {"type": "string", "default": ""},
                "min_relevance": {
                    "type": "number", "minimum": 0, "maximum": 1,
                    "default": 0.05,
                },
            },
            "required": ["wiki", "seed"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_neighbors",
        "description": (
            "Return deterministic unweighted BFS neighbors around an anchor "
            "concept with hop distance, shortest-path counts, traversal paths, "
            "and link context lines (clamped to hops<=3, top_n<=50; no ranking "
            "weights or routing decisions)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "anchor": {
                    "type": "string",
                    "description": "Anchor concept path or slug.",
                },
                "hops": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 1,
                    "description": "BFS hop depth (default 1; values above 3 are clamped to 3).",
                },
                "direction": {
                    "type": "string",
                    "enum": ["both", "out", "in"],
                    "default": "both",
                    "description": "Link traversal direction (default: both).",
                },
                "top_n": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 10,
                    "description": "Maximum neighbors to return (default 10; values above 50 are clamped to 50).",
                },
                "include_admin": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include admin/aggregate notes (default: false).",
                },
            },
            "required": ["wiki", "anchor"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_validate",
        "description": (
            "Validate frontmatter, links, orphans, index structure, "
            "provenance rules, and optional evidence snapshots."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "check_evidence": {
                    "type": "boolean",
                    "description": (
                        "Check evidence snapshot consistency and orphan "
                        "snapshots (same as okf validate --check-evidence)."
                    ),
                    "default": False,
                },
                "evidence_dir": {
                    "type": "string",
                    "description": (
                        "Evidence directory path confined to the server root "
                        "(default when check_evidence is true: <wiki>/evidence)."
                    ),
                },
                "strict_provenance": {
                    "type": "boolean",
                    "description": (
                        "Promote provenance/evidence self-contradictions "
                        "(P2, P4, P5, E1, P9) to errors "
                        "(same as okf validate --strict-provenance)."
                    ),
                    "default": False,
                },
            },
            "required": ["wiki"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_candidate_check",
        "description": (
            "Inspect candidate concepts for existing name occupation, synonym "
            "membership, tag provenance, and optional proposal verbatim "
            "evidence. Returns neutral factual relations without verdicts or "
            "weights."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "candidates": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Candidate concept slug(s) to inspect directly."
                    ),
                },
                "proposal": {
                    "type": "string",
                    "description": (
                        "Optional proposal Markdown file path confined to the "
                        "server root; parsed for candidates and verbatim "
                        "evidence when candidates is omitted, or recorded as "
                        "inputs_status context when combined with candidates."
                    ),
                },
            },
            "required": ["wiki"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_links",
        "description": (
            "Diagnose link reachability, isolated/zero-inbound/zero-outbound "
            "concepts, and weakly connected components."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "from": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional seed concept path(s) or slug(s) to test "
                        "reachability from (same as okf links --from)."
                    ),
                },
                "direction": {
                    "type": "string",
                    "enum": ["out", "in", "both"],
                    "default": "out",
                },
                "include_admin": {
                    "type": "boolean",
                    "description": (
                        "Include admin/aggregate notes (BUILDLOG, SUMMARY, "
                        "index); default false mirrors okf links --no-admin."
                    ),
                    "default": False,
                },
            },
            "required": ["wiki"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_claims",
        "description": (
            "Extract numeric claims from concepts/*.md with optional "
            "deterministic sampling and note filtering. Performs extraction "
            "and deterministic sampling only; returns no verdicts "
            "(supports/contradicts) or weights."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "sample": {
                    "type": "integer",
                    "minimum": 0,
                    "description": (
                        "Optional maximum number of claims to return via "
                        "deterministic random.Random(seed).shuffle sampling."
                    ),
                },
                "seed": {
                    "type": "integer",
                    "default": 0,
                    "description": "Deterministic PRNG seed for sampling.",
                },
                "notes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional concept note filter(s) matching slug, "
                        "filename, or wiki-relative path (same as okf claims --note)."
                    ),
                },
            },
            "required": ["wiki"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_stats",
        "description": "Return concept, link, scope and pattern statistics.",
        "inputSchema": {
            "type": "object",
            "properties": {"wiki": {"type": "string"}},
            "required": ["wiki"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_index",
        "description": (
            "Check or write progressive-disclosure indexes. Markdown remains "
            "the source of truth."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string"},
                "check": {"type": "boolean", "default": False},
                "max_entries": {
                    "type": "integer", "minimum": 1, "maximum": 1000,
                    "default": 50,
                },
            },
            "required": ["wiki"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_ingest_epo",
        "description": (
            "Ingest one EPO publication or a CQL query into an OKF wiki. "
            "Offline mode is the default; pass offline=false only after the EPO "
            "skill has fetched missing data."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string"},
                "publication": {"type": "string"},
                "query": {"type": "string"},
                "max_results": {
                    "type": "integer", "minimum": 1, "maximum": 25,
                    "default": 10,
                },
                "offline": {"type": "boolean", "default": True},
                "include_family": {"type": "boolean", "default": True},
                "include_claims": {"type": "boolean", "default": True},
                "create_stubs": {"type": "boolean", "default": True},
                "credentials": {"type": "string"},
                "cache_dir": {"type": "string"},
            },
            "required": ["wiki"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_maint_report",
        "description": (
            "Generate a read-only maintenance folding candidate report "
            "(relation folds, stub merges, unregistered relations, rule health, "
            "bilateral discrepancies, correction candidates, and attention footer). "
            "Does not modify canonical Markdown, relation rules, or create "
            "maintenance.sqlite3."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "db_path": {
                    "type": "string",
                    "description": "Optional derived SQLite index path confined to root.",
                },
                "maint_db": {
                    "type": "string",
                    "description": "Optional maintenance sidecar SQLite path confined to root.",
                },
                "include_suppressed": {"type": "boolean", "default": False},
                "correction_window_days": {
                    "type": "integer", "minimum": 0, "maximum": 3650,
                    "default": 7,
                },
                "promotion_threshold": {
                    "type": "integer", "minimum": 1, "maximum": 1000,
                    "default": 3,
                },
                "limit_per_section": {
                    "type": "integer", "minimum": 1, "maximum": 500,
                    "default": 50,
                },
            },
            "required": ["wiki"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_suppress_list",
        "description": (
            "List suppression entries from the maintenance sidecar SQLite "
            "database (read-only; never creates maintenance.sqlite3)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "kind": {
                    "type": "string",
                    "enum": [
                        "relation_fold",
                        "stub_merge",
                        "unregistered_relation",
                        "relation_candidate",
                        "relation_conflict",
                        "correction",
                    ],
                },
                "status": {
                    "type": "string",
                    "enum": ["active", "expired", "all"],
                    "default": "all",
                },
                "maint_db": {
                    "type": "string",
                    "description": "Optional maintenance sidecar SQLite path confined to root.",
                },
            },
            "required": ["wiki"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_suppress_add",
        "description": (
            "Add or refresh a suppression entry in the maintenance sidecar "
            "SQLite database only (never modifies canonical Markdown or rules)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "candidate_key": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": [
                        "relation_fold",
                        "stub_merge",
                        "unregistered_relation",
                        "relation_candidate",
                        "relation_conflict",
                        "correction",
                    ],
                },
                "reason": {"type": "string"},
                "ttl_days": {"type": "integer", "minimum": 1, "maximum": 3650},
                "permanent": {"type": "boolean", "default": False},
                "reeval_min_usage": {"type": "integer", "minimum": 1},
                "reeval_on_rules_change": {"type": "boolean", "default": False},
                "reeval_note": {"type": "string"},
                "evidence_hash": {"type": "string"},
                "actor": {"type": "string", "default": "operator"},
                "db_path": {"type": "string"},
                "maint_db": {"type": "string"},
            },
            "required": ["wiki", "candidate_key", "kind", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_suppress_remove",
        "description": (
            "Remove a suppression entry from the maintenance sidecar SQLite "
            "database only (never modifies canonical Markdown or rules)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "candidate_key": {"type": "string"},
                "maint_db": {"type": "string"},
            },
            "required": ["wiki", "candidate_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "okf_correct",
        "description": (
            "Generate and validate a deterministic exact-match correction patch. "
            "Defaults to apply=false (dry-run preview and validation only). "
            "Even when apply=true, high_impact changes and validation failures "
            "are refused without modifying canonical Markdown. "
            "force_high_impact and git commit are CLI-only and not exposed here."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wiki": {"type": "string", "description": "Wiki root directory."},
                "note": {
                    "type": "string",
                    "description": "Relative .md note path inside wiki.",
                },
                "old": {"type": "string"},
                "new": {"type": "string"},
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "note": {"type": "string"},
                            "old": {"type": "string"},
                            "new": {"type": "string"},
                        },
                        "required": ["note", "old", "new"],
                        "additionalProperties": False,
                    },
                },
                "reason": {"type": "string"},
                "apply": {"type": "boolean", "default": False},
                "strict_provenance": {"type": "boolean", "default": False},
                "check_evidence": {"type": "boolean", "default": False},
                "evidence_dir": {"type": "string"},
                "no_rebuild_db": {"type": "boolean", "default": False},
                "db_path": {"type": "string"},
                "maint_db": {"type": "string"},
                "actor": {"type": "string", "default": "operator"},
            },
            "required": ["wiki", "reason"],
            "additionalProperties": False,
        },
    },
]


