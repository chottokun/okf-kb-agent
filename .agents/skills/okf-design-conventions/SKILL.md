---
name: OKF Design Conventions
description: Apply the settled OKF design conventions — controlled value domains, OKF v0.3 sources/generated/verified, freshness by verified events and deprecation, KB-internal evidence, two-tier tags and tag normalization, version grounding, cross-KB references, correct gate invocations, and skill file layout — when designing a KB, adding controlled values, or running validation gates.
trigger_conditions:
  - design conventions
  - 設計規約
  - new KB design
  - 新規KB設計
  - basis value
  - 値域
  - evidence layout
  - freshness rule
  - tag tiers
---

# OKF Design Conventions

## Purpose & Scope

These conventions were decided and measured across several production
knowledge bases of different profiles. Read this skill before
designing a new KB, adding a controlled value (basis, source kind, Tier A tag),
placing evidence, or running closing gates. The conventions state where
judgement lives; they do not replace the workflow skills (okf-wiki for note
mechanics, kb-batch-discipline for batch execution, source-verify for web
snapshots).

## 1. Controlled Value Domains (basis, source kinds)

- `basis` and source `kind` are contract fields. ADDING a value deliberately is
  legitimate extension (for example basis `ops-record` and source kind
  `ops-record`). Spelling drift across notes is never tolerated.
- Tools report unknown values as facts: unknown basis → `[P9]` warning,
  unknown source kind → `[P7]` warning. Whether an unknown value fails a run is
  the CALLER's decision (`--strict-provenance` escalates P9; candidate-check
  uses `--fail-on <kind>`). Severity is never baked into the vocabulary or the
  tool.
- Standing principle: a value carries no intrinsic weight; weight belongs to
  the decision layer (skill / owner). See the AGENTS.md convention
  「事実に重みを焼き込まない」.

## 2. OKF v0.3 Format, Freshness & Provenance (`generated` / `verified` / `deprecated`)

- **House format is OKF v0.3**:
  - Root `index.md` declares `okf_version: "0.3"` and bundle `license: Apache-2.0`.
  - `sources` are entry mappings with fixed key order for stable diffs: `id`, `resource`, optional `title`, and extension keys (`x-okfkb-kind`, `x-okfkb-issued`, `x-okfkb-retrieved`, `x-okfkb-via`, `x-okfkb-genre`, and any other attributes as `x-okfkb-*`).
  - **Standing decision**: the extension key prefix `x-okfkb-` (producer `okf-kb-agent`) is **FIXED** and must never change.
  - `id` derivation: lowercase and sanitize non-`[a-z0-9._-]` runs to `-` (strip leading/trailing `-`); `preprint` arXiv → `arxiv-<id>`, `paper` DOI → `doi-<doi>`, `patent-*` → `patent-<subkind>-<pub>` (always include subkind), web → `web-<host-path-slug>` (append `sha256[:8]` of full URL if query present or slug > 48 chars), `ops-record`/`local-file` → `snapshot` value or slug; append `-2`, `-3` on intra-note collision.
- **Provenance & verification (`generated` / `verified`)**:
  - Builders record `generated: {by, at}` (e.g. `my-builder/1`).
  - Verification is an events list `verified: [{by, at}]` (e.g. `process:<audit-job>`, `human:<actor>`).
  - Trust tiers are computed by consumers from `verified` and `generated`, **never stored** in notes.
  - Legacy `verified_at` survives only as `x-okfkb-verified-at` after conversion when unbacked by an audit record.
- **Freshness**:
  - Freshness is two facts: `verified` events (when the note was last confirmed against its source) and a `deprecated` judgement when an item is superseded.
  - No age threshold ("stale after N days") is ever baked into a tool or a gate. Readers judge staleness from the verification dates plus the deprecation mark.
  - A superseded item is marked `deprecated` and kept visible; it is never silently rewritten as if it had always been current.
  - When a note's verification is refreshed, refresh its evidence snapshot in the same pass (snapshot drift is recorded in the note's history memo).

## 3. Evidence Layout (KB-internal, self-contained)

- Snapshots live inside the KB: `<wiki>/evidence/snapshots/<key>.txt` with a
  `<key>.meta.json` sidecar (sha256; for record snapshots also source_path,
  section, copied_at; orphan_reason whenever unreferenced).
- Snapshot bodies are NEVER `.md`: `okf validate` recursively reads every
  `.md` under a KB root as a note, so a `.md` snapshot becomes a structural
  error. Use `.txt`.
- `check-evidence` must ALWAYS receive the target KB's `--evidence-dir`
  explicitly. Without it, the tool defaults to `data/external/source_verify`
  relative to the CWD and silently audits the wrong cache — a measured
  failure mode in which every ops-record source reported `[E1]` missing
  against another KB's cache.
