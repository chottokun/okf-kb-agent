# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
semantic versioning.

## [Unreleased]

### Added

- `okf export --format-version 3` extending exported concepts with
  `event_at`/`event_precision` (via `parse_event_at`), deterministic
  `recorded_at` (frontmatter only, epoch sentinel mapped to `null`),
  validated explicit `relations` (via `resolve_relation_target`, no `tags`),
  JSON-safe `attributes`, and an empty `extensions` envelope. Per-KB entries
  add `relation_rules` (preserving `disabled` and forwarding rule error
  diagnostics to `warnings`) and `stats.event_known`/`stats.relations` without
  mirroring `relation_rules` to bundle top level; v1/v2 outputs are unchanged.
- Hardened `export_filter` for v3 bundles: drop `concept.relations` entries
  targeting excluded slugs/patents without placeholders, recount
  `stats.event_known`/`stats.relations`, scrub and check dict keys
  (fail-closed `ValueError` on collision), restrict the `tags` scrub exemption
  to top-level concept/patent entries, and filter v3 per-concept warnings.
- Standalone static HTML visualization export (`okf_kb_agent.wiki.viz_export`)
  for reference pulls, explicit/inferred relations, virtual stub gaps, and
  the dual time axis. Refusal/exclusion/scrub policy is operator-supplied
  via arguments or an external policy config file; the CLI fails closed
  when no policy config is found unless `--allow-unconfigured` is passed.

### Changed

- Decomposed oversized modules across the package into cohesive internal
  submodules while preserving all public/test imports, lazy CLI/MCP loading,
  and mock patch targets:
  - `validate.py` -> `_validate_provenance.py`, `_validate_evidence.py`,
    and `validate.py` (orchestration facade).
  - `verify.py` -> `_verify_types.py`, `_verify_parsers.py`,
    `_verify_snapshots.py`, `_verify_ledgers.py`, and `verify.py`
    (`SourceVerifier` facade).
  - `cli.py` -> `_cli_scaffold.py`, `_cli_commands.py` (merging
    `_cli_commands_core.py` and `_cli_commands_ops.py` into
    `COMMAND_HANDLERS`), and `cli.py`.
  - `epo.py` -> `_epo_parsers.py`, `_epo_eps.py`, and `epo.py`.
  - `model.py` -> `_model_sources.py` and `model.py`.
  - `tooling.py` -> `_tooling_specs.py` and `tooling.py`.
  - `search.py` -> `_search_scoring.py` and `search.py`.
- Added dev-only `ruff` linting (`[dependency-groups].dev` in
  `pyproject.toml`, keeping runtime `dependencies = []`) covering `E`, `F`,
  `W`, and `B` rules; fixed all existing lint findings (unused imports/locals,
  missing `strict=` on `zip`, missing `raise ... from`, undefined type
  annotations) and wired `uv run ruff check src tests scripts` into CI and
  `CONTRIBUTING.md`.
- `export.py` now follows paginated section index pages (`index.md`,
  `index-2.md`, `index-3.md`, ...) in numeric order when ordering exported
  notes.
- P8 volatile-source freshness check in `validate_provenance` /
  `validate_wiki` is now disabled by default (removed hardcoded 1095-day
  threshold); callers opt in with `stale_days=N` /
  `okf validate --stale-days N`.
- Added `fail_on` parameter to `validate_wiki` and repeatable /
  comma-separated `--fail-on RULE` to `okf validate` (additive with
  `--strict-provenance`), rejecting unknown rule IDs clearly. Exported
  `KNOWN_VALIDATION_RULES` (`P1`-`P9`, `E1`-`E4`).
- `ContextResolver` now accepts `constraint_markers=None` to disable
  Gotchas constraint pruning (default behavior unchanged). Documented
  `SCOPE_WEIGHTS`, Gotchas pruning, Pattern A's `0.8x` inflectional-stem
  factor, and `pattern_for` thresholds as legacy/opt-in heuristics in
  `docs/design_rationales.md` and module docstrings.
- Unified OKF v0.3 `sources` mapping conversion into
  `okf_kb_agent.wiki.model` (`source_entry_from_mapping` and
  `coerce_source_entry`, with `normalize_id` controlling verbatim vs.
  legacy-normalized IDs), reused by both `validate.py` and `export.py`
  while preserving existing private wrapper names.
- `export_kb` now includes notes from all non-special sections (not only
  `concepts/` and `patents/`), adds `rel`, `section`, `generated`, and
  `verified` fields to exported concept objects (retaining legacy
  `verified_at`), and resolves cross-section links by relative path.
