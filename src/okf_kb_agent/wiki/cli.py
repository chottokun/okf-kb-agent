"""``okf`` command line interface for the Markdown knowledge base."""
from __future__ import annotations

import argparse
import importlib
import os
import sys
from typing import TYPE_CHECKING, Any

from .. import __version__
from .._common import OkfError
from ._cli_commands import _backend_from_args, dispatch as _dispatch
from ._cli_scaffold import (
    DEFAULT_SKILL_DIRS,
    LEGACY_SKILL_DIRS,
    _md_cell,
    discover_skills,
    initialize_wiki,
    render_agents_md,
)
from ._maint_schema import CANDIDATE_KINDS, CORRECTION_STATUSES
from .model import (
    EXPORT_FORMAT_VERSIONS,
    EXPORT_SCOPES,
    GENRE_VALUES,
    OKF_FORMAT_VERSION,
)

if TYPE_CHECKING:
    from ..epo import EpoError
    from .search import BackendUnavailable, get_backend
    from .tooling import ToolError
    from .verify import (
        DEFAULT_CACHE_DIR,
        SourceVerifier,
        SourceVerifyError,
        set_snapshot_orphan_reason,
        snapshot_key_for_file,
        snapshot_key_for_url,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "BackendUnavailable": (".search", "BackendUnavailable"),
    "DEFAULT_CACHE_DIR": (".verify", "DEFAULT_CACHE_DIR"),
    "EpoError": ("..epo", "EpoError"),
    "SourceVerifier": (".verify", "SourceVerifier"),
    "SourceVerifyError": (".verify", "SourceVerifyError"),
    "ToolError": (".tooling", "ToolError"),
    "get_backend": (".search", "get_backend"),
    "set_snapshot_orphan_reason": (".verify", "set_snapshot_orphan_reason"),
    "snapshot_key_for_file": (".verify", "snapshot_key_for_file"),
    "snapshot_key_for_url": (".verify", "snapshot_key_for_url"),
}