- Evidence placement patterns (choose per KB, record the choice):
  - **(A) KB-internal (recommended default)**: snapshots live in
    `<wiki>/evidence/`; the KB is self-contained and portable.
  - **(B) Shared cache**: several KBs share one cache directory (for
    example `data/external/source_verify`); every gate invocation must pass
    that path explicitly via `--evidence-dir`.

## 4. Two-Tier Tags & Tag Normalization

- Tier A (canonical; no drift; additions are deliberate extensions only): tags
  carrying synonym / ownership / aggregation meaning — manual synonym-group
  words, title-derived abbreviations and formal variants, the concept slug
  itself, explicit `tier_a_tags`, and namespaced classification tags such as
  `strand/<name>` in a paper-centric KB.
- Tier B: free descriptive tags; variation is acceptable. **Avoid standalone generic category words** (e.g. `エージェント`, `検索`, `推論` in Japanese/bi-gram-indexed KBs) because tags receive high field weight (15 pts per matched token/bi-gram) and generic tags can hijack Top-1 search rankings from existing sibling concepts; prefer specific method, system, or mechanism names instead.
- **Tag normalization rule**:
  - Namespace separator is `/` — colons (`:`) are not used in tags (`strand:agents` → `strand/agents`).
  - Dots (`.`) in tags become hyphens (`-`) (`DeepSeek-V3.2` → `DeepSeek-V3-2`).
  - Letter case of names is preserved; no spaces.
  - A normalization collision is escalated to a human, never auto-resolved.
- Tag collisions are facts reported for post-batch cleanup (see
  kb-batch-discipline); they are never selection-time failures and are never
  silenced at write time.

## 5. Grounding to the Version Read

- Claims ground to the version actually read: arXiv → ID + version number;
  when a conference version exists it is canonical and the difference from the
  arXiv version is noted in the history memo; repositories → name the
  release/commit whenever a claim depends on it; web sources →
  `x-okfkb-retrieved` date is mandatory (P6).
- Living canonical documents (e.g. an operational runbook) are
  the current procedure; the snapshot in `evidence/` is the record of what was
  grounded at copy time. Drift between them is recorded, not hidden.

## 6. Cross-KB References

- Reference another KB's concept by explicit slug mention (plus a `sources`
  entry where grounding requires it), never by relative Markdown link:
  cross-KB links sit outside index / link checking and break silently.

## 7. Gate Invocation Quick Reference

| Evidence pattern | validate with evidence | index |
| :--- | :--- | :--- |
| (A) KB-internal `evidence/` | `uv run okf validate <wiki> --strict-provenance --check-evidence --evidence-dir <wiki>/evidence` (ops-record sources resolve into `<wiki>/evidence/snapshots/` and are sha256-verified as `[E1]`; `verify-source` outputs are directed into the KB's own evidence dir) | `uv run okf index <wiki>` then `uv run okf index <wiki> --check` |
| (B) Shared cache | `uv run okf validate <wiki> --strict-provenance --check-evidence --evidence-dir <shared-cache-dir>` with the shared path spelled out on every invocation | same |

- Pass criteria (all types): validate exits 0 with 0 errors and 0 unexplained
  orphans; `index --check` exits 0.
- Run gates on a low-latency local working directory, not over a
  cloud-drive mirror mount (cold validate over such a mount has been
  measured at ~100–350 s vs <1 s local; if a mount must be used, run
  detached and poll the log). Storage location is the operator's choice;
  sync/mirroring is an optional harness-layer concern.

## 8. Skill File Layout (SKILL.md summary, detail in references/)

- A skill's SKILL.md carries the operative summary and pointers; detailed
  profiles and other long reference text live in the skill folder's
  `references/` subdirectory, templates in `templates/`. Readers enter via
  SKILL.md and follow its pointers.
- Where a test enforces a line cap on SKILL.md (kb-batch-discipline:
  ≤ 200 lines, `tests/test_okf_candidate.py` U4), the split is strict:
  never raise the cap or compress substance away to fit detail in — move
  the detail to `references/` instead.
- Files under `references/` / `templates/` are not skills: skill discovery
  reads SKILL.md files only, so the split never changes the skill count
  (for example the paper-centric profile of kb-batch-discipline).

## 9. Reading Skill and Reference Files by Exact Path

- When a task names skill or reference files (a skill's SKILL.md, its
  `references/` files), read them by their exact paths inside the repository
  being worked on. Do not search the filesystem for them: sibling worktrees
  and stale clones can hold older versions of the same skill, and a search
  may silently pick up the wrong copy.
- If a named exact path does not exist, report that fact and continue with
  the instructions at hand instead of hunting for the file elsewhere.

## Verification

```bash
uv run okf skills . --check --json
```

(expect `"ok": true`.)

> **Writing convention**: Keep public-repo docs and skills environment-neutral — no local/home paths, specific KB names, hostnames, personal names, or required operational topologies. Label concrete setups as examples; site-specific details belong in the harness layer or operations records.