- `okf validate --check-evidence` without `--evidence-dir` now prefers
  `<wiki>/evidence` when it exists and falls back to `DEFAULT_CACHE_DIR`,
  matching `okf export`; updated CLI help and skill docs accordingly.
- `wiki_stats` basis counts now cover all `BASIS_VALUES` (including
  `ops-record`), counting only missing or unknown values under
  `undeclared`; `okf stats` text output prints every basis bucket.
- `write_indexes` now removes stale generated `index*.md` pages (bearing
  the generator marker and absent from the planned set) so
  `okf index` followed by `okf index --check` passes after section
  removal or shrink without deleting non-generated files.
- `okf validate --check-evidence` now verifies `sha256` digests for normal
  URL snapshots using the same `[E1]` `missing_sha256` / `sha256_mismatch`
  checks as explicit-snapshot and arXiv evidence (via shared
  `_check_evidence_sha256`).
- `okf verify-source` now returns `status="mismatch"` (content failure)
  rather than `status="unverified"` (infrastructure failure) when a requested
  claim does not match, aligning `_evaluate_checks()` with the
  `source-verify` skill contract. PDF snapshots whose text extraction fails
  without the optional PDF dependency still report `status="unverified"`.
- `claim_matches` in `okf verify-source` now preserves signs (`-` / `+`) so
  `"-10"` does not match `"10"` and uses token/boundary-aware matching so
  numeric claims do not match substrings of larger integers or decimals
  (e.g. `"5"` vs `"50"` or `"1.5"`, `"10"` vs `"100"` or `"10.5"`).
- Synonym tag exclusion is domain-neutral by default: only structural tags
  are excluded unless a KB lists its own broad domain tags under
  `exclude_tags` in `<wiki>/synonyms.json` (preserved by `sync-synonyms`,
  or set with the repeatable `--exclude-tag` option).
- Skills and docs no longer assume a specific storage layout, sync
  mechanism, scheduler, agent product, or knowledge-base name; such setups
  are documented as reference-architecture examples, and the harness layer
  is defined in the README. The prototype viewer exporter script moved out
  of the repository (`okf export` is the supported path), and
  `scripts/run_batch.sh` no longer defaults to a specific model.
- Decoupled `scripts/run_batch.sh` from any specific agent CLI: callers
  must supply an explicit command after `--` or via `RUN_BATCH_CMD`
  (`--model` and `--prompt-file` are optional generic template variables),
  probes run only when `RUN_BATCH_PROBE_CMD` / `--probe-cmd` is set, and
  error detection is configurable via `RUN_BATCH_ERROR_PATTERN` /
  `--error-pattern` (default case-insensitive `(rate limit|quota|429)`).
  Updated `kb-batch-discipline` to separate the resumability/exit-marker
  contract from the reference directory/file layout.
- Updated `.github/workflows/ci.yml` to run demo validation with
  `--strict-provenance` and added an `okf export` smoke step verifying
  `stats.total_notes` matches `okf stats --json` `concept_count` (keeping
  lightweight `compileall` + `check_public_repo.py` linting without adding
  dependencies).
- Generalized skill directory discovery constants in `wiki/cli.py`
  (`DEFAULT_SKILL_DIRS = (".agents/skills",)` primary;
  `LEGACY_SKILL_DIRS = (".opencode/skills",)` documented as backward
  compatibility) and updated docs/README examples accordingly.

### Added

- `VerificationChecks.claims_checked` (`bool`, default `False`) and
  `VerificationChecks.content_available` (`bool | None`, default `None`) in
  `okf verify-source` JSON output to separate source existence checks from
  claim verification.

- `computational-screening` is a known source kind (P7 no longer warns on
  it); it is not a web source kind, so P6 retrieved-date checks do not
  apply to it.
- `SECURITY.md`, `CONTRIBUTING.md`, issue/PR templates, and `.env.example`.

## [0.3.0] - 2026-12-26

### Added

- Apache-2.0 `LICENSE` file and matching `pyproject.toml` license metadata.
- OKF v0.3 format throughout (`OKF_FORMAT_VERSION = "0.3"`): `sources` entries
  with `resource`, `generated {by, at}` / `verified [{by, at}]` separation,
  and `x-okfkb-*` extension keys.

- `okf neighbors` CLI command and MCP `okf_neighbors` tool (`WikiGraph.neighbors()`),
  providing deterministic unweighted BFS neighbor discovery (`hop` asc ->
  `shortest_paths` desc -> `concept_id` asc) with traversal `path`,
  `link_contexts`, explicit missing-anchor responses (`found: false`), and
  clamped `hops` (default 1, max 3) / `top_n` (default 10, max 50) metadata.
