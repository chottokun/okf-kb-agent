## Summary

## Test gates

- [ ] `uv run ruff check src tests scripts`
- [ ] `uv run python -W error::ResourceWarning -m unittest discover -s tests -q`
- [ ] `uv run okf validate examples/wiki --strict-provenance`
- [ ] `uv run okf index examples/wiki --check`
- [ ] `uv run python scripts/check_public_repo.py`
- [ ] CHANGELOG updated under `[Unreleased]` (user-visible changes)

## Notes

No credentials, fetched raw data, or real patent full text included.