__all__ = [
    "main",
    "SourceVerifier",
    "SourceVerifyError",
    "set_snapshot_orphan_reason",
    "snapshot_key_for_file",
    "snapshot_key_for_url",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name, __package__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (OkfError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="okf",
        description=f"OKF v{OKF_FORMAT_VERSION} Markdown knowledge base (A/B, optional C)")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create index, log and agent guide")
    p_init.add_argument("dir")
    p_init.add_argument("--skills-dir", action="append", default=None,
                        help="directory containing */SKILL.md to bind "
                             "(repeatable)")
    p_init.add_argument("--json", action="store_true")

    p_index = sub.add_parser("index", help="write progressive-disclosure indexes")
    p_index.add_argument("dir")
    p_index.add_argument("--max-entries", type=int, default=50)
    p_index.add_argument("--check", action="store_true",
                         help="exit 1 if indexes are missing or stale")
    p_index.add_argument("--json", action="store_true")

    p_validate = sub.add_parser("validate", help="validate structure and links")
    p_validate.add_argument("dir")
    p_validate.add_argument(
        "--strict-provenance", action="store_true",
        help="promote provenance self-contradictions (P2, P4, P5, P9, E1) to errors")
    p_validate.add_argument(
        "--fail-on", action="append", default=None, metavar="RULE",
        help="promote warning rule(s) to errors (repeatable/comma-separated, "
             "e.g. P1,P3; known: P1-P9, E1-E4)")
    p_validate.add_argument(
        "--stale-days", type=int, default=None, metavar="N",
        help="enable P8 volatile-source age warning with threshold in days "
             "(default: disabled)")
    p_validate.add_argument(
        "--check-evidence", action="store_true",
        help="check evidence snapshot consistency and orphan snapshots")
    p_validate.add_argument(
        "--evidence-dir", default=None,
        help="override evidence directory (default: <wiki>/evidence if it exists, else data/external/source_verify)")
    p_validate.add_argument("--json", action="store_true")

    p_search = sub.add_parser("search", help="local full-text search")
    p_search.add_argument("dir")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--backend",
                          choices=("auto", "local", "sqlite", "qdrant"),
                          default="auto",
                          help="search backend: local (Pattern A exact/stem/typo scorer), "
                               "sqlite (Pattern B FTS5 bm25), qdrant (Pattern C), or auto")
    p_search.add_argument("--db", default=None,
                          help="SQLite database path (Pattern B)")
    _add_qdrant_options(p_search)
    p_search.add_argument("--expand", action="store_true",
                          help="expand query aliases from synonyms.json")
    p_search.add_argument("--synonyms", default=None,
                          help="alias file (default: <wiki>/synonyms.json)")
    p_search.add_argument("--type", action="append", default=None,
                          help="filter by note type (e.g. concept, patent; repeatable/comma-separated)")
    p_search.add_argument("--scope", action="append", default=None,
                          choices=("taxonomy", "workflow", "synergistic", "gotchas"),
                          help="filter by OKF scope (repeatable)")
    p_search.add_argument("--include-admin", action="store_true", default=False,
                          help="include admin/aggregate notes (BUILDLOG, SUMMARY, index)")
    p_search.add_argument("--no-admin", dest="include_admin", action="store_false",
                          help="exclude admin/aggregate notes (default)")
    p_search.add_argument("--claims", action="store_true",
                          help="search derived time-axis claims table in SQLite")
    p_search.add_argument("--as-of", dest="as_of", default=None, metavar="TS",
                          help="recorded-time snapshot timestamp (UTC ISO or YYYY-MM-DD)")
    p_search.add_argument("--event-as-of", dest="event_as_of", default=None, metavar="T",
                          help="event-time upper bound (year/month/day/datetime)")
    p_search.add_argument("--event-from", dest="event_from", default=None, metavar="T",
                          help="event-time lower bound (year/month/day/datetime)")
    p_search.add_argument("--event-to", dest="event_to", default=None, metavar="T",
                          help="event-time upper bound (year/month/day/datetime)")
    p_search.add_argument("--strict-precision", action="store_true",
                          help="exclude coarse-precision overlapping event times")
    p_search.add_argument("--exclude-unknown-time", action="store_true",
                          help="exclude claims/edges with unknown (NULL) event time")
    p_search.add_argument("--include-stubs", action="store_true",
                          help="include virtual stub targets where applicable")
    p_search.add_argument("--json", action="store_true")

    p_trav = sub.add_parser("traverse", help="weighted graph traversal")
    p_trav.add_argument("dir")
    p_trav.add_argument("seed")
    p_trav.add_argument("--depth", type=int, default=2)
    p_trav.add_argument("--gamma", type=float, default=0.85)
    p_trav.add_argument("--direction", choices=("out", "in", "both"),
                        default="out")
    p_trav.add_argument("--max-nodes", type=int, default=50)
    p_trav.add_argument("--scope", action="append", default=None,
                        choices=("taxonomy", "workflow", "synergistic",
                                 "gotchas"),
                        help="only expand neighbours of this scope "
                             "(repeatable; seeds are always kept)")
    p_trav.add_argument("--query", default="",
                        help="query text for anchor relevance weighting")
    p_trav.add_argument("--min-relevance", type=float, default=0.05,
                        help="relevance floor for generic anchors (0 = strict)")
    p_trav.add_argument("--json", action="store_true")

    p_nbrs = sub.add_parser(
        "neighbors",
        help="deterministic bounded BFS neighbors and link contexts around an anchor",
    )
    p_nbrs.add_argument("dir", help="wiki root directory")
    p_nbrs.add_argument("anchor", help="anchor concept path or slug")
    p_nbrs.add_argument("--hops", type=int, default=1,
                        help="BFS hop depth (default: 1, max: 3)")
    p_nbrs.add_argument("--direction", choices=("both", "out", "in"),
                        default="both",
                        help="link traversal direction (default: both)")
    p_nbrs.add_argument("--top-n", type=int, default=10,
                        help="max neighbors to return (default: 10, max: 50)")
    p_nbrs.add_argument("--include-admin", action="store_true", default=False,
                        help="include admin/aggregate notes (BUILDLOG, SUMMARY, index)")
    p_nbrs.add_argument("--no-admin", dest="include_admin", action="store_false",
                        help="exclude admin/aggregate notes (default)")
    p_nbrs.add_argument("--json", action="store_true", help="output JSON result")

    p_context = sub.add_parser(
        "context", help="resolve a query into token-bounded context")
    p_context.add_argument("dir")
    p_context.add_argument("query")
    p_context.add_argument("--max-nodes", type=int, default=5)
    p_context.add_argument("--depth", type=int, default=2)
    p_context.add_argument("--gamma", type=float, default=0.85)
    p_context.add_argument("--token-limit", type=int, default=4000)
    p_context.add_argument("--min-relevance", type=float, default=0.05)
    p_context.add_argument("--backend",
                           choices=("auto", "local", "sqlite", "qdrant"),
                           default="auto",
                           help="search backend: local (Pattern A exact/stem/typo scorer), "
                                "sqlite (Pattern B FTS5 bm25), qdrant (Pattern C), or auto")
    p_context.add_argument("--db", default=None,
                           help="SQLite database path (Pattern B)")
    _add_qdrant_options(p_context)
    p_context.add_argument("--expand", action="store_true",
                           help="expand query aliases from synonyms.json")
    p_context.add_argument("--synonyms", default=None,
                           help="alias file (default: <wiki>/synonyms.json)")
    p_context.add_argument("--phases", action="store_true",
                           help="emit the three progressive-disclosure phases")
    p_context.add_argument("--json", action="store_true")

    p_sqlite = sub.add_parser(
        "sqlite", help="build/sync the Pattern B SQLite-FTS5 index")
    p_sqlite.add_argument("dir")
    p_sqlite.add_argument("--db", default=None)
    p_sqlite.add_argument("--force", action="store_true")
    p_sqlite.add_argument("--json", action="store_true")

    p_qdrant = sub.add_parser(
        "qdrant", help="sync Markdown embeddings into Qdrant (Pattern C)")
    p_qdrant.add_argument("dir")
    _add_qdrant_options(p_qdrant)
    p_qdrant.add_argument("--force", action="store_true")
    p_qdrant.add_argument("--json", action="store_true")

    p_sync_syn = sub.add_parser(
        "sync-synonyms",
        help="synchronize synonyms.json from concept YAML tags")
    p_sync_syn.add_argument("dir")
    p_sync_syn.add_argument("--synonyms", default=None,
                            help="alias file (default: <wiki>/synonyms.json)")
    p_sync_syn.add_argument("--exclude-tag", action="append", default=None,
                            metavar="TAG",
                            help="domain tag to exclude from generated groups "
                                 "(repeatable; persisted as exclude_tags in "
                                 "synonyms.json)")
    p_sync_syn.add_argument("--check", action="store_true",
                            help="exit 1 if synonyms.json is missing or stale")
    p_sync_syn.add_argument("--json", action="store_true")

    p_eval = sub.add_parser(
        "eval-synonyms",
        help="measure synonym-expansion failure rate and Pattern C trigger")
    p_eval.add_argument("dir")
    p_eval.add_argument("--queries", default=None,
                        help="labelled query JSON (default: "
                             "<wiki>/eval_queries.json)")
    p_eval.add_argument("--synonyms", default=None,
                        help="alias file (default: <wiki>/synonyms.json)")
    p_eval.add_argument("--limit", type=int, default=5)
    p_eval.add_argument("--threshold", type=float, default=0.15)
    p_eval.add_argument("--backend",
                        choices=("auto", "local", "sqlite", "qdrant"),
                        default="local")
    p_eval.add_argument("--db", default=None)
    _add_qdrant_options(p_eval)
    p_eval.add_argument("--check", action="store_true",
                        help="exit 1 when the failure rate exceeds threshold")
    p_eval.add_argument("--json", action="store_true")

    p_stats = sub.add_parser("stats", help="counts and pattern recommendation")
    p_stats.add_argument("dir")
    p_stats.add_argument("--json", action="store_true")

    p_skills = sub.add_parser(
        "skills", help="discover and validate SKILL.md files")
    p_skills.add_argument("dir", nargs="?", default=".")
    p_skills.add_argument("--skills-dir", action="append", default=None,
                          help="skill directory (repeatable; skips discovery)")
    p_skills.add_argument("--check", action="store_true",
                          help="exit 1 when required metadata is missing")
    p_skills.add_argument("--json", action="store_true")

    p_schema = sub.add_parser(
        "schema", help="print the stable JSON tool contracts (MCP compatible)")
    p_schema.add_argument("--json", action="store_true",
                          help="emit JSON (the default; kept for symmetry)")

    p_evolve = sub.add_parser(
        "evolve", help="distill repeated flow_history.jsonl patterns")
    p_evolve.add_argument("dir")
    p_evolve.add_argument("--history", default=None,
                          help="JSONL path (default: <wiki>/.agents/"
                               "flow_history.jsonl)")
    p_evolve.add_argument("--min-support", type=int, default=2)
    p_evolve.add_argument("--ngram", type=int, default=3)
    p_evolve.add_argument("--max-clusters", type=int, default=20)
    p_evolve.add_argument("--dry-run", action="store_true",
                          help="explicitly do not write skills (the default)")
    p_evolve.add_argument("--apply", action="store_true",
                          help="write generated skills (default: dry run)")
    p_evolve.add_argument("--propose", action="store_true",
                          help="write review proposals without modifying "
                               "existing skills")
    p_evolve.add_argument("--force", action="store_true",
                          help="overwrite an existing generated skill or "
                               "proposal (requires --apply or --propose)")
    p_evolve.add_argument("--learn", action="store_true",
                          help="append a summary below <!-- LEARNED --> "
                               "(requires --apply)")
    p_evolve.add_argument("--json", action="store_true")

    p_ingest = sub.add_parser("ingest-epo",
                              help="ingest EPO publications into the wiki")
    p_ingest.add_argument("publication", nargs="?")
    p_ingest.add_argument("--query", default=None)
    p_ingest.add_argument("--wiki", required=True)
    p_ingest.add_argument("--max-results", type=int, default=10)
    p_ingest.add_argument("--no-family", action="store_true")
    p_ingest.add_argument("--no-claims", action="store_true")
    p_ingest.add_argument("--no-stubs", action="store_true")
    p_ingest.add_argument("--offline", action="store_true")
    p_ingest.add_argument("--credentials", default=None)
    p_ingest.add_argument("--cache-dir", default=None)
    p_ingest.add_argument("--json", action="store_true")

    p_verify = sub.add_parser(
        "verify-source",
        help="verify an external source (DOI, arXiv ID, Web URL, or local file)",
    )
    p_verify.add_argument(
        "target",
        nargs="?",
        default=None,
        help="DOI, arXiv ID, Web URL, or <kind>:<id>",
    )
    p_verify.add_argument(
        "--file",
        default=None,
        help="verify and snapshot a local file path",
    )
    p_verify.add_argument("--kind", default=None, help="override source kind")
    p_verify.add_argument(
        "--genre",
        choices=list(GENRE_VALUES),
        default=None,
        help="explicit source genre (paper, patent, web, other)",
    )
    p_verify.add_argument("--issued", default=None, help="known issue date YYYY-MM-DD")
    p_verify.add_argument("--expect-title", default=None, help="expected title substring")
    p_verify.add_argument("--expect-author", default=None, help="expected author name")
    p_verify.add_argument("--expect-year", type=int, default=None, help="expected year")
    p_verify.add_argument(
        "--check-claim",
        action="append",
        default=None,
        help="string to check in content (repeatable)",
    )
    p_verify.add_argument("--verify-landing", action="store_true", help="verify landing page for DOI")
    p_verify.add_argument("--mailto", default=None, help="contact email for Crossref polite pool")
    p_verify.add_argument("--cache-dir", default=None, help="cache directory path")
    p_verify.add_argument("--sleep", type=float, default=None, help="minimum request spacing in seconds")
    p_verify.add_argument("--no-rate-state", action="store_true", help="disable cross-process rate state lock")
    p_verify.add_argument("--offline", action="store_true", help="offline mode (cache only)")
    p_verify.add_argument("--refresh", action="store_true", help="ignore cache and re-fetch")
    p_verify.add_argument(
        "--orphan-reason",
        default=None,
        help="record orphan / rejection reason into snapshot metadata without re-fetching",
    )
    p_verify.add_argument("--json", action="store_true", help="output JSON result")

    p_cand = sub.add_parser(
        "candidate-check",
        help="check candidate concepts for duplicates and evidence",
    )
    p_cand.add_argument("dir", help="wiki root directory")
    p_cand.add_argument(
        "candidates",
        nargs="*",
        default=[],
        help="candidate slug(s) to check directly",
    )
    p_cand.add_argument(
        "--proposal",
        default=None,
        help="path to candidate proposal markdown file",
    )
    p_cand.add_argument(
        "--json",
        action="store_true",
        help="output JSON result",
    )
    p_cand.add_argument(
        "--fail-on",
        action="append",
        choices=[
            "filename",
            "synonym",
            "synonym-manual",
            "synonym-generated",
            "tag",
            "verbatim",
            "input-missing",
        ],
        default=[],
        help=(
            "exit 1 if specified condition is detected (repeatable: filename, "
            "synonym, synonym-manual, synonym-generated, tag (includes excluded tags), "
            "verbatim, input-missing)"
        ),
    )

    p_links = sub.add_parser(
        "links",
        help="diagnose link reachability, zero-inbound concepts, and components",
    )
    p_links.add_argument("dir", help="wiki root directory")
    p_links.add_argument(
        "--from",
        dest="seeds",
        action="append",
        default=None,
        help="seed concept(s) to test reachability from (repeatable)",
    )
    p_links.add_argument(
        "--direction",
        choices=("out", "in", "both"),
        default="out",
        help="traversal direction for --from reachability (default: out)",
    )
    p_links.add_argument(
        "--include-admin",
        action="store_true",
        default=False,
        help="include admin/aggregate notes (BUILDLOG, SUMMARY, index)",
    )
    p_links.add_argument(
        "--no-admin",
        dest="include_admin",
        action="store_false",
        help="exclude admin/aggregate notes (default)",
    )
    p_links.add_argument("--json", action="store_true", help="output JSON result")

    p_export = sub.add_parser(
        "export",
        help="export one or more OKF KBs to a deterministic viewer JSON bundle",
    )
    p_export.add_argument("dirs", nargs="+", help="one or more KB root directories")
    p_export.add_argument("--out", default=None, help="output JSON file path (omit to print bundle to stdout)")
    p_export.add_argument(
        "--label",
        action="append",
        default=None,
        help="display label for each KB directory (repeatable, positional order)",
    )
    p_export.add_argument(
        "--cache-dir",
        action="append",
        default=None,
        help="additional offline source_verify cache directory (repeatable)",
    )
    p_export.add_argument(
        "--format-version",
        type=int,
        choices=list(EXPORT_FORMAT_VERSIONS),
        default=2,
        help="output schema version (1=prototype compatible, 2=first-class papers & sources; default: 2)",
    )
    p_export.add_argument(
        "--scope",
        choices=list(EXPORT_SCOPES),
        default="all",
        help="which collections to export (default: all)",
    )
    p_export.add_argument(
        "--exclude-tag",
        action="append",
        default=None,
        metavar="TAG",
        help="exclude concepts carrying TAG and scrub references (repeatable)",
    )
    p_export.add_argument(
        "--scrub-term",
        action="append",
        default=None,
        metavar="OLD=NEW",
        help="replace literal term OLD with NEW across exported strings (repeatable)",
    )
    p_export.add_argument(
        "--scrub-home-paths",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="scrub user home directory paths (default: enabled when excluding tags or scrubbing terms)",
    )
    p_export.add_argument("--json", action="store_true", help="output summary as JSON when --out is given")

    p_check_export = sub.add_parser(
        "check-export",
        help="verify an exported JSON bundle has no excluded tags, scrub terms, or home paths",
    )
    p_check_export.add_argument("file", help="exported JSON bundle file path")
    p_check_export.add_argument(
        "--exclude-tag",
        action="append",
        default=None,
        metavar="TAG",
        help="excluded tag to check for (repeatable)",
    )
    p_check_export.add_argument(
        "--scrub-term",
        action="append",
        default=None,
        metavar="OLD[=NEW]",
        help="scrub term OLD (or OLD=NEW); fails if OLD remains (repeatable)",
    )
    p_check_export.add_argument(
        "--scrub-home-paths",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="check for user home directory paths (default: enabled)",
    )
    p_check_export.add_argument("--json", action="store_true", help="output check result as JSON")

    p_claims = sub.add_parser(
        "claims",
        help="extract and deterministically sample numeric claims from concept notes",
    )
    p_claims.add_argument("dir", help="wiki root directory")
    p_claims.add_argument(
        "--sample",
        type=int,
        default=None,
        help="return N deterministically shuffled claims (default: all)",
    )
    p_claims.add_argument(
        "--seed",
        type=int,
        default=0,
        help="random seed for sampling (default: 0)",
    )
    p_claims.add_argument(
        "--note",
        action="append",
        default=None,
        help="filter by concept slug (repeatable)",
    )
    p_claims.add_argument(
        "--json",
        action="store_true",
        help="emit JSON (the default; kept for symmetry)",
    )

    p_conv = sub.add_parser(
        "convert-v03",
        help="deterministically convert legacy sources and verified_at to OKF v0.3",
    )
    p_conv.add_argument("dir", help="wiki root directory")
    p_conv.add_argument(
        "--write",
        action="store_true",
        help="apply changes in place (default: dry-run report only)",
    )
    p_conv.add_argument(
        "--verified-map",
        default=None,
        help="optional JSON mapping concept relative path -> list of {by, at} events",
    )
    p_conv.add_argument(
        "--check-lossless",
        action="store_true",
        help="exit non-zero if any converted source fails lossless verification",
    )
    p_conv.add_argument(
        "--normalize-tags",
        action="store_true",
        help="normalize frontmatter tags (: -> /, . -> -) skipping whole-KB collisions",
    )
    p_conv.add_argument("--json", action="store_true", help="output JSON report")

    p_stamp_gen = sub.add_parser(
        "stamp-generated",
        help="set generated {by, at} on named notes",
    )
    p_stamp_gen.add_argument("dir", help="wiki root directory")
    p_stamp_gen.add_argument("--by", required=True, help="producer actor (e.g. my-builder/1)")
    p_stamp_gen.add_argument("--at", default=None, help="ISO date or timestamp (default: today UTC)")
    p_stamp_gen.add_argument("notes", nargs="+", help="note paths relative to wiki root")
    p_stamp_gen.add_argument("--json", action="store_true", help="output JSON report")

    p_stamp_ver = sub.add_parser(
        "stamp-verified",
        help="append verified {by, at} event on named notes (idempotent)",
    )
    p_stamp_ver.add_argument("dir", help="wiki root directory")
    p_stamp_ver.add_argument("--by", required=True, help="auditor actor (e.g. process:my-audit)")
    p_stamp_ver.add_argument("--at", default=None, help="ISO date or timestamp (default: today UTC)")
    p_stamp_ver.add_argument("notes", nargs="+", help="note paths relative to wiki root")
    p_stamp_ver.add_argument("--json", action="store_true", help="output JSON report")

    p_history = sub.add_parser(
        "history",
        help="show chronological revision history for a note or claim ID",
    )
    p_history.add_argument("dir", help="wiki root directory")
    p_history.add_argument("target", help="note path or claim ID")
    p_history.add_argument("--db", default=None, help="SQLite database path")
    p_history.add_argument("--json", action="store_true", help="output JSON report")

    p_stubs = sub.add_parser(
        "stubs",
        help="list derived virtual stub targets referenced by relations[]",
    )
    p_stubs.add_argument("dir", help="wiki root directory")
    p_stubs.add_argument("--db", default=None, help="SQLite database path")
    p_stubs.add_argument("--limit", type=int, default=100)
    p_stubs.add_argument("--json", action="store_true", help="output JSON report")

    p_rel = sub.add_parser(
        "relations",
        help="query explicit, reconciled, and rule-expanded relations",
    )
    p_rel.add_argument("dir", help="wiki root directory")
    p_rel.add_argument("--from", dest="src", default=None, help="source node path")
    p_rel.add_argument("--to", dest="dst", default=None, help="target node path")
    p_rel.add_argument("--rel", default=None, help="relation name (aliases resolved)")
    p_rel.add_argument("--explicit-only", action="store_true",
                       help="disable inverse/symmetric/parent rule expansion")
    p_rel.add_argument("--include-stubs", action="store_true",
                       help="include virtual stub targets")
    p_rel.add_argument("--as-of", dest="as_of", default=None, metavar="TS",
                       help="recorded-time snapshot timestamp")
    p_rel.add_argument("--event-as-of", dest="event_as_of", default=None, metavar="T",
                       help="event-time upper bound")
    p_rel.add_argument("--strict-precision", action="store_true",
                       help="exclude coarse-precision overlapping event times")
    p_rel.add_argument("--exclude-unknown-time", action="store_true",
                       help="exclude edges with unknown (NULL) event time")
    p_rel.add_argument("--transitive", action="store_true",
                       help="enable bounded cycle-safe transitive expansion")
    p_rel.add_argument("--max-depth", type=int, default=3,
                       help="max transitive hop depth (default: 3, cap: 6)")
    p_rel.add_argument("--db", default=None, help="SQLite database path")
    p_rel.add_argument("--json", action="store_true", help="output JSON report")

    p_pulls = sub.add_parser(
        "pulls",
        help="list concepts and virtual stubs pulled by reference relations",
    )
    p_pulls.add_argument("dir", help="wiki root directory")
    p_pulls.add_argument("note", nargs="?", default=None, help="optional note filter")
    p_pulls.add_argument("--include-stubs", action="store_true", default=True,
                         help="include virtual stubs (default)")
    p_pulls.add_argument("--no-stubs", dest="include_stubs", action="store_false",
                         help="exclude virtual stubs")
    p_pulls.add_argument("--db", default=None, help="SQLite database path")
    p_pulls.add_argument("--json", action="store_true", help="output JSON report")

    p_suppress = sub.add_parser(
        "suppress",
        help="manage the maintenance suppression list (sidecar SQLite)",
    )
    suppress_sub = p_suppress.add_subparsers(dest="suppress_command", required=True)

    p_sup_list = suppress_sub.add_parser("list", help="list suppression entries")
    p_sup_list.add_argument("dir", help="wiki root directory")
    p_sup_list.add_argument("--kind", choices=list(CANDIDATE_KINDS), default=None)
    p_sup_list.add_argument(
        "--status", choices=("active", "expired", "all"), default="all"
    )
    p_sup_list.add_argument(
        "--maint-db", default=None, help="maintenance sidecar SQLite path"
    )
    p_sup_list.add_argument("--json", action="store_true", help="output JSON list")

    p_sup_add = suppress_sub.add_parser(
        "add", help="add or refresh a suppression entry"
    )
    p_sup_add.add_argument("dir", help="wiki root directory")
    p_sup_add.add_argument("candidate_key", help="canonical candidate key")
    p_sup_add.add_argument("--kind", choices=list(CANDIDATE_KINDS), required=True)
    p_sup_add.add_argument("--reason", required=True, help="rejection reason")
    ttl_group = p_sup_add.add_mutually_exclusive_group()
    ttl_group.add_argument(
        "--ttl-days", type=int, default=None, metavar="N",
        help="suppress for N days (default: 90 when no TTL/permanent/reeval flag)",
    )
    ttl_group.add_argument(
        "--permanent", action="store_true",
        help="suppress permanently (manual remove only)",
    )
    p_sup_add.add_argument(
        "--reeval-min-usage", type=int, default=None, metavar="N",
        help="resurface when usage count reaches N",
    )
    p_sup_add.add_argument(
        "--reeval-on-rules-change", action="store_true",
        help="resurface when okfkb-relations.yaml changes",
    )
    p_sup_add.add_argument(
        "--reeval-note", default=None, help="human-readable re-evaluation note"
    )
    p_sup_add.add_argument(
        "--evidence-hash", default=None,
        help="explicit SHA-256 evidence hash (skips auto-lookup)",
    )
    p_sup_add.add_argument(
        "--actor", default="operator", help="actor recorded on the entry"
    )
    p_sup_add.add_argument("--db", default=None, help="SQLite index database path")
    p_sup_add.add_argument(
        "--maint-db", default=None, help="maintenance sidecar SQLite path"
    )
    p_sup_add.add_argument("--json", action="store_true", help="output JSON entry")

    p_sup_rm = suppress_sub.add_parser("remove", help="remove a suppression entry")
    p_sup_rm.add_argument("dir", help="wiki root directory")
    p_sup_rm.add_argument("candidate_key", help="canonical candidate key")
    p_sup_rm.add_argument(
        "--maint-db", default=None, help="maintenance sidecar SQLite path"
    )
    p_sup_rm.add_argument("--json", action="store_true", help="output JSON result")

    p_sup_prune = suppress_sub.add_parser(
        "prune", help="preview or delete expired suppression entries"
    )
    p_sup_prune.add_argument("dir", help="wiki root directory")
    p_sup_prune.add_argument(
        "--apply", action="store_true",
        help="delete expired entries (default: dry-run preview)",
    )
    p_sup_prune.add_argument(
        "--maint-db", default=None, help="maintenance sidecar SQLite path"
    )
    p_sup_prune.add_argument("--json", action="store_true", help="output JSON result")

    p_maint = sub.add_parser(
        "maint-report",
        help="read-only maintenance folding candidate report",
    )
    p_maint.add_argument("dir", help="wiki root directory")
    p_maint.add_argument("--db", default=None, help="SQLite index database path")
    p_maint.add_argument(
        "--maint-db", default=None, help="maintenance sidecar SQLite path"
    )
    p_maint.add_argument(
        "--include-suppressed", action="store_true",
        help="include actively suppressed candidates in report sections",
    )
    p_maint.add_argument(
        "--correction-window-days", type=int, default=7,
        help="max recorded_at gap in days for correction candidate pairs (default: 7)",
    )
    p_maint.add_argument(
        "--promotion-threshold", type=int, default=3,
        help="reject_count threshold for promotion_candidates footer (default: 3)",
    )
    p_maint.add_argument(
        "--limit-per-section", type=int, default=50,
        help="max items emitted per section (summary keeps full counts; default: 50)",
    )
    p_maint.add_argument("--json", action="store_true", help="output JSON report")

    p_correct = sub.add_parser(
        "correct",
        help="generate, validate, and apply deterministic correction patches",
    )
    p_correct.add_argument("dir", help="wiki root directory")
    p_correct.add_argument(
        "note_path", nargs="?", default=None,
        help="relative .md note path (omit when using --spec or --history)",
    )
    old_group = p_correct.add_mutually_exclusive_group()
    old_group.add_argument("--old", default=None, help="exact target text to replace")
    old_group.add_argument("--old-file", default=None, help="read target text from file")
    new_group = p_correct.add_mutually_exclusive_group()
    new_group.add_argument("--new", default=None, help="replacement text")
    new_group.add_argument("--new-file", default=None, help="read replacement text from file")
    p_correct.add_argument("--spec", default=None, help="JSON spec file with edits[]")
    p_correct.add_argument("--reason", default=None, help="correction reason")
    p_correct.add_argument(
        "--dry-run", action="store_true",
        help="validate and emit unified diff without modifying files",
    )
    p_correct.add_argument(
        "--force-high-impact", action="store_true",
        help="allow applying corrections flagged as high_impact (CLI only)",
    )
    p_correct.add_argument(
        "--strict-provenance", action="store_true",
        help="promote provenance contradictions to errors during validation",
    )
    p_correct.add_argument(
        "--check-evidence", action="store_true",
        help="run evidence snapshot checks during validation",
    )
    p_correct.add_argument(
        "--evidence-dir", default=None,
        help="override evidence directory during validation",
    )
    p_correct.add_argument(
        "--no-rebuild-db", action="store_true",
        help="skip syncing existing derived index.sqlite3 after apply",
    )
    p_correct.add_argument("--db", default=None, help="SQLite index database path")
    p_correct.add_argument(
        "--maint-db", default=None, help="maintenance sidecar SQLite path"
    )
    p_correct.add_argument(
        "--commit", action="store_true",
        help="stage and commit only target file(s) after apply (CLI only)",
    )
    p_correct.add_argument(
        "--actor", default="operator", help="actor recorded in correction_records"
    )
    p_correct.add_argument(
        "--history", action="store_true",
        help="read-only listing of correction_records",
    )
    p_correct.add_argument(
        "--limit", type=int, default=50,
        help="max records returned by --history (default: 50)",
    )
    p_correct.add_argument(
        "--status", choices=list(CORRECTION_STATUSES), default=None,
        help="filter --history by status",
    )
    p_correct.add_argument(
        "--propagate-reaudit", action="store_true",
        help="flag dependent child notes with x-okfkb-needs-reaudit after apply",
    )
    p_correct.add_argument(
        "--reaudit-hops", type=int, default=1,
        help="reverse-link hop depth for --propagate-reaudit (default: 1, max: 3)",
    )
    p_correct.add_argument("--json", action="store_true", help="output JSON result")

    p_prop = sub.add_parser(
        "propagate-reaudit",
        help="flag dependent child notes with x-okfkb-needs-reaudit",
    )
    p_prop.add_argument("dir", help="wiki root directory")
    p_prop.add_argument("notes", nargs="+", help="parent note paths relative to wiki root")
    p_prop.add_argument("--reason", required=True, help="reason for re-audit")
    p_prop.add_argument("--at", default=None, help="ISO date or timestamp (default: today UTC)")
    p_prop.add_argument("--hops", type=int, default=1, help="reverse-link hop depth (1-3, default: 1)")
    p_prop.add_argument("--dry-run", action="store_true", help="preview without writing")
    p_prop.add_argument("--json", action="store_true", help="output JSON result")

    p_clear = sub.add_parser(
        "clear-reaudit",
        help="clear x-okfkb-needs-reaudit entries from notes",
    )
    p_clear.add_argument("dir", help="wiki root directory")
    p_clear.add_argument("notes", nargs="+", help="note paths relative to wiki root")
    p_clear.add_argument("--parent", default=None, help="only remove entries matching this parent path")
    p_clear.add_argument("--json", action="store_true", help="output JSON result")

    return parser


