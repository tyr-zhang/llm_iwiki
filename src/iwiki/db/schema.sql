-- derived.db — a disposable index over the Markdown (design §5.2).
--
-- HARD CONSTRAINT: no state may exist only here. Every table below is
-- reconstructible from wiki/*.md plus git. The moment something is only in
-- this file, "Markdown is the source of truth" is no longer true, and the
-- rollback/clone/audit properties that justify the whole design go with it.
--
-- The one table that bends toward durability is `runs`, which records cost
-- accounting. It is still disposable: losing it loses the cost history, not
-- any knowledge.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS pages (
    slug           TEXT PRIMARY KEY,
    type           TEXT NOT NULL,
    title          TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active',
    confidence     TEXT NOT NULL DEFAULT 'medium',
    updated        TEXT,
    ttl_days       INTEGER,
    schema_version INTEGER NOT NULL DEFAULT 1,
    path           TEXT NOT NULL,
    content_hash   TEXT NOT NULL,
    body_chars     INTEGER NOT NULL DEFAULT 0,
    indexed_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS pages_type_idx   ON pages(type);
CREATE INDEX IF NOT EXISTS pages_status_idx ON pages(status);
CREATE INDEX IF NOT EXISTS pages_updated_idx ON pages(updated);

-- The link graph. `links_in` is never stored on a page: it is derived by
-- reading this table in the other direction (design §3.3). Asking a model to
-- keep bidirectional links consistent is an unnecessary source of
-- hallucination, so code owns it.
CREATE TABLE IF NOT EXISTS links (
    src     TEXT NOT NULL,
    dst     TEXT NOT NULL,
    kind    TEXT NOT NULL DEFAULT 'mentions',
    display TEXT,
    PRIMARY KEY (src, dst, kind)
);

CREATE INDEX IF NOT EXISTS links_dst_idx  ON links(dst);
CREATE INDEX IF NOT EXISTS links_kind_idx ON links(kind);

-- Provenance index: which raw location backs which page. This is what makes
-- the citation-coverage metric a query rather than a crawl.
CREATE TABLE IF NOT EXISTS page_sources (
    slug       TEXT NOT NULL,
    raw_path   TEXT NOT NULL,
    anchor     TEXT,
    resolves   INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (slug, raw_path, anchor)
);

CREATE INDEX IF NOT EXISTS page_sources_raw_idx ON page_sources(raw_path);

CREATE TABLE IF NOT EXISTS page_aliases (
    alias TEXT NOT NULL,
    slug  TEXT NOT NULL,
    PRIMARY KEY (alias, slug)
);

-- Full-text search. `trigram` rather than the default unicode61 tokenizer:
-- unicode61 treats a whole Chinese sentence as a single token, which makes
-- keyword search useless in a CJK knowledge base.
CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    slug UNINDEXED,
    title,
    body,
    tokenize = 'trigram'
);

-- Section-level embeddings for the semantic navigation fallback. Populated
-- only when an embedding backend is configured; absent is a supported state,
-- in which `search_wiki(mode="semantic")` degrades to FTS.
CREATE TABLE IF NOT EXISTS page_vec (
    slug         TEXT NOT NULL,
    chunk_id     INTEGER NOT NULL,
    section      TEXT,
    chunk_hash   TEXT NOT NULL,
    embedding    BLOB NOT NULL,
    PRIMARY KEY (slug, chunk_id)
);

CREATE INDEX IF NOT EXISTS page_vec_hash_idx ON page_vec(chunk_hash);

-- Contradictions are tracked rather than resolved: picking a winner between
-- conflicting sources is a human judgement (design §6).
CREATE TABLE IF NOT EXISTS contradictions (
    id          TEXT PRIMARY KEY,
    page_a      TEXT NOT NULL,
    page_b      TEXT NOT NULL,
    claim_a     TEXT NOT NULL DEFAULT '',
    claim_b     TEXT NOT NULL DEFAULT '',
    evidence    TEXT NOT NULL DEFAULT '',
    suggested   TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'open',
    inbox_path  TEXT,
    created     TEXT NOT NULL,
    resolved_by TEXT,
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS contradictions_status_idx ON contradictions(status);

-- Cost panel source (design §7.3 ⑥). "Burning more on tokens than on salaries"
-- is a real risk, so spend must be visible at all times.
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    op            TEXT NOT NULL,
    source        TEXT,
    status        TEXT NOT NULL DEFAULT 'running',
    cost_usd      REAL NOT NULL DEFAULT 0,
    tokens_in     INTEGER NOT NULL DEFAULT 0,
    tokens_out    INTEGER NOT NULL DEFAULT 0,
    pages_touched INTEGER NOT NULL DEFAULT 0,
    model         TEXT,
    detail        TEXT,
    started       TEXT NOT NULL,
    ended         TEXT
);

CREATE INDEX IF NOT EXISTS runs_started_idx ON runs(started);
CREATE INDEX IF NOT EXISTS runs_op_idx      ON runs(op);

-- Health metrics over time, so the dashboard can show a trend rather than a
-- single number (design §7.3 ④).
CREATE TABLE IF NOT EXISTS health_snapshots (
    taken_at            TEXT PRIMARY KEY,
    total_pages         INTEGER NOT NULL,
    citation_coverage   REAL NOT NULL,
    orphan_rate         REAL NOT NULL,
    link_density        REAL NOT NULL,
    open_contradictions INTEGER NOT NULL,
    stale_rate          REAL NOT NULL
);

-- The codegraph of every snapshot under raw/code/ (design §2: code snapshots
-- are L1 raw). Filled by deterministic parsing only — never a model — and
-- rebuilt with everything else, so the derived.db invariant holds. Symbol ids
-- are `<file>#<qualified name>`, doubling as the citation target of their
-- definition line.
CREATE TABLE IF NOT EXISTS code_nodes (
    id   TEXT PRIMARY KEY,
    root TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    lang TEXT NOT NULL DEFAULT '',
    line INTEGER,
    doc  TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS code_nodes_root_idx ON code_nodes(root);
CREATE INDEX IF NOT EXISTS code_nodes_kind_idx ON code_nodes(kind);

CREATE TABLE IF NOT EXISTS code_edges (
    src  TEXT NOT NULL,
    dst  TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'imports',
    PRIMARY KEY (src, dst, kind)
);

CREATE INDEX IF NOT EXISTS code_edges_dst_idx ON code_edges(dst);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
