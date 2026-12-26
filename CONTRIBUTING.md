# Contributing

Issues and pull requests are welcome in English or Japanese. The README is
in English; detailed guides under `docs/` and most agent skills are in
Japanese.

## Development setup

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/chottokun/okf-kb-agent.git
cd okf-kb-agent
uv sync
```

## Test gates

All of these run offline and must pass before a change is merged (CI runs
the same set on Python 3.12, 3.13, and 3.14):

```bash
uv run python -W error::ResourceWarning -m unittest discover -s tests -q
uv run okf validate examples/wiki --strict-provenance
uv run okf index examples/wiki --check
uv run okf skills . --skills-dir .agents/skills --check --json
uv run python scripts/release_smoke.py
uv build --out-dir /tmp/okf-dist
uv run python scripts/check_dist.py /tmp/okf-dist
uv run python scripts/check_public_repo.py
```

## Guidelines

- Keep the core stdlib-first; optional features go behind extras and must
  fail closed (`BackendUnavailable`) when their infrastructure is absent.
- Tools return evidence, not judgment: severity, priority, and promotion
  decisions belong to the operator/harness layer, never baked into tool
  output or vocabularies.
- Storage location and sync/mirroring are operator choices. Do not add
  assumptions about a specific directory layout, cloud drive, scheduler,
  agent product, or knowledge-base name to the toolkit or the skills;
  document such setups as reference-architecture examples instead.
- Domain-specific tag vocabularies belong to each KB's configuration
  (for example `exclude_tags` in `<wiki>/synonyms.json`), not to library
  defaults.
- Never commit credentials, `.secrets/`, fetched raw data under
  `data/external/`, or real patent full text. Use synthetic examples.
- Add or update tests for behavior changes, and note user-visible changes
  in `CHANGELOG.md` under `[Unreleased]`.