# -- backend helpers --------------------------------------------------------

def _add_qdrant_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--qdrant-url", default=os.environ.get(
            "QDRANT_URL", "http://localhost:6333"),
        help="Qdrant REST base URL (default: $QDRANT_URL or localhost:6333)")
    parser.add_argument(
        "--collection", default=os.environ.get("QDRANT_COLLECTION"),
        help="Qdrant collection (default: deterministic okf_<hash>)")
    parser.add_argument(
        "--qdrant-api-key", default=os.environ.get("QDRANT_API_KEY"),
        help="Qdrant api-key header (default: $QDRANT_API_KEY)")
    parser.add_argument(
        "--embedding-url", default=os.environ.get("OKF_EMBEDDING_URL"),
        help="OpenAI-compatible or Gemini embedding endpoint")
    parser.add_argument(
        "--embedding-model", default=os.environ.get("OKF_EMBEDDING_MODEL"),
        help="embedding model name")
    parser.add_argument(
        "--embedding-api-key",
        default=os.environ.get("OKF_EMBEDDING_API_KEY"),
        help="embedding API key (default: $OKF_EMBEDDING_API_KEY)")
    parser.add_argument(
        "--embedding-style", choices=("openai", "gemini"),
        default=os.environ.get("OKF_EMBEDDING_STYLE", "openai"),
        help="embedding request style (default: openai)")



if __name__ == "__main__":
    raise SystemExit(main())
