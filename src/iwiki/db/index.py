"""``derived.db`` — the regenerable index over the Markdown (design §5.2).

Everything here is derived. Delete the file and ``rebuild()`` reconstructs it
from ``wiki/*.md`` alone. That constraint is load-bearing: the moment a fact
lives only in SQLite, "Markdown is the source of truth" stops being true, and
with it go the properties that justify the whole design — ``git revert`` as a
rollback, ``git blame`` as an audit trail, and ``git clone`` as an export.

Two places where the constraint needed real resolution rather than restatement:

* **Typed links.** Design §3.3 wants semantic link kinds (``contradicts``,
  ``supersedes``, …) kept out of the prose, but §5.2 requires the database to
  be rebuildable. Storing them in SQLite alone would break that. They are
  therefore written to page *frontmatter* as ``links_out`` — out of the body,
  still in the Markdown. Plain ``[[wikilinks]]`` in the body contribute
  ``mentions`` edges.
* **Contradictions.** Persisted as ``wiki/_inbox/contradiction-*.md`` files and
  re-indexed from them, so an unresolved dispute survives losing this file.

The one table that is genuinely not derivable is ``runs`` (cost telemetry), so
``rebuild()`` preserves it instead of clearing it. Losing it would cost
accounting history, never knowledge.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any

from iwiki.config import IwikiConfig
from iwiki.db.embed import Embedder, NullEmbedder, cosine, pack_vector, unpack_vector
from iwiki.markdown import MarkdownError, split_frontmatter, split_sections
from iwiki.models import Contradiction, HealthMetrics, RunRecord
from iwiki.paths import relative_to_root
from iwiki.repo import Page, WikiRepo

__all__ = ["DerivedDB", "GraphData", "RebuildStats", "SearchHit"]

_VALID_KINDS = frozenset({"mentions", "defines", "contradicts", "supersedes", "part_of"})
# FTS5's trigram tokenizer cannot match anything shorter than three characters.
_MIN_TRIGRAM = 3
_CHUNK_MAX_CHARS = 1200


@dataclass(frozen=True)
class SearchHit:
    slug: str
    title: str
    score: float
    snippet: str = ""
    mode: str = "keyword"


@dataclass
class RebuildStats:
    pages: int = 0
    links: int = 0
    sources: int = 0
    contradictions: int = 0
    embedded_chunks: int = 0
    reused_chunks: int = 0
    code_nodes: int = 0
    code_edges: int = 0
    code_roots: int = 0
    errors: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.errors is None:
            self.errors = []


@dataclass(frozen=True)
class GraphData:
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]


class DerivedDB:
    """SQLite index: pages, link graph, full-text search, vectors, telemetry."""

    def __init__(
        self,
        config: IwikiConfig,
        *,
        embedder: Embedder | None = None,
        path: Path | None = None,
    ) -> None:
        self.config = config
        self.path = path or config.layout.derived_db
        self.embedder: Embedder = embedder or NullEmbedder()
        self._conn: sqlite3.Connection | None = None
        self._vec_loaded = False

    # ------------------------------------------------------------------ #
    # Connection
    # ------------------------------------------------------------------ #

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._load_vec_extension(self._conn)
            self._conn.executescript(_schema_sql())
            self._conn.commit()
        return self._conn

    def _load_vec_extension(self, conn: sqlite3.Connection) -> None:
        """Load sqlite-vec when present. Absence is a supported state."""
        if self.config.embedding.backend == "none":
            return
        try:
            import sqlite_vec
        except ImportError:
            return
        with suppress(sqlite3.OperationalError, AttributeError):
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            self._vec_loaded = True

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> DerivedDB:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # Rebuild
    # ------------------------------------------------------------------ #

    def rebuild(self, repo: WikiRepo, *, embed: bool = True) -> RebuildStats:
        """Reconstruct the whole index from the Markdown on disk.

        Deliberately destructive and total for every derived table: a partial
        or merge-style rebuild could preserve a stale row forever, which is the
        failure mode this constraint exists to prevent. ``runs`` is the lone
        exception and is left untouched.
        """
        stats = RebuildStats()
        conn = self.conn
        with conn:
            for table in (
                "pages",
                "links",
                "page_sources",
                "page_aliases",
                "pages_fts",
                "contradictions",
                "code_nodes",
                "code_edges",
            ):
                conn.execute(f"DELETE FROM {table}")

        known_hashes = self._chunk_hashes()
        for path in repo.iter_page_paths():
            try:
                page = repo.load_page_file(path)
            except (MarkdownError, ValueError) as exc:
                stats.errors.append(str(exc))
                continue
            counts = self._index_page(repo, page, embed=embed, known_hashes=known_hashes)
            stats.pages += 1
            stats.links += counts["links"]
            stats.sources += counts["sources"]
            stats.embedded_chunks += counts["embedded"]
            stats.reused_chunks += counts["reused"]

        stats.contradictions = self._reindex_contradictions(repo)
        self.rebuild_codegraph(repo, stats)
        self._prune_orphan_vectors()
        self.set_meta("last_rebuild", datetime.now(UTC).isoformat())
        self.set_meta("schema_version", str(self.config.schema_version))
        self.conn.commit()
        return stats

    # ------------------------------------------------------------------ #
    # Codegraph — derived from raw/code/ snapshots by deterministic parsing
    # ------------------------------------------------------------------ #

    def rebuild_codegraph(self, repo: WikiRepo, stats: RebuildStats | None = None) -> None:
        """Re-extract the graph of every snapshot under ``raw/code/``.

        Snapshots are L1 raw and live in git, so filling the code tables here
        keeps the derived.db invariant: everything is reconstructible from the
        repository's own files. A snapshot whose parse fails is recorded as a
        rebuild error, never a silent gap.
        """
        from iwiki.codegraph import extract_codegraph

        code_root = repo.layout.raw / "code"
        if not code_root.is_dir():
            return
        for snapshot in sorted(p for p in code_root.iterdir() if p.is_dir()):
            root_rel = f"raw/code/{snapshot.name}"
            graph = extract_codegraph(snapshot, root_rel)
            self.index_codegraph(root_rel, graph)
            if stats is not None:
                stats.code_roots += 1
                stats.code_nodes += len(graph.nodes)
                stats.code_edges += len(graph.edges)
                if graph.truncated:
                    stats.errors.append(
                        f"{root_rel}: symbol cap reached; graph is truncated"
                    )

    def index_codegraph(self, root: str, graph: Any) -> None:
        """Replace the stored graph of one snapshot root, atomically."""
        from iwiki.codegraph import CodeGraph  # local import: type only

        if not isinstance(graph, CodeGraph):
            raise TypeError("graph must be a CodeGraph")
        conn = self.conn
        with conn:
            conn.execute("DELETE FROM code_nodes WHERE root = ?", (root,))
            conn.execute(
                "DELETE FROM code_edges WHERE src LIKE ? || '/%' OR dst LIKE ? || '/%'",
                (root, root),
            )
            conn.executemany(
                "INSERT INTO code_nodes (id, root, kind, name, lang, line, doc) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(node.id, root, node.kind, node.name, node.lang, node.line, node.doc)
                 for node in graph.nodes],
            )
            conn.executemany(
                "INSERT OR IGNORE INTO code_edges (src, dst, kind) VALUES (?, ?, ?)",
                [(edge.src, edge.dst, edge.kind) for edge in graph.edges],
            )

    def code_graph(self, root: str | None = None, *, limit: int = 3000) -> dict[str, list]:
        """Nodes and edges of one snapshot (or all of them), for the graph view."""
        conn = self.conn
        if root:
            nodes = conn.execute(
                "SELECT id, root, kind, name, lang, line, doc FROM code_nodes "
                "WHERE root = ? ORDER BY kind, id LIMIT ?",
                (root, limit),
            ).fetchall()
            ids = {row["id"] for row in nodes}
            edges = [
                row
                for row in conn.execute(
                    "SELECT src, dst, kind FROM code_edges WHERE src LIKE ? || '/%' "
                    "OR dst LIKE ? || '/%' LIMIT ?",
                    (root, root, limit),
                ).fetchall()
                if row["src"] in ids and row["dst"] in ids
            ]
        else:
            nodes = conn.execute(
                "SELECT id, root, kind, name, lang, line, doc FROM code_nodes "
                "ORDER BY kind, id LIMIT ?",
                (limit,),
            ).fetchall()
            edges = conn.execute(
                "SELECT src, dst, kind FROM code_edges LIMIT ?", (limit,)
            ).fetchall()
        return {"nodes": [dict(row) for row in nodes], "edges": [dict(row) for row in edges]}

    def code_symbol(self, name: str, *, limit: int = 20) -> list[dict]:
        """Look code symbols up by (qualified or bare) name — the future
        navigation tool for the librarian reads this."""
        rows = self.conn.execute(
            "SELECT id, root, kind, name, lang, line, doc FROM code_nodes "
            "WHERE kind != 'file' AND (name = ? OR name LIKE ? || '.%' OR name LIKE '%.' || ?) "
            "ORDER BY name LIMIT ?",
            (name, name, name, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def code_node(self, node_id: str) -> dict | None:
        """One code node by exact id (file path or `<file>#<symbol>`)."""
        row = self.conn.execute(
            "SELECT id, root, kind, name, lang, line, doc FROM code_nodes WHERE id = ?",
            (node_id,),
        ).fetchone()
        return dict(row) if row else None

    def code_file(self, fragment: str, *, limit: int = 10) -> list[dict]:
        """File nodes whose path ends with (or contains) *fragment*."""
        rows = self.conn.execute(
            "SELECT id, root, kind, name, lang, line, doc FROM code_nodes "
            "WHERE kind = 'file' AND (name LIKE ? OR name LIKE '%' || ?) "
            "ORDER BY name LIMIT ?",
            (fragment, fragment, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def code_neighbors(self, node_id: str, *, limit: int = 40) -> list[dict]:
        """Edges touching one node, both directions, edge kind included."""
        rows = self.conn.execute(
            "SELECT src, dst, kind FROM code_edges WHERE src = ? OR dst = ? LIMIT ?",
            (node_id, node_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def code_children(self, file_id: str, *, limit: int = 60) -> list[dict]:
        """The symbols a file defines, in line order."""
        rows = self.conn.execute(
            "SELECT id, kind, name, lang, line, doc FROM code_nodes "
            "WHERE id LIKE ? || '#%' ORDER BY line LIMIT ?",
            (file_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def index_page(self, repo: WikiRepo, page: Page, *, embed: bool = True) -> None:
        """Incrementally (re)index one page after a write."""
        self._index_page(repo, page, embed=embed, known_hashes=self._chunk_hashes(page.slug))
        self.conn.commit()

    def remove_page(self, slug: str) -> None:
        conn = self.conn
        with conn:
            conn.execute("DELETE FROM pages WHERE slug = ?", (slug,))
            conn.execute("DELETE FROM links WHERE src = ?", (slug,))
            conn.execute("DELETE FROM page_sources WHERE slug = ?", (slug,))
            conn.execute("DELETE FROM page_aliases WHERE slug = ?", (slug,))
            conn.execute("DELETE FROM pages_fts WHERE slug = ?", (slug,))
            conn.execute("DELETE FROM page_vec WHERE slug = ?", (slug,))

    def _index_page(
        self,
        repo: WikiRepo,
        page: Page,
        *,
        embed: bool,
        known_hashes: dict[str, bytes],
    ) -> dict[str, int]:
        conn = self.conn
        frontmatter = page.frontmatter
        with conn:
            conn.execute("DELETE FROM pages_fts WHERE slug = ?", (page.slug,))
            conn.execute(
                """
                INSERT INTO pages (slug, type, title, status, confidence, updated, ttl_days,
                                   schema_version, path, content_hash, body_chars, indexed_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(slug) DO UPDATE SET
                    type=excluded.type, title=excluded.title, status=excluded.status,
                    confidence=excluded.confidence, updated=excluded.updated,
                    ttl_days=excluded.ttl_days, schema_version=excluded.schema_version,
                    path=excluded.path, content_hash=excluded.content_hash,
                    body_chars=excluded.body_chars, indexed_at=excluded.indexed_at
                """,
                (
                    page.slug,
                    frontmatter.type,
                    frontmatter.title,
                    frontmatter.status,
                    frontmatter.confidence,
                    frontmatter.updated.isoformat() if frontmatter.updated else None,
                    frontmatter.ttl_days,
                    frontmatter.schema_version,
                    relative_to_root(repo.root, page.path),
                    page.content_hash,
                    len(page.body),
                    datetime.now(UTC).isoformat(),
                ),
            )
            # Aliases join the indexed text so a search for "RAG" reaches a page
            # titled 检索增强生成. Without this, the alias list would be visible
            # to a human reading the page but invisible to the search that is
            # supposed to find it.
            searchable = page.body
            if frontmatter.aliases:
                searchable = f"{page.body}\n\n{' '.join(str(a) for a in frontmatter.aliases)}"
            conn.execute(
                "INSERT INTO pages_fts (slug, title, body) VALUES (?,?,?)",
                (page.slug, frontmatter.title, searchable),
            )

            conn.execute("DELETE FROM page_aliases WHERE slug = ?", (page.slug,))
            for alias in frontmatter.aliases:
                conn.execute(
                    "INSERT OR IGNORE INTO page_aliases (alias, slug) VALUES (?,?)",
                    (str(alias).strip().casefold(), page.slug),
                )

            link_rows = self._collect_links(page)
            conn.execute("DELETE FROM links WHERE src = ?", (page.slug,))
            conn.executemany(
                "INSERT OR REPLACE INTO links (src, dst, kind, display) VALUES (?,?,?,?)",
                link_rows,
            )

            source_rows = self._collect_sources(repo, page)
            conn.execute("DELETE FROM page_sources WHERE slug = ?", (page.slug,))
            conn.executemany(
                """INSERT OR REPLACE INTO page_sources (slug, raw_path, anchor, resolves)
                   VALUES (?,?,?,?)""",
                source_rows,
            )

        counts = {"links": len(link_rows), "sources": len(source_rows), "embedded": 0, "reused": 0}
        if embed and self.embedder.enabled:
            counts["embedded"], counts["reused"] = self._embed_page(page, known_hashes)
        return counts

    def _collect_links(self, page: Page) -> list[tuple[str, str, str, str | None]]:
        """Body wikilinks as ``mentions``, frontmatter ``links_out`` as typed edges."""
        rows: dict[tuple[str, str, str], str | None] = {}
        from iwiki.markdown import extract_wikilinks

        for link in extract_wikilinks(page.body):
            rows[(page.slug, link.target, "mentions")] = link.display

        declared = page.raw_frontmatter.get("links_out") or []
        if isinstance(declared, dict):
            declared = [declared]
        for entry in declared:
            if isinstance(entry, str):
                rows[(page.slug, entry.strip(), "mentions")] = None
                continue
            if not isinstance(entry, dict):
                continue
            target = str(entry.get("to") or entry.get("dst") or "").strip()
            if not target:
                continue
            kind = str(entry.get("kind") or "mentions").strip()
            if kind not in _VALID_KINDS:
                kind = "mentions"
            rows[(page.slug, target, kind)] = entry.get("display")

        return [(src, dst, kind, display) for (src, dst, kind), display in rows.items()]

    def _collect_sources(self, repo: WikiRepo, page: Page) -> list[tuple[str, str, str, int]]:
        rows: list[tuple[str, str, str, int]] = []
        for ref in page.source_refs():
            resolves = repo.anchor_resolves(ref.path, ref.anchor)
            rows.append((page.slug, ref.path, ref.anchor or "", int(resolves)))
        return rows

    # ------------------------------------------------------------------ #
    # Embeddings
    # ------------------------------------------------------------------ #

    def _chunk_hashes(self, slug: str | None = None) -> dict[str, bytes]:
        """Existing chunk hash -> vector, so unchanged sections are not re-embedded.

        Content-hash caching is why a full rebuild of a 2000-page base costs
        tens of seconds rather than a full re-embedding bill (design §5.2).
        """
        query = "SELECT chunk_hash, embedding FROM page_vec"
        params: tuple[Any, ...] = ()
        if slug is not None:
            query += " WHERE slug = ?"
            params = (slug,)
        with closing(self.conn.execute(query, params)) as cursor:
            return {row["chunk_hash"]: row["embedding"] for row in cursor}

    def _embed_page(self, page: Page, known: dict[str, bytes]) -> tuple[int, int]:
        chunks = _chunk_page(page)
        if not chunks:
            return 0, 0

        pending: list[tuple[int, str, str, str]] = []
        rows: list[tuple[str, int, str, str, bytes]] = []
        reused = 0
        for index, (section, text) in enumerate(chunks):
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            cached = known.get(digest)
            if cached is not None:
                rows.append((page.slug, index, section, digest, cached))
                reused += 1
            else:
                pending.append((index, section, text, digest))

        embedded = 0
        if pending:
            vectors = self.embedder.embed([item[2] for item in pending])
            for (index, section, _, digest), vector in zip(pending, vectors, strict=False):
                blob = pack_vector(vector)
                rows.append((page.slug, index, section, digest, blob))
                known[digest] = blob
                embedded += 1

        conn = self.conn
        with conn:
            conn.execute("DELETE FROM page_vec WHERE slug = ?", (page.slug,))
            conn.executemany(
                """INSERT OR REPLACE INTO page_vec (slug, chunk_id, section, chunk_hash, embedding)
                   VALUES (?,?,?,?,?)""",
                rows,
            )
        return embedded, reused

    def _prune_orphan_vectors(self) -> None:
        with self.conn as conn:
            conn.execute("DELETE FROM page_vec WHERE slug NOT IN (SELECT slug FROM pages)")

    # ------------------------------------------------------------------ #
    # Page reads
    # ------------------------------------------------------------------ #

    def get_page_row(self, slug: str) -> sqlite3.Row | None:
        with closing(self.conn.execute("SELECT * FROM pages WHERE slug = ?", (slug,))) as cursor:
            return cursor.fetchone()

    def page_count(self) -> int:
        with closing(self.conn.execute("SELECT COUNT(*) AS n FROM pages")) as cursor:
            return int(cursor.fetchone()["n"])

    def list_pages(
        self,
        *,
        type: str | None = None,
        status: str | None = None,
        updated_before: str | None = None,
        schema_version_below: int | None = None,
        limit: int = 500,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if type:
            clauses.append("type = ?")
            params.append(type)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if updated_before:
            clauses.append("(updated IS NULL OR updated < ?)")
            params.append(updated_before)
        if schema_version_below is not None:
            clauses.append("schema_version < ?")
            params.append(schema_version_below)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        sql = f"SELECT * FROM pages {where} ORDER BY type, slug LIMIT ?"
        with closing(self.conn.execute(sql, params)) as cursor:
            return cursor.fetchall()

    def resolve_alias(self, text: str) -> str | None:
        """Map a title or alias to a slug, for forgiving link resolution."""
        needle = text.strip().casefold()
        with closing(
            self.conn.execute("SELECT slug FROM page_aliases WHERE alias = ? LIMIT 1", (needle,))
        ) as cursor:
            row = cursor.fetchone()
        if row:
            return row["slug"]
        with closing(
            self.conn.execute(
                "SELECT slug FROM pages WHERE lower(title) = ? LIMIT 1", (needle,)
            )
        ) as cursor:
            row = cursor.fetchone()
        return row["slug"] if row else None

    # ------------------------------------------------------------------ #
    # Link graph
    # ------------------------------------------------------------------ #

    def links_in(self, slug: str) -> list[sqlite3.Row]:
        """Backlinks, computed from the graph — never read off the page itself."""
        sql = """
            SELECT l.src, l.kind, l.display, p.title
            FROM links l LEFT JOIN pages p ON p.slug = l.src
            WHERE l.dst = ? ORDER BY l.src
        """
        with closing(self.conn.execute(sql, (slug,))) as cursor:
            return cursor.fetchall()

    def links_out(self, slug: str) -> list[sqlite3.Row]:
        sql = """
            SELECT l.dst, l.kind, l.display, p.title,
                   (p.slug IS NOT NULL) AS exists_target
            FROM links l LEFT JOIN pages p ON p.slug = l.dst
            WHERE l.src = ? ORDER BY l.dst
        """
        with closing(self.conn.execute(sql, (slug,))) as cursor:
            return cursor.fetchall()

    def neighbors(self, slug: str, *, hops: int = 1, limit: int = 60) -> list[str]:
        """Breadth-first graph expansion — the query pipeline's 1–2 hop walk."""
        seen = {slug}
        frontier = [slug]
        collected: list[str] = []
        for _ in range(max(hops, 0)):
            if not frontier or len(collected) >= limit:
                break
            placeholders = ",".join("?" * len(frontier))
            sql = f"""
                SELECT dst AS other FROM links WHERE src IN ({placeholders})
                UNION
                SELECT src AS other FROM links WHERE dst IN ({placeholders})
            """
            with closing(self.conn.execute(sql, [*frontier, *frontier])) as cursor:
                found = [row["other"] for row in cursor]
            frontier = []
            for other in found:
                if other in seen:
                    continue
                seen.add(other)
                frontier.append(other)
                collected.append(other)
                if len(collected) >= limit:
                    break
        return collected

    def graph(self, *, limit: int = 3000) -> GraphData:
        """Nodes and edges for the graph view, annotated for actionability.

        ``orphan`` and ``hub`` are computed here rather than in the browser so
        the view can offer the actions design §7.3 ② calls for: highlight an
        orphan and link it, flag a hub and split it.
        """
        with closing(
            self.conn.execute(
                """
                SELECT p.slug, p.type, p.title, p.status, p.confidence,
                       (SELECT COUNT(*) FROM links WHERE dst = p.slug) AS in_degree,
                       (SELECT COUNT(*) FROM links WHERE src = p.slug) AS out_degree
                FROM pages p ORDER BY p.slug LIMIT ?
                """,
                (limit,),
            )
        ) as cursor:
            nodes = [
                {
                    "id": row["slug"],
                    "type": row["type"],
                    "title": row["title"],
                    "status": row["status"],
                    "confidence": row["confidence"],
                    "in_degree": row["in_degree"],
                    "out_degree": row["out_degree"],
                    "orphan": row["in_degree"] == 0,
                    "hub": row["in_degree"] >= 8,
                }
                for row in cursor
            ]
        known = {node["id"] for node in nodes}
        with closing(
            self.conn.execute("SELECT src, dst, kind FROM links LIMIT ?", (limit * 8,))
        ) as cursor:
            edges = [
                {"source": row["src"], "target": row["dst"], "kind": row["kind"]}
                for row in cursor
                if row["src"] in known and row["dst"] in known
            ]
        return GraphData(nodes=nodes, edges=edges)

    # ------------------------------------------------------------------ #
    # Search
    # ------------------------------------------------------------------ #

    def search_fts(self, query: str, *, limit: int = 20) -> list[SearchHit]:
        """Full-text search over page bodies.

        Short queries bypass FTS: the trigram tokenizer cannot index anything
        under three characters, and returning nothing for a two-character
        Chinese query would be a silent failure rather than a miss.
        """
        cleaned = query.strip()
        if not cleaned:
            return []
        if len(cleaned) < _MIN_TRIGRAM:
            return self._search_like(cleaned, limit=limit)
        escaped = cleaned.replace('"', '""')
        sql = """
            SELECT f.slug, p.title, bm25(pages_fts) AS score,
                   snippet(pages_fts, 2, '', '', '…', 16) AS snippet
            FROM pages_fts f JOIN pages p ON p.slug = f.slug
            WHERE pages_fts MATCH ? ORDER BY score LIMIT ?
        """
        try:
            with closing(self.conn.execute(sql, (f'"{escaped}"', limit))) as cursor:
                rows = cursor.fetchall()
        except sqlite3.OperationalError:
            return self._search_like(cleaned, limit=limit)
        # bm25 returns increasingly negative scores for better matches; flip it
        # so every caller can treat "higher is better" uniformly.
        return [
            SearchHit(
                slug=row["slug"],
                title=row["title"] or row["slug"],
                score=-float(row["score"]),
                snippet=(row["snippet"] or "").strip(),
                mode="keyword",
            )
            for row in rows
        ]

    def _search_like(self, query: str, *, limit: int = 20) -> list[SearchHit]:
        pattern = f"%{query}%"
        sql = """
            SELECT p.slug, p.title, f.body FROM pages p JOIN pages_fts f ON f.slug = p.slug
            WHERE f.body LIKE ? OR p.title LIKE ? LIMIT ?
        """
        with closing(self.conn.execute(sql, (pattern, pattern, limit))) as cursor:
            hits = []
            for row in cursor:
                body = row["body"] or ""
                position = body.find(query)
                snippet = body[max(0, position - 40) : position + 80] if position >= 0 else ""
                hits.append(
                    SearchHit(
                        slug=row["slug"],
                        title=row["title"] or row["slug"],
                        score=1.0,
                        snippet=snippet.strip(),
                        mode="keyword",
                    )
                )
            return hits

    def search_semantic(self, query: str, *, limit: int = 10) -> list[SearchHit]:
        """Nearest sections by embedding, aggregated to the page.

        Returns an empty list when no embedder is configured; callers fall back
        to :meth:`search_fts`. Results name pages to *read*, never text to
        quote — the page is the unit of truth, not the chunk.
        """
        if not self.embedder.enabled:
            return []
        vectors = self.embedder.embed([query])
        if not vectors:
            return []
        needle = vectors[0]

        best: dict[str, tuple[float, str]] = {}
        sql = """
            SELECT v.slug, v.section, v.embedding, p.title
            FROM page_vec v JOIN pages p ON p.slug = v.slug
        """
        with closing(self.conn.execute(sql)) as cursor:
            for row in cursor:
                score = cosine(needle, unpack_vector(row["embedding"]))
                current = best.get(row["slug"])
                if current is None or score > current[0]:
                    best[row["slug"]] = (score, row["section"] or "")

        ranked = sorted(best.items(), key=lambda item: item[1][0], reverse=True)[:limit]
        titles = self._titles([slug for slug, _ in ranked])
        return [
            SearchHit(
                slug=slug,
                title=titles.get(slug, slug),
                score=score,
                snippet=section,
                mode="semantic",
            )
            for slug, (score, section) in ranked
        ]

    def _titles(self, slugs: list[str]) -> dict[str, str]:
        if not slugs:
            return {}
        placeholders = ",".join("?" * len(slugs))
        with closing(
            self.conn.execute(
                f"SELECT slug, title FROM pages WHERE slug IN ({placeholders})", slugs
            )
        ) as cursor:
            return {row["slug"]: row["title"] for row in cursor}

    # ------------------------------------------------------------------ #
    # Structural checks — lint L1, zero tokens (design §4.4)
    # ------------------------------------------------------------------ #

    def dead_links(self) -> list[sqlite3.Row]:
        sql = """
            SELECT l.src, l.dst, l.kind FROM links l
            LEFT JOIN pages p ON p.slug = l.dst
            WHERE p.slug IS NULL ORDER BY l.src, l.dst
        """
        with closing(self.conn.execute(sql)) as cursor:
            return cursor.fetchall()

    def orphans(self) -> list[sqlite3.Row]:
        """Pages with no inbound link. In practice these are unreachable.

        ``source`` pages are included: an ingest that produced a source summary
        nothing links to has failed to weave it in.
        """
        sql = """
            SELECT p.slug, p.type, p.title FROM pages p
            WHERE NOT EXISTS (SELECT 1 FROM links l WHERE l.dst = p.slug)
            ORDER BY p.type, p.slug
        """
        with closing(self.conn.execute(sql)) as cursor:
            return cursor.fetchall()

    def unsourced_pages(self) -> list[sqlite3.Row]:
        sql = """
            SELECT p.slug, p.title FROM pages p
            WHERE NOT EXISTS (SELECT 1 FROM page_sources s WHERE s.slug = p.slug)
            ORDER BY p.slug
        """
        with closing(self.conn.execute(sql)) as cursor:
            return cursor.fetchall()

    def pages_for_source(self, raw_path: str) -> list[sqlite3.Row]:
        """Every page that cites a given raw source, with how many citations.

        Derived from ``page_sources`` rather than stored separately, so it
        survives a rebuild and cannot drift from the Markdown it describes.
        """
        sql = """
            SELECT s.slug, p.title, p.type, COUNT(*) AS anchors
            FROM page_sources s JOIN pages p ON p.slug = s.slug
            WHERE s.raw_path = ?
            GROUP BY s.slug ORDER BY p.type, s.slug
        """
        with closing(self.conn.execute(sql, (raw_path,))) as cursor:
            return cursor.fetchall()

    def pages_for_source_under(self, prefix: str) -> list[sqlite3.Row]:
        """Every page citing any file under *prefix* — the repository twin."""
        sql = """
            SELECT s.slug, p.title, p.type, COUNT(*) AS anchors
            FROM page_sources s JOIN pages p ON p.slug = s.slug
            WHERE s.raw_path LIKE ? || '/%'
            GROUP BY s.slug ORDER BY p.type, s.slug
        """
        with closing(self.conn.execute(sql, (prefix,))) as cursor:
            return cursor.fetchall()

    def sole_sources(self, raw_path: str) -> list[sqlite3.Row]:
        """Pages whose *only* provenance is this source.

        These are the pages that would be left unsupported if the source were
        withdrawn. Pages cited by several sources are not returned: removing
        one of their sources weakens them but does not orphan them.
        """
        sql = """
            SELECT p.slug, p.title, p.type FROM pages p
            WHERE EXISTS (SELECT 1 FROM page_sources s WHERE s.slug = p.slug AND s.raw_path = ?)
              AND NOT EXISTS (
                SELECT 1 FROM page_sources s2
                WHERE s2.slug = p.slug AND s2.raw_path <> ?
              )
            ORDER BY p.type, p.slug
        """
        with closing(self.conn.execute(sql, (raw_path, raw_path))) as cursor:
            return cursor.fetchall()

    def sole_sources_under(self, prefix: str) -> list[sqlite3.Row]:
        """Pages whose only provenance lies under *prefix* (a snapshot root).

        The repository twin of :meth:`sole_sources`: a code snapshot is one
        manifest record covering every file beneath ``raw/code/<name>/``, so
        withdrawal asks this question over the prefix, not per file.
        """
        sql = """
            SELECT p.slug, p.title, p.type FROM pages p
            WHERE EXISTS (
                SELECT 1 FROM page_sources s
                WHERE s.slug = p.slug AND s.raw_path LIKE ? || '/%'
            )
              AND NOT EXISTS (
                SELECT 1 FROM page_sources s2
                WHERE s2.slug = p.slug AND s2.raw_path NOT LIKE ? || '/%'
              )
            ORDER BY p.type, p.slug
        """
        with closing(self.conn.execute(sql, (prefix, prefix))) as cursor:
            return cursor.fetchall()

    def broken_anchors(self) -> list[sqlite3.Row]:
        sql = """
            SELECT slug, raw_path, anchor FROM page_sources
            WHERE resolves = 0 ORDER BY slug
        """
        with closing(self.conn.execute(sql)) as cursor:
            return cursor.fetchall()

    def stale_pages(self, *, today: date | None = None) -> list[sqlite3.Row]:
        """Pages past their ``ttl_days``, which lint marks ``stale``."""
        now = today or date.today()
        rows: list[sqlite3.Row] = []
        sql = "SELECT * FROM pages WHERE ttl_days IS NOT NULL AND updated IS NOT NULL"
        with closing(self.conn.execute(sql)) as cursor:
            for row in cursor:
                try:
                    updated = date.fromisoformat(str(row["updated"])[:10])
                except ValueError:
                    continue
                if updated + timedelta(days=int(row["ttl_days"])) < now:
                    rows.append(row)
        return rows

    def schema_lagging(self) -> list[sqlite3.Row]:
        """Pages written against an older L3 version (design §3.2).

        Drives incremental recompilation: bumping ``schema/version.txt``
        enqueues exactly these pages instead of reprocessing the whole base.
        """
        return self.list_pages(schema_version_below=self.config.schema_version, limit=10_000)

    def duplicate_titles(self) -> list[sqlite3.Row]:
        sql = """
            SELECT lower(title) AS norm, COUNT(*) AS n, GROUP_CONCAT(slug, '|') AS slugs
            FROM pages GROUP BY norm HAVING n > 1
        """
        with closing(self.conn.execute(sql)) as cursor:
            return cursor.fetchall()

    def thin_pages(self, *, min_chars: int = 180) -> list[sqlite3.Row]:
        with closing(
            self.conn.execute(
                "SELECT slug, title, body_chars FROM pages WHERE body_chars < ? ORDER BY slug",
                (min_chars,),
            )
        ) as cursor:
            return cursor.fetchall()

    # ------------------------------------------------------------------ #
    # Contradictions
    # ------------------------------------------------------------------ #

    def _reindex_contradictions(self, repo: WikiRepo) -> int:
        """Rebuild the contradiction table from ``wiki/_inbox/`` files."""
        count = 0
        for path in repo.list_inbox():
            if not path.name.startswith("contradiction-"):
                continue
            try:
                frontmatter, _ = split_frontmatter(path.read_text(encoding="utf-8"))
            except (MarkdownError, OSError):
                continue
            if not frontmatter.get("page_a"):
                continue
            self.upsert_contradiction(
                Contradiction(
                    page_a=str(frontmatter.get("page_a", "")),
                    page_b=str(frontmatter.get("page_b", "")),
                    claim_a=str(frontmatter.get("claim_a", "")),
                    claim_b=str(frontmatter.get("claim_b", "")),
                    evidence=list(frontmatter.get("evidence") or []),
                    suggested_resolution=str(frontmatter.get("suggested_resolution", "")),
                ),
                inbox_path=relative_to_root(repo.root, path),
                status=str(frontmatter.get("status", "open")),
                created=str(frontmatter.get("created", date.today().isoformat())),
            )
            count += 1
        return count

    @staticmethod
    def contradiction_id(contradiction: Contradiction) -> str:
        payload = "|".join(
            [
                contradiction.page_a,
                contradiction.page_b,
                contradiction.claim_a,
                contradiction.claim_b,
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def upsert_contradiction(
        self,
        contradiction: Contradiction,
        *,
        inbox_path: str | None = None,
        status: str = "open",
        created: str | None = None,
    ) -> str:
        identifier = self.contradiction_id(contradiction)
        with self.conn as conn:
            conn.execute(
                """
                INSERT INTO contradictions (id, page_a, page_b, claim_a, claim_b, evidence,
                                            suggested, status, inbox_path, created)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    claim_a=excluded.claim_a, claim_b=excluded.claim_b,
                    evidence=excluded.evidence, suggested=excluded.suggested,
                    status=excluded.status, inbox_path=excluded.inbox_path
                """,
                (
                    identifier,
                    contradiction.page_a,
                    contradiction.page_b,
                    contradiction.claim_a,
                    contradiction.claim_b,
                    json.dumps(contradiction.evidence, ensure_ascii=False),
                    contradiction.suggested_resolution,
                    status,
                    inbox_path,
                    created or date.today().isoformat(),
                ),
            )
        return identifier

    def list_contradictions(self, *, status: str | None = "open") -> list[sqlite3.Row]:
        sql = "SELECT * FROM contradictions"
        params: tuple[Any, ...] = ()
        if status:
            sql += " WHERE status = ?"
            params = (status,)
        sql += " ORDER BY created DESC"
        with closing(self.conn.execute(sql, params)) as cursor:
            return cursor.fetchall()

    def resolve_contradiction(self, identifier: str, *, by: str, status: str = "resolved") -> bool:
        with self.conn as conn:
            cursor = conn.execute(
                "UPDATE contradictions SET status=?, resolved_by=?, resolved_at=? WHERE id=?",
                (status, by, datetime.now(UTC).isoformat(), identifier),
            )
        return cursor.rowcount > 0

    # ------------------------------------------------------------------ #
    # Runs / cost telemetry
    # ------------------------------------------------------------------ #

    def start_run(self, record: RunRecord) -> None:
        with self.conn as conn:
            conn.execute(
                """INSERT OR REPLACE INTO runs
                   (run_id, op, source, status, started, model) VALUES (?,?,?,?,?,?)""",
                (
                    record.run_id,
                    record.op,
                    record.source,
                    record.status,
                    record.started or datetime.now(UTC).isoformat(),
                    None,
                ),
            )

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        pages_touched: int = 0,
        detail: dict | None = None,
    ) -> None:
        with self.conn as conn:
            conn.execute(
                """UPDATE runs SET status=?, tokens_in=?, tokens_out=?, cost_usd=?,
                                   pages_touched=?, detail=?, ended=? WHERE run_id=?""",
                (
                    status,
                    tokens_in,
                    tokens_out,
                    cost_usd,
                    pages_touched,
                    json.dumps(detail or {}, ensure_ascii=False, default=str),
                    datetime.now(UTC).isoformat(),
                    run_id,
                ),
            )

    def list_runs(self, *, limit: int = 100, op: str | None = None) -> list[sqlite3.Row]:
        sql = "SELECT * FROM runs"
        params: list[Any] = []
        if op:
            sql += " WHERE op = ?"
            params.append(op)
        sql += " ORDER BY started DESC LIMIT ?"
        params.append(limit)
        with closing(self.conn.execute(sql, params)) as cursor:
            return cursor.fetchall()

    def spend_today(self) -> tuple[float, int]:
        """(USD, tokens) spent today — seeds the daily budget gate."""
        prefix = f"{date.today().isoformat()}%"
        sql = """
            SELECT COALESCE(SUM(cost_usd), 0) AS cost,
                   COALESCE(SUM(tokens_in + tokens_out), 0) AS tokens
            FROM runs WHERE started LIKE ?
        """
        with closing(self.conn.execute(sql, (prefix,))) as cursor:
            row = cursor.fetchone()
        return float(row["cost"]), int(row["tokens"])

    def cost_breakdown(self) -> dict[str, list[dict[str, Any]]]:
        """Spend grouped by operation and by day, for the cost panel."""
        by_op_sql = """
            SELECT op, COUNT(*) AS runs, COALESCE(SUM(cost_usd),0) AS cost,
                   COALESCE(SUM(tokens_in),0) AS tokens_in,
                   COALESCE(SUM(tokens_out),0) AS tokens_out
            FROM runs GROUP BY op ORDER BY cost DESC
        """
        by_day_sql = """
            SELECT substr(started, 1, 10) AS day, COUNT(*) AS runs,
                   COALESCE(SUM(cost_usd),0) AS cost,
                   COALESCE(SUM(tokens_in + tokens_out),0) AS tokens
            FROM runs GROUP BY day ORDER BY day DESC LIMIT 60
        """
        with closing(self.conn.execute(by_op_sql)) as cursor:
            by_op = [dict(row) for row in cursor]
        with closing(self.conn.execute(by_day_sql)) as cursor:
            by_day = [dict(row) for row in cursor]
        return {"by_op": by_op, "by_day": by_day}

    # ------------------------------------------------------------------ #
    # Health
    # ------------------------------------------------------------------ #

    def health(self) -> HealthMetrics:
        """The §9 metrics, all pure SQL and therefore free to compute."""
        total = self.page_count()
        if total == 0:
            return HealthMetrics()

        def scalar(sql: str, params: tuple[Any, ...] = ()) -> float:
            with closing(self.conn.execute(sql, params)) as cursor:
                row = cursor.fetchone()
            return float(row[0] or 0)

        sourced = scalar(
            """SELECT COUNT(*) FROM pages p WHERE EXISTS
               (SELECT 1 FROM page_sources s WHERE s.slug = p.slug AND s.resolves = 1)"""
        )
        orphan = scalar(
            """SELECT COUNT(*) FROM pages p WHERE NOT EXISTS
               (SELECT 1 FROM links l WHERE l.dst = p.slug)"""
        )
        edges = scalar("SELECT COUNT(*) FROM links")
        open_contradictions = int(
            scalar("SELECT COUNT(*) FROM contradictions WHERE status = 'open'")
        )
        stale = float(len(self.stale_pages()))
        lagging = len(self.schema_lagging())

        with closing(
            self.conn.execute("SELECT type, COUNT(*) AS n FROM pages GROUP BY type")
        ) as cursor:
            by_type = {row["type"]: int(row["n"]) for row in cursor}

        return HealthMetrics(
            total_pages=total,
            citation_coverage=sourced / total,
            orphan_rate=orphan / total,
            link_density=edges / total,
            open_contradictions=open_contradictions,
            stale_rate=stale / total,
            schema_lag_pages=lagging,
            by_type=by_type,
        )

    def snapshot_health(self, metrics: HealthMetrics | None = None) -> HealthMetrics:
        """Record a health datapoint so the dashboard can show a trend."""
        current = metrics or self.health()
        with self.conn as conn:
            conn.execute(
                """INSERT OR REPLACE INTO health_snapshots
                   (taken_at, total_pages, citation_coverage, orphan_rate, link_density,
                    open_contradictions, stale_rate) VALUES (?,?,?,?,?,?,?)""",
                (
                    datetime.now(UTC).isoformat(),
                    current.total_pages,
                    current.citation_coverage,
                    current.orphan_rate,
                    current.link_density,
                    current.open_contradictions,
                    current.stale_rate,
                ),
            )
        return current

    def health_history(self, *, limit: int = 60) -> list[dict[str, Any]]:
        with closing(
            self.conn.execute(
                "SELECT * FROM health_snapshots ORDER BY taken_at DESC LIMIT ?", (limit,)
            )
        ) as cursor:
            return [dict(row) for row in reversed(cursor.fetchall())]

    # ------------------------------------------------------------------ #
    # Meta
    # ------------------------------------------------------------------ #

    def set_meta(self, key: str, value: str) -> None:
        with self.conn as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", (key, value))

    def get_meta(self, key: str) -> str | None:
        with closing(self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,))) as cursor:
            row = cursor.fetchone()
        return row["value"] if row else None


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _schema_sql() -> str:
    return (resources.files("iwiki.db") / "schema.sql").read_text(encoding="utf-8")


def _chunk_page(page: Page) -> list[tuple[str, str]]:
    """Split a page into ``(section title, text)`` chunks for embedding.

    Chunking follows section boundaries rather than a fixed window, because
    these chunks exist only to point at a page worth reading — a section title
    is a far better pointer than an arbitrary slice.
    """
    body = page.body.strip()
    if not body:
        return []
    sections = split_sections(page.body)
    if not sections:
        return [("", f"{page.title}\n\n{body}"[:_CHUNK_MAX_CHARS])]

    chunks: list[tuple[str, str]] = []
    preamble = page.body[: sections[0].start].strip()
    if preamble:
        chunks.append(("", f"{page.title}\n\n{preamble}"[:_CHUNK_MAX_CHARS]))
    for section in sections:
        text = section.text(page.body).strip()
        if not text:
            continue
        header = f"{page.title} — {section.title}"
        for offset in range(0, len(text), _CHUNK_MAX_CHARS):
            piece = text[offset : offset + _CHUNK_MAX_CHARS]
            chunks.append((section.title, f"{header}\n\n{piece}"))
    return chunks