- `.agents/skills/kb-search/SKILL.md` documenting the iterative KB retrieval
  discipline (anchor acquisition, `hops`/`top_n` judgment, path and
  link-context reading, and growth-candidate handoff to `kb-intake`), referenced
  from `.agents/skills/okf-wiki/SKILL.md`.
- Informational `outgoing_links` and `backlinks` fields on search hits in
  `okf search --json` and MCP `okf_search`, reporting the number of distinct
  internal notes linked to and from in the same KB without affecting scoring,
  ranking, or breakdown totals.

### Changed

- Deferred heavy top-level imports in `wiki/cli.py`, `wiki/tooling.py`,
  `wiki/validate.py`, and `wiki/export.py` using PEP 562 (`__getattr__` /
  `__dir__`), moving shared export constants to `wiki/model.py` and unifying
  package error handling under `_common.OkfError`. Initial `okf_kb_agent.*`
  module loads dropped from 21 to 6 for `okf_kb_agent.wiki.cli` and from 14 to
  5 for `okf_kb_agent.wiki.mcp_server`.
- Extended `_common._atomic_write` to accept `str | bytes`, use PID-scoped
  temporary filenames (`.{name}.{pid}.tmp`), and clean up failed writes in a
  `finally` block; removed duplicate atomic-write helpers in
  `wiki/evolution.py` and `wiki/verify.py` (keeping `_atomic_write_bytes` as a
  compatibility alias).
- Unified the remaining inline `.tmp` atomic-write implementations in
  `wiki/index.py`, `wiki/model.py`, `wiki/onnx_backend.py`, and
  `wiki/synonyms.py` onto `_common._atomic_write`, and made `UsptoError` and
  `BulkError` inherit from `_common.OkfError`.
- Extended `SQLiteSearchBackend.search()` (Pattern B) to honour explicit
  `AND`/`OR` boolean operators (without treating standalone operator tokens as
  search terms) and `include_admin`/`doc_type`/`scope` filters aligned with
  Pattern A, and documented backend capabilities in `okf search`/`context`
  `--backend` help.

### Fixed

- `okf validate` now rejects invalid YAML flow scalars in frontmatter (e.g.
  unquoted `[XX]` inside flow sequences) and resolves links inside generated
  index pages; `okf export` counts Patent-typed concept notes in patent
  statistics.

- Fixed variable shadowing in `_common._safe_name` where non-ASCII-only inputs
  hashed the emptied string (`da39a3ee5e6b`) instead of the original input,
  preventing cache-key collisions across non-ASCII queries.
- Made `tests/test_run_batch.py` resilient on systems with `noexec`-mounted
  `/tmp` by probing tempdir executability in `_executable_tempdir()` and
  falling back to `.pytest_cache/`.

## [0.2.0] - 2026-11-02

### Added

- OKF v0.2 Markdown knowledge base with progressive-disclosure indexes,
  heading-weighted traversal, Gotchas-filtered context resolution and relative
  Markdown links as the canonical relationship format.
- Pattern B SQLite FTS5 search backend with incremental sync and an
  adjacency-list edge table.
- Opt-in Pattern C adapters for ONNX Runtime, Qdrant and HTTP/Gemma embeddings;
  unavailable optional infrastructure fails closed with `BackendUnavailable`.
- EPO OPS client with cache-first access, cross-process fair-use spacing,
  bounded search results and token caching.
- USPTO Open Data Portal client and bulk-download helpers.
- MCP stdio and HTTP transports with a minimal stateless single-event SSE
  endpoint, bearer authentication, loopback defaults and `/health`.
- Bounded synonym expansion and offline synonym evaluation.
- Deterministic EvolutionLoop clustering, skill drafts, non-destructive
  `--propose` review files and explicit `--force` refresh.
- Release gates: offline smoke test, wheel/sdist content inspection, secret
  boundary checks, a public-release guard and a Python 3.12/3.13/3.14 CI
  matrix.
- Synthetic `examples/wiki` data with no real EPO patent content, plus a
  documented public-release audit.

### Changed

- Minimum supported Python is now **3.12**; Python 3.14 is the recommended
  development and runtime version.
- CI treats `ResourceWarning` as an error and verifies cleanup of SQLite
  connections and HTTP responses.
- The private reuse bundle is explicitly separated from public wheel/sdist
  artifacts; `.secrets/` and `data/external/` are never included in builds.

### Known limitations

- USPTO-to-OKF automatic ingestion is not connected.
- Real Qdrant, Gemma/HTTP embedding and ONNX model deployments are not bundled
  or exercised by CI.
- MCP HTTP does not implement multi-session SSE, OAuth, audit logging or rate
  limiting.
- EvolutionLoop does not perform automatic LLM mutation or skill merging.
