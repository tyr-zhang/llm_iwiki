# iwiki

[English](README.md) · [简体中文](README.zh-CN.md)

**A knowledge base that an LLM agent compiles and maintains for you.**

You choose the sources and ask the questions. iwiki does the work that makes
human-maintained wikis rot: summarising, extracting entities, cross-linking,
consistency checks, and health audits.

iwiki follows the [llm-wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)
idea: compile knowledge once at ingest time, instead of re-deriving it from raw
documents on every question. The knowledge base is plain Markdown in a git
repository, so it stays readable, diffable, and revertible.

> **Status: 0.1.0, early.** The core pipelines, CLI, and web app work end to end
> and are covered by an offline test suite. Expect rough edges and read
> [Known limitations](#known-limitations) before relying on it.

---

## Why iwiki

| | Retrieval-augmented generation | iwiki |
|---|---|---|
| Knowledge over time | Each query starts from scratch | Compounds: today's synthesis informs tomorrow's |
| Relations between documents | Vector similarity (similar ≠ related) | Explicit wikilinks, typed edges, backlinks |
| Auditability | Opaque vector store | Markdown + git: read, edit, diff, revert |
| Cost model | Pay on every query | Pay once at ingest, queries are cheap |

Two properties matter most:

- **Every citation is checked mechanically.** A page must point at a real file
  and real line numbers in `raw/`. A model can invent a citation, but it cannot
  make the lines exist, so the check cannot be talked around.
- **Humans stay in the loop where it matters.** Routine new pages are approved
  automatically. Deletions, merges, and whole-page rewrites require explicit
  approval, and every change lands on a branch you can review as a diff.

## Architecture in one page

Three ownership layers, enforced by structure rather than convention:

| Layer | Path | Owner | Agent access |
|---|---|---|---|
| **L1 Raw** | `raw/` | You | Read-only. No code path can write here. |
| **L2 Wiki** | `wiki/` | The agent | Write, through restricted tools and approval gates |
| **L3 Schema** | `schema/` | You, jointly with the agent | Read-only; the agent may propose changes |
| Derived | `.iwiki/` | Disposable | Rebuilt from Markdown at any time |

Three operations:

- **ingest** — normalise a source, analyse it, get approval, write pages, reconcile
  indexes, commit.
- **query** — read `index.md` first, follow links one or two hops, answer with
  citations. Gaps in the answer become a list of sources still wanted.
- **lint** — structural checks in SQL (free), semantic checks with a model (costs
  tokens), and a whitelist of fixes that never touch the meaning of a page.

Ingest runs as a fixed pipeline written in Python, not as a model deciding its own
next step. Only the analysis and writing steps call a model.

## Requirements

- Python 3.13 or newer
- [uv](https://docs.astral.sh/uv/) for dependency management
- Node.js 20 or newer, only if you build the web frontend
- An OpenAI-compatible API key, only for ingest, query, and semantic lint

## Quick start

### One-click install (macOS / Windows)

Clone the repo, then run one command — or double-click the script:

| Platform | Double-click | Command |
| --- | --- | --- |
| macOS (Linux too) | `scripts/install.command` in Finder | `bash scripts/install.sh` |
| Windows | `scripts\install.cmd` | `powershell -ExecutionPolicy Bypass -File scripts\install.ps1` |

The script installs [uv](https://docs.astral.sh/uv/) if missing, provisions a
uv-managed Python 3.13, installs `iwiki` with the `web` and `normalize` extras
(needed for `iwiki serve` and file uploads), builds the frontend when Node.js
20+ is available, and checks that `iwiki --help` runs. It is safe to re-run. It
does **not** store credentials or create a knowledge base — continue with step
2 below. Keep this repository on disk: the install is editable.

### Manual install

```bash
# 1. Install the iwiki command (once)
git clone https://github.com/tyr-zhang/llm_iwiki.git
cd llm_iwiki
uv tool install --editable '.[web,normalize]'   # web = serve, normalize = uploads/PDFs
cd frontend && npm ci && npm run build         # only if you want the Web UI

# 2. Store credentials in the system keychain (macOS Keychain, Windows Credential
#    Manager, or Secret Service). iwiki prompts without echoing; nothing is written
#    to iwiki.toml, git, or logs.
iwiki auth set OPENAI_API_KEY
iwiki auth set OPENAI_BASE_URL          # only for a non-default gateway
iwiki auth status                       # shows where each value comes from

# 3. Create a knowledge base (a separate directory, usually outside this repo)
iwiki init ~/my-wiki
cd ~/my-wiki

# 4. Add a source and compile it
cp ~/Downloads/paper.pdf raw/docs/
iwiki ingest raw/docs/paper.pdf

#    ...or compile a whole code repository: it is snapshotted byte-for-byte
#    into raw/code/<name>/, its dependency graph is extracted (deterministic,
#    no model), and pages cite code with the same line anchors.
iwiki ingest ~/projects/my-service

# 5. Ask, audit, serve
iwiki query "What is the main claim of this paper?"
iwiki lint --structural-only    # free, no model calls
iwiki serve                     # http://127.0.0.1:8787
```

Environment variables `OPENAI_API_KEY` and `OPENAI_BASE_URL` still work as a
fallback, for CI and containers. The keychain takes precedence when both are set.

### Syncing from a cloud drive

iwiki does not connect to cloud services directly. Install the desktop client of
your drive (Weiyun, WeDrive, Nextcloud, and similar), let it sync a folder to
your machine, and point iwiki at that folder:

```toml
# iwiki.toml
[sources]
sync_dirs = ["~/WeDrive/research"]
```

```bash
iwiki sync --dry-run    # list what changed, write nothing
iwiki sync              # copy new and changed files into raw/, read-only on the drive
```

iwiki only reads the sync folder. It never writes, moves, or deletes there, and
skips files that are still downloading (`.part`, `.crdownload`, `~$…`).

### Commands

| Command | Purpose |
|---|---|
| `iwiki init <dir>` | Create a knowledge base with its three layers and a first commit |
| `iwiki ingest <file\|dir\|url>` | Compile sources. A git repo (or a directory with code files) becomes one snapshot plus its codegraph. `--dry-run` previews the plan and writes nothing. `--yes` skips the prompt. |
| `iwiki query "<question>"` | Answer with citations and gaps. `--archive synthesis/<name>` writes an answer back, after you confirm. |
| `iwiki lint` | Health check. `--structural-only` is free. `--fix` applies whitelisted fixes. |
| `iwiki health` | The health metrics: citation coverage, orphan rate, link density, open contradictions |
| `iwiki rebuild` | Rebuild the derived index from Markdown. `--fresh` deletes it first to prove it is disposable. |
| `iwiki serve` | Start the web app. Add `--token` to bind beyond localhost. |
| `iwiki trace [run-id]` | Replay a run: which pages were read, which tools were called, token use |
| `iwiki info` | Show the active configuration and whether credentials are set |

Run `iwiki <command> --help` for the full options.

## Configuration

Each knowledge base has an `iwiki.toml`. It is safe to commit: it contains no
secrets. Any value can be overridden with an environment variable, for example
`IWIKI_MODELS__ANALYST=gpt-5.1`.

```toml
[models]
analyst = "gpt-5.1"        # the step that decides what a source means: use your strongest model
editor  = "gpt-5.1"
injection = "gpt-4.1-mini" # screens untrusted sources; a cheap model is enough
api = "auto"               # "auto" | "responses" | "chat_completions"

[models.price_in_per_mtok]  # USD per million input tokens. Without these, budgets do not work.
"gpt-5.1" = 1.25

[budget]
max_usd_per_run = 5.0
max_usd_per_day = 50.0

[approval]
bulk_page_threshold = 8    # plans touching this many pages need approval
```

**Set your model prices.** Without them, every run costs `$0.00` as far as
iwiki knows, and the dollar budgets never trigger. The web app warns you when
prices are missing.

## Web app

`iwiki serve` provides:

- **Reading** — pages render `[[wikilinks]]`; dead links are visibly dead. Each
  claim links to the raw lines it came from.
- **Ingest workbench** — preview the conversion before any model call, watch the
  stages, approve a plan with per-page checkboxes, review the branch as a diff.
- **Inbox** — contradictions and quarantined sources waiting for a human decision.
- **Graph**, **lint board**, **cost panel**, **trace replay**, and a **chat pane**
  whose answers carry citation cards.

Security defaults for the web app:

- It binds to `127.0.0.1` by default.
- Binding to any other address requires `--token` (or `IWIKI_TOKEN`). Every
  `/api` request then needs `Authorization: Bearer <token>`.
- The bundled frontend loads no external resources.

## Security model

iwiki treats every raw source as **untrusted input**. The main risk is knowledge
poisoning: a malicious document that gets a false claim into the wiki, where
every later query would cite it. Defences, in order:

1. **Read/write separation.** The analyst that reads sources has no write tool.
2. **Labelling.** Source text is wrapped in `<untrusted_source>` tags by code.
3. **Injection screening.** A cheap heuristic and a small model classify sources
   before analysis. Suspicious sources are quarantined for a human.
4. **Human approval and git.** Sensitive operations need approval; everything is
   a reviewable, revertible commit.

Mechanical guarantees: path confinement (symlinks resolved, `..` rejected),
citation existence and line ranges verified on disk, page types checked against
their directories, and a per-page scope so one editor cannot touch another page.

Report vulnerabilities privately. See [SECURITY.md](SECURITY.md) ([中文](SECURITY.zh-CN.md)).

## Development

```bash
uv sync --all-extras
uv run pytest                       # offline suite; no model calls, no cost
uv run ruff check src tests
uv run pytest -m live               # hits the real gateway; needs credentials
cd frontend && npm ci && npm run build
```

The offline suite uses a fake model provider that replays scripted turns through
the real pipelines, real git, and real guardrails. That is how the deterministic
orchestration is tested without spending tokens.

Project layout:

```
src/iwiki/
├── paths.py          path confinement: the foundation under every tool
├── markdown.py       frontmatter, wikilinks, sections, exact replacement
├── repo.py           page operations and git (rollback, blame, branches)
├── db/               derived.db: a disposable, rebuildable index
├── normalize/        deterministic format conversion; never an LLM
├── agentlib/         tools, guardrails, agent factories, fake model, traces
├── pipelines/        ingest, query, lint orchestration
├── web/              FastAPI app and server-sent events
└── schema_seed/      default L3 rulebook: prompts, templates, style
frontend/             React + Vite single-page app, built into src/iwiki/web/static
docs/                 design notes and deviations (English summary and Chinese originals)
```

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first ([中文](CONTRIBUTING.zh-CN.md)).

## Known limitations

- **Cost and latency are high on reasoning-heavy models.** A single ingest of a
  research paper can take 15–25 minutes and several hundred thousand tokens.
  Plan for asynchronous work; see [docs/deviations.md](docs/deviations.md).
- **Updates to existing pages are partial.** The analyst now decides explicitly
  for each related page whether to update it, but recall of which pages it
  considers is still limited to title and keyword matches.
- **Single writer.** One process holds the repository lock at a time. There is
  no multi-user authentication; the token is a single shared secret.
- **Source connectors are partial.** Ingest takes files, directories, web
  pages, and local code repositories (snapshotted with a deterministic
  codegraph). Connectors to git hosting, issue trackers, and IM are planned.
- **Export and charts are not implemented.** Answers can be archived as
  Markdown synthesis pages only.
- **Model-dependent quality.** Citations are verified mechanically, but the
  reasoning behind a summary is only as good as the model that wrote it.

## Documentation

- [docs/design.md](docs/design.md) — product design, English summary (full text: [docs/design.zh-CN.md](docs/design.zh-CN.md))
- [docs/deviations.md](docs/deviations.md) — where and why the implementation departs from the design (Chinese original: [docs/deviations.zh-CN.md](docs/deviations.zh-CN.md))
- [CHANGELOG.md](CHANGELOG.md) — release history
- [CONTRIBUTING.md](CONTRIBUTING.md) — how to contribute
- [SECURITY.md](SECURITY.md) — how to report vulnerabilities
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) — community standards

## Acknowledgements

- Andrej Karpathy's [llm-wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) proposal, the design baseline
- The [OpenAI Agents SDK for Python](https://openai.github.io/openai-agents-python/), the agent runtime

## License

MIT. See [LICENSE](LICENSE).
