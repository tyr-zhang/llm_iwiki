# Changelog

[English](CHANGELOG.md) · [简体中文](CHANGELOG.zh-CN.md)

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/) once it reaches 1.0.

## [Unreleased]

### Added

- **Code repositories are a source kind, with a codegraph.** `iwiki ingest <repo-dir>` snapshots a git repository (or a directory containing recognized code files) byte-for-byte into `raw/code/<name>/` — one manifest record per repository — and extracts a deterministic codegraph (never a model): files, Python symbols with qualified names and definition lines, and exactly two edge kinds, `defines` and intra-repo `imports`. Cross-file call graphs and dynamic imports are heuristics in disguise, so they are not extracted. The analyst reads a codegraph digest instead of file text and is told to `read_raw` the real file before citing; the injection screen screens the digest (docstrings and comments are where planted injection lives). Citations use the existing `file#L12-L40` anchors, so provenance verification is unchanged.
- The web workbench's own ingest path works for repositories: the preview's path is the snapshot directory itself, and `normalize_repo` now registers an in-snapshot origin in place (never re-copied — its line numbers are citation anchors) instead of refusing it as a name collision. Found by re-walking the preview → ingest → review → merge flow; covered end to end.
- Repository withdrawal and the source library treat a snapshot as one unit: `GET /api/sources` folds a snapshot's files into the root's single entry, `POST /api/sources/withdraw` accepts the snapshot root (sole pages = those cited only beneath it), the files stay on disk, and re-ingesting a withdrawn repository is refused without `--force`.
- Librarian tool `code_graph(target)`: navigate snapshots by symbol name or file path — definitions, import edges, who imports whom. The map is data; reading code for evidence still goes through `read_raw`.
- Graph view gains a 代码图 mode over `/api/code-graph`: files colored by language, symbols by kind, `defines` edges rendered quieter than flow edges.
- Sidebar search box and search view: `/api/search` (SQLite FTS, free, the same index the librarian falls back to) had no reading-UI surface; it now gets one. Short queries use the LIKE fallback exactly as the backend does.
- An upload that collides with an existing source is no longer a silent overwrite. Same name + same bytes is a no-op; same name + different bytes lands under the content-hash name `src-<hash>` (the convention unreadable filenames already used) with a note in the workbench — overwriting would leave every citation anchored to the old file still "resolving" while quoting different content, the one corruption the citation check cannot catch.
- One-click install scripts for macOS/Linux (`scripts/install.sh`, double-clickable `scripts/install.command`) and Windows (`scripts/install.ps1`, double-clickable `scripts/install.cmd`): install uv if missing, provision a uv-managed Python 3.13, install `iwiki` with the `web` and `normalize` extras, build the frontend when Node.js is available, and smoke-test `iwiki --help`. Idempotent; never prompts for credentials or creates a knowledge base.
- Web settings page (read/write `/api/settings` endpoints plus a frontend "设置" view): model tiers, reasoning levels, prices and retrieval limits apply to the next run on save and are written back to `iwiki.toml`; credentials (API key / base URL) are stored into the system keychain from the UI, write-only. Unknown config keys return 422 instead of being silently ignored. A `models.api` or credential change re-configures the client immediately when no run is active, otherwise the response says a restart is required.
- `[models] librarian_reasoning`: the query librarian's reasoning effort can now be set independently of the analyst's (default: follow the analyst).
- Streaming query transparency: new SSE events `query:tool` (which page is being read), `query:answer_delta` (the answer types out live), `query:parsed` / `query:structuring` (notes parsed in code / fell back to the model) — surfaced by both the CLI status line and the web chat pane.
- The frontend is rebuilt as an Ant Design admin-console: dark icon sidebar (grouped menu + page list), top bar (page count, dark-mode toggle persisted to localStorage), and a permanently mounted chat column; `window.prompt` / `alert` are replaced by antd Modal / message.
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

- The lint board runs as a registered run instead of a held-open POST: the semantic pass is one agent run per category (minutes on a real base), and it now streams `lint:l1:*` / `lint:l2:*` progress over SSE like ingest and query, with the board showing each stage live.
- Knowledge-graph neutrals (labels, edges) follow the theme's CSS palette instead of hardcoded light-mode values, so dark mode no longer renders unreadable labels and near-invisible edges; a theme toggle rebuilds the graph.
- Chat answers render as Markdown: the query prompt already tells the librarian to write `[[slug|显示名]]` wikilinks "because the frontend renders them clickable", but the chat pane drew raw pre-wrap text. Answers now render through the same component as pages, with dead links visibly dead.
- Source upload and normalization run off the event loop (`run_in_threadpool`): a multi-second PDF conversion previously stalled every other connected client's SSE stream, including an ingest run being watched in another tab.
- **Query latency, layer 2 (measured on a fixed 5-question set: aggregate -5% to -24%, simple factual questions a stable -39% (49.8s→30.2s); per-question variance is large, and output-dominated questions gain little)**: (1) the librarian's reasoning effort now defaults to its own `medium` instead of borrowing the analyst's `high` — measured navigation turns need almost no reasoning, and `high` burns ~4k reasoning tokens re-deliberating in the final turn; (2) `[retrieval] answer_style = "concise" | "thorough"` (default concise): answers answer the question and stop — no preamble, no recap, no restating quotes the citation already carries; (3) the root index is preloaded into the first turn's task (one line per page is small by construction), removing a whole read_index round-trip, with a 30k-char / hierarchical-index guard falling back to the tool flow.
- **Query latency (measured 130.5s → 60.9s, output tokens 21,467 → 8,832)**: the librarian's templated research notes are now converted into an `Answer` by a deterministic parser (`pipelines/answer_notes.py`); the structurer model call fires only as a fallback when the notes do not follow the template (retry cap 2→1). The quality gate is unchanged — citations are still verified mechanically, one by one.
- The query prompt encourages issuing several `read_page` calls in one turn, and states that section headings are anchors parsed by code.
- The diff review stylesheet is bundled instead of loaded from a CDN.
- An ingest in which any planned page failed to write is reported as `partial`
  and is never merged automatically.
- A withdrawn source is refused by ingest until it is re-ingested with `--force`.
- Documentation is now English-first, with Chinese counterparts.

### Fixed

- Quick-start instructions installed the tool without the `web`/`normalize` extras, so `iwiki serve` failed with `No module named 'fastapi'` and every Web upload failed at the normalize step. The READMEs and install scripts now use `uv tool install --editable '.[web,normalize]'`.
- The ingest workbench lost an in-flight task and its approval UI on page reload or view switches (the gate would then time out and auto-reject). The workbench now re-adopts the server's live run on mount: SSE replays the full progress, the approval card returns, and a finished-but-unreviewed branch is re-offered for diff review.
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
