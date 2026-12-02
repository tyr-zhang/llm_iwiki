# Changelog

[English](CHANGELOG.md) · [简体中文](CHANGELOG.zh-CN.md)

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/) once it reaches 1.0.

## [Unreleased]

### Added

- Credentials are stored in the system keychain through `iwiki auth set|status|delete`. Environment variables remain as a fallback.
- `iwiki auth set` accepts common short spellings (`BASE_URL`, `API_KEY`) and validates the value when it is stored: a base URL must be a full `http(s)://` URL, and a stray space in a pasted key is refused at entry rather than surfacing later as an auth error.
- `iwiki sync` reads new and changed files from folders kept in sync by a cloud-drive client, read-only, with `--dry-run`.
- The `iwiki` command is installed with `uv tool install --editable .`, so commands no longer need `uv run`.
- Source library API and reversible source withdrawal: a preview, then one
  commit that drafts or deletes only the pages a source alone supports.
- Per-page update judgements: the analyst gives `update` or `unchanged` for each
  related existing page, and an unjudged page is raised for review.
- Token authentication for the web API. Binding to a non-loopback address
  requires `--token` or `IWIKI_TOKEN`.
- Budget warning in the cost panel when model prices are not configured.

### Changed

- The diff review stylesheet is bundled instead of loaded from a CDN.
- An ingest in which any planned page failed to write is reported as `partial`
  and is never merged automatically.
- A withdrawn source is refused by ingest until it is re-ingested with `--force`.
- Documentation is now English-first, with Chinese counterparts.

### Fixed

- Ingesting a file whose name folds to nothing in ASCII (for example Chinese names) overwrote earlier sources in `raw/`. Names now derive from the content hash when the readable part is empty.
- A dry run could write when the plan was routine, because the approval gate
  was only consulted for risky plans.
- Wikilinks in CLI answers and lint check names were swallowed by Rich markup.
- Spans were exported to a hosted collector whenever a model was configured.
- Planned typed edges could point at pages that were never written.

## [0.1.0] - 2026-12-01

First public version. Initial implementation of the design in `docs/design.md`.

### Added

- Three-layer knowledge base: human-owned `raw/`, agent-owned `wiki/`, and a
  shared `schema/` rulebook, all in a git repository.
- Deterministic ingest pipeline: normalise, analyse, approve, edit per page,
  reconcile. Each ingest is a branch and a commit.
- Query with index-first navigation and mechanically verified citations.
- Lint in two tiers: free structural checks and model-based semantic checks,
  with a whitelist of automatic fixes.
- Derived SQLite index, rebuildable from Markdown at any time.
- Command-line interface and a FastAPI web app with a React frontend.
- Offline test suite driven by a fake model provider, and a live test suite.

### Known limitations

See the *Known limitations* section of the README.
