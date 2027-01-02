"""OKF v0.3 Markdown knowledge base (Pattern A/B, optional Pattern C)."""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .context import ContextBundle, ContextResolver
    from .correction import (
        CorrectionError,
        apply_correction,
        assess_correction_impact,
        list_correction_records,
    )
    from .embeddings import GemmaEmbedder, HttpEmbedder
    from .evolution import (
        FlowCluster,
        FlowRecord,
        analyse_flows,
        apply_cluster,
        load_history,
        propose_cluster,
        render_proposal,
        render_skill,
    )
    from .frontmatter import (
        FrontmatterError,
        dump_document,
        parse_frontmatter,
        parse_yaml_mapping,
    )
    from .graph import Edge, TraversalHit, WikiGraph, build_graph
    from .index import plan_indexes, stale_indexes, write_indexes
    from .maintenance import (
        build_maintenance_report,
        collect_unfiltered_candidates,
        find_candidate_evidence,
    )
    from .suppression import (
        SuppressionEntry,
        SuppressionStore,
        compute_evidence_hash,
        evaluate_suppression,
        make_candidate_key,
    )
    from .model import (
        SCOPE_WEIGHTS,
        Concept,
        Link,
        Section,
        extract_links,
        extract_sections,
        find_wikilinks,
        iter_concepts,
        load_concept,
        parse_event_at,
        resolve_relation_target,
        scope_from_heading,
        scope_of,
        validate_meta,
        write_concept,
    )
    from .onnx_backend import MicroOnnxBackend
    from .qdrant_backend import QdrantBackend
    from .search import (
        BackendUnavailable,
        LocalSearchBackend,
        SearchHit,
        get_backend,
        pattern_for,
    )
    from .relations_engine import (
        concept_pulls,
        dedup_and_merge_relations,
        expand_transitive,
        query_relations,
    )
    from .relations_rules import (
        EffectiveRule,
        RelationRuleSet,
        RuleDiagnostic,
        load_relation_rules,
    )
    from .sqlite_backend import SQLiteSearchBackend
    from .temporal_query import claim_history, search_claims
    from .time_axis import (
        EventTime,
        compare_event_time,
        extract_recorded_at,
        match_event_as_of,
        match_event_range,
        normalize_recorded_at,
        parse_event_time,
    )
    from .synonyms import (
        ExpandedSearchBackend,
        SynonymIndex,
        evaluate_synonyms,
        load_eval_queries,
    )
    from .domain_config import (
        ChemicalCompositionExtension,
        ChemicalVocab,
        DomainConfig,
        DomainDiagnostic,
        load_builtin_chemical_vocab,
        load_domain_config,
    )
    from .validate import ValidationReport, validate_domain_config_file, validate_wiki
    from .verify import (
        ClassifiedTarget,
        EvidenceRecord,
        SourceApiError,
        SourceMetadata,
        SourceOfflineError,
        SourceRateLimitError,
        SourceVerifier,
        SourceVerifyError,
        VerificationChecks,
        VerificationResult,
        classify_target,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "BackendUnavailable": (".search", "BackendUnavailable"),
    "ChemicalCompositionExtension": (".domain_config", "ChemicalCompositionExtension"),
    "ChemicalVocab": (".domain_config", "ChemicalVocab"),
    "ClassifiedTarget": (".verify", "ClassifiedTarget"),
    "Concept": (".model", "Concept"),
    "ContextBundle": (".context", "ContextBundle"),
    "ContextResolver": (".context", "ContextResolver"),
    "CorrectionError": (".correction", "CorrectionError"),
    "DomainConfig": (".domain_config", "DomainConfig"),
    "DomainDiagnostic": (".domain_config", "DomainDiagnostic"),
    "Edge": (".graph", "Edge"),
    "EffectiveRule": (".relations_rules", "EffectiveRule"),
    "EventTime": (".time_axis", "EventTime"),
    "EvidenceRecord": (".verify", "EvidenceRecord"),
    "ExpandedSearchBackend": (".synonyms", "ExpandedSearchBackend"),
    "FlowCluster": (".evolution", "FlowCluster"),
    "FlowRecord": (".evolution", "FlowRecord"),
    "FrontmatterError": (".frontmatter", "FrontmatterError"),
    "GemmaEmbedder": (".embeddings", "GemmaEmbedder"),
    "HttpEmbedder": (".embeddings", "HttpEmbedder"),
    "Link": (".model", "Link"),
    "LocalSearchBackend": (".search", "LocalSearchBackend"),
    "MicroOnnxBackend": (".onnx_backend", "MicroOnnxBackend"),
    "QdrantBackend": (".qdrant_backend", "QdrantBackend"),
    "RelationRuleSet": (".relations_rules", "RelationRuleSet"),
    "RuleDiagnostic": (".relations_rules", "RuleDiagnostic"),
    "SCOPE_WEIGHTS": (".model", "SCOPE_WEIGHTS"),
    "SQLiteSearchBackend": (".sqlite_backend", "SQLiteSearchBackend"),
    "SearchHit": (".search", "SearchHit"),
    "Section": (".model", "Section"),
    "SourceApiError": (".verify", "SourceApiError"),
    "SourceMetadata": (".verify", "SourceMetadata"),
    "SourceOfflineError": (".verify", "SourceOfflineError"),
    "SourceRateLimitError": (".verify", "SourceRateLimitError"),
    "SourceVerifier": (".verify", "SourceVerifier"),
    "SourceVerifyError": (".verify", "SourceVerifyError"),
    "SuppressionEntry": (".suppression", "SuppressionEntry"),
    "SuppressionStore": (".suppression", "SuppressionStore"),
    "SynonymIndex": (".synonyms", "SynonymIndex"),
    "TraversalHit": (".graph", "TraversalHit"),
    "ValidationReport": (".validate", "ValidationReport"),
    "VerificationChecks": (".verify", "VerificationChecks"),
    "VerificationResult": (".verify", "VerificationResult"),
    "WikiGraph": (".graph", "WikiGraph"),
    "analyse_flows": (".evolution", "analyse_flows"),
    "apply_cluster": (".evolution", "apply_cluster"),
    "apply_correction": (".correction", "apply_correction"),
    "assess_correction_impact": (".correction", "assess_correction_impact"),
    "build_graph": (".graph", "build_graph"),
    "build_maintenance_report": (".maintenance", "build_maintenance_report"),
    "classify_target": (".verify", "classify_target"),
    "claim_history": (".temporal_query", "claim_history"),
    "collect_unfiltered_candidates": (".maintenance", "collect_unfiltered_candidates"),
    "compare_event_time": (".time_axis", "compare_event_time"),
    "compute_evidence_hash": (".suppression", "compute_evidence_hash"),
    "concept_pulls": (".relations_engine", "concept_pulls"),
    "dedup_and_merge_relations": (".relations_engine", "dedup_and_merge_relations"),
    "dump_document": (".frontmatter", "dump_document"),
    "evaluate_suppression": (".suppression", "evaluate_suppression"),
    "evaluate_synonyms": (".synonyms", "evaluate_synonyms"),
    "expand_transitive": (".relations_engine", "expand_transitive"),
    "extract_links": (".model", "extract_links"),
    "extract_recorded_at": (".time_axis", "extract_recorded_at"),
    "extract_sections": (".model", "extract_sections"),
    "find_candidate_evidence": (".maintenance", "find_candidate_evidence"),
    "find_wikilinks": (".model", "find_wikilinks"),
    "get_backend": (".search", "get_backend"),
    "iter_concepts": (".model", "iter_concepts"),
    "list_correction_records": (".correction", "list_correction_records"),
    "load_builtin_chemical_vocab": (".domain_config", "load_builtin_chemical_vocab"),
    "load_concept": (".model", "load_concept"),
    "load_domain_config": (".domain_config", "load_domain_config"),
    "load_eval_queries": (".synonyms", "load_eval_queries"),
    "load_history": (".evolution", "load_history"),
    "load_relation_rules": (".relations_rules", "load_relation_rules"),
    "make_candidate_key": (".suppression", "make_candidate_key"),
    "match_event_as_of": (".time_axis", "match_event_as_of"),
    "match_event_range": (".time_axis", "match_event_range"),
    "normalize_recorded_at": (".time_axis", "normalize_recorded_at"),
    "parse_event_at": (".model", "parse_event_at"),
    "parse_event_time": (".time_axis", "parse_event_time"),
    "parse_frontmatter": (".frontmatter", "parse_frontmatter"),
    "parse_yaml_mapping": (".frontmatter", "parse_yaml_mapping"),
    "pattern_for": (".search", "pattern_for"),
    "plan_indexes": (".index", "plan_indexes"),
    "propose_cluster": (".evolution", "propose_cluster"),
    "query_relations": (".relations_engine", "query_relations"),
    "render_proposal": (".evolution", "render_proposal"),
    "render_skill": (".evolution", "render_skill"),
    "resolve_relation_target": (".model", "resolve_relation_target"),
    "scope_from_heading": (".model", "scope_from_heading"),
    "scope_of": (".model", "scope_of"),
    "search_claims": (".temporal_query", "search_claims"),
    "stale_indexes": (".index", "stale_indexes"),
    "validate_domain_config_file": (".validate", "validate_domain_config_file"),
    "validate_meta": (".model", "validate_meta"),
    "validate_wiki": (".validate", "validate_wiki"),
    "write_concept": (".model", "write_concept"),
    "write_indexes": (".index", "write_indexes"),
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name, __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
