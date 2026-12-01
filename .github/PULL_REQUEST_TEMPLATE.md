## Summary

<!-- What changed, and why. A few sentences. -->

## How it was verified

<!-- Commands you ran and what they showed. -->

- [ ] `uv run pytest` passes
- [ ] `uv run ruff check src tests` passes
- [ ] Tests added or updated for any behaviour change
- [ ] `cd frontend && npm run build` passes, if the frontend changed

## Ground rules

- [ ] Provenance is still checked mechanically
- [ ] `raw/` and `schema/` are still not writable by agents
- [ ] Fixed orchestration stays in code, not in a model's choice
- [ ] Anything new in `.iwiki/` can be rebuilt from Markdown
- [ ] No secrets or personal data in code, tests, or docs

## Documentation

- [ ] English documentation updated (or no user-facing change)
- [ ] Chinese counterpart updated (`*.zh-CN.md`), or an issue is open to track it
- [ ] `CHANGELOG.md` and `CHANGELOG.zh-CN.md` updated under *Unreleased*, for user-visible changes
