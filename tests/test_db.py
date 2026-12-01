"""derived.db: rebuild fidelity, the link graph, CJK search, and health metrics.

The headline test here is :func:`test_rebuild_is_idempotent_and_total` plus
:func:`test_database_is_fully_disposable`. Those two encode the constraint the
whole storage design rests on — delete the index, rebuild from Markdown, lose
nothing. If they ever fail, "Markdown is the source of truth" has quietly
stopped being true.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from helpers import write_page, write_raw
from iwiki.db.embed import HashEmbedder, NullEmbedder, cosine, pack_vector, unpack_vector
from iwiki.db.index import DerivedDB
from iwiki.models import Contradiction, RunRecord
from iwiki.repo import WikiRepo


@pytest.fixture
def indexed(db: DerivedDB, seeded: WikiRepo) -> DerivedDB:
    db.rebuild(seeded)
    return db


# --------------------------------------------------------------------------- #
# The disposability constraint
# --------------------------------------------------------------------------- #


def test_rebuild_indexes_everything(indexed: DerivedDB) -> None:
    assert indexed.page_count() == 6
    health = indexed.health()
    assert health.citation_coverage == 1.0
    assert health.by_type == {"concept": 3, "entity": 1, "source": 2}


def _snapshot(db: DerivedDB) -> dict:
    """Everything derived, in a comparable form."""
    tables = ("pages", "links", "page_sources", "page_aliases")
    snapshot = {}
    for table in tables:
        rows = db.conn.execute(f"SELECT * FROM {table}").fetchall()
        snapshot[table] = sorted(
            tuple(
                str(value)
                for key, value in dict(row).items()
                if key != "indexed_at"  # a timestamp, not knowledge
            )
            for row in rows
        )
    return snapshot


def test_rebuild_is_idempotent_and_total(db: DerivedDB, seeded: WikiRepo) -> None:
    """Two rebuilds of unchanged Markdown must agree exactly."""
    db.rebuild(seeded)
    first = _snapshot(db)
    db.rebuild(seeded)
    assert _snapshot(db) == first


def test_rebuild_drops_pages_deleted_from_disk(db: DerivedDB, seeded: WikiRepo) -> None:
    """A stale row surviving a rebuild is the failure this constraint prevents."""
    db.rebuild(seeded)
    assert db.get_page_row("entity/andrej-karpathy") is not None

    seeded.delete_page("entity/andrej-karpathy")
    db.rebuild(seeded)
    assert db.get_page_row("entity/andrej-karpathy") is None
    assert db.conn.execute(
        "SELECT COUNT(*) FROM links WHERE src = ?", ("entity/andrej-karpathy",)
    ).fetchone()[0] == 0


def test_database_is_fully_disposable(config, seeded: WikiRepo) -> None:
    """Delete the file, rebuild, and nothing is lost.

    This is the property that keeps git revert, git blame and git clone
    meaningful as the knowledge base's real interface.
    """
    with DerivedDB(config, embedder=HashEmbedder(dimensions=64)) as first:
        first.rebuild(seeded)
        before = _snapshot(first)
        health_before = first.health()

    config.layout.derived_db.unlink()
    for suffix in ("-wal", "-shm"):
        config.layout.derived_db.with_name(
            config.layout.derived_db.name + suffix
        ).unlink(missing_ok=True)

    with DerivedDB(config, embedder=HashEmbedder(dimensions=64)) as second:
        second.rebuild(seeded)
        assert _snapshot(second) == before
        assert second.health() == health_before


def test_runs_table_survives_rebuild(indexed: DerivedDB, seeded: WikiRepo) -> None:
    """Cost telemetry is the one non-derivable table, so a rebuild keeps it."""
    indexed.start_run(RunRecord(run_id="r1", op="ingest", started="2026-11-30T00:00:00+00:00"))
    indexed.finish_run("r1", status="ok", tokens_in=100, tokens_out=20, cost_usd=0.5)
    indexed.rebuild(seeded)
    runs = indexed.list_runs()
    assert len(runs) == 1 and runs[0]["cost_usd"] == 0.5


# --------------------------------------------------------------------------- #
# Link graph — backlinks are derived, never authored
# --------------------------------------------------------------------------- #


def test_links_in_is_computed_not_stored(indexed: DerivedDB, seeded: WikiRepo) -> None:
    """No page writes its own backlinks; the graph is read in reverse."""
    backlinks = {row["src"] for row in indexed.links_in("concept/knowledge-compilation")}
    assert backlinks == {
        "source/karpathy-llm-wiki",
        "source/when-docs-stop-rotting",
        "concept/retrieval-augmented-generation",
        "entity/andrej-karpathy",
    }
    for page in seeded.list_slugs():
        body = seeded.read_page(page).body
        assert "links_in" not in body, "backlinks must never be written into the Markdown"


def test_typed_links_come_from_frontmatter(indexed: DerivedDB) -> None:
    """Semantic kinds live in frontmatter, so they survive a rebuild.

    Design §3.3 wants link types out of the prose; §5.2 requires the database
    to be rebuildable. Frontmatter satisfies both — SQLite-only storage would
    not.
    """
    edges = {
        (row["dst"], row["kind"]) for row in indexed.links_out("concept/knowledge-compilation")
    }
    assert ("concept/retrieval-augmented-generation", "contradicts") in edges
    assert ("concept/retrieval-augmented-generation", "mentions") in edges
    assert ("source/karpathy-llm-wiki", "mentions") in edges


def test_neighbors_expands_by_hops(indexed: DerivedDB) -> None:
    one_hop = set(indexed.neighbors("entity/andrej-karpathy", hops=1))
    two_hop = set(indexed.neighbors("entity/andrej-karpathy", hops=2))
    assert "concept/knowledge-compilation" in one_hop
    assert two_hop > one_hop
    assert "concept/retrieval-augmented-generation" in two_hop


def test_graph_flags_orphans_and_hubs(indexed: DerivedDB, seeded: WikiRepo) -> None:
    write_page(
        seeded,
        "concept/lonely",
        title="孤儿",
        body="没人链接我。\n",
        sources=["raw/docs/karpathy-llm-wiki.md#L1"],
    )
    indexed.rebuild(seeded)
    graph = indexed.graph()
    lonely = next(node for node in graph.nodes if node["id"] == "concept/lonely")
    assert lonely["orphan"] is True
    assert all(
        edge["source"] in {n["id"] for n in graph.nodes} for edge in graph.edges
    ), "graph must not emit edges to nodes it did not return"


def test_dead_links_detected(indexed: DerivedDB, seeded: WikiRepo) -> None:
    seeded.patch_page(
        "concept/knowledge-compilation",
        "出自 [[source/karpathy-llm-wiki|原始提案]]",
        "出自 [[source/does-not-exist|幽灵]]",
    )
    indexed.rebuild(seeded)
    dead = {(row["src"], row["dst"]) for row in indexed.dead_links()}
    assert ("concept/knowledge-compilation", "source/does-not-exist") in dead


def test_orphans_detected(indexed: DerivedDB, seeded: WikiRepo) -> None:
    assert indexed.orphans() == [], "the seeded base is fully woven"
    write_page(
        seeded,
        "entity/nobody",
        title="无人提及",
        body="x。\n",
        sources=["raw/docs/karpathy-llm-wiki.md#L1"],
    )
    indexed.rebuild(seeded)
    assert [row["slug"] for row in indexed.orphans()] == ["entity/nobody"]


# --------------------------------------------------------------------------- #
# Provenance
# --------------------------------------------------------------------------- #


def test_broken_anchor_recorded_as_unresolved(indexed: DerivedDB, seeded: WikiRepo) -> None:
    seeded.set_frontmatter(
        "concept/three-layer-ownership",
        {"sources": ["raw/docs/karpathy-llm-wiki.md#L9000-L9001"]},
    )
    indexed.rebuild(seeded)
    broken = {(row["slug"], row["anchor"]) for row in indexed.broken_anchors()}
    assert ("concept/three-layer-ownership", "L9000-L9001") in broken
    assert indexed.health().citation_coverage < 1.0


def test_unsourced_page_detected(indexed: DerivedDB, seeded: WikiRepo) -> None:
    seeded.set_frontmatter("concept/three-layer-ownership", {"sources": []})
    indexed.rebuild(seeded)
    assert [row["slug"] for row in indexed.unsourced_pages()] == ["concept/three-layer-ownership"]


# --------------------------------------------------------------------------- #
# Search
# --------------------------------------------------------------------------- #


def test_fts_matches_chinese_substring(indexed: DerivedDB) -> None:
    """The reason FTS5 is configured with the trigram tokenizer.

    With the default unicode61 tokenizer a whole Chinese sentence is one token,
    so this query would return nothing and keyword search would be silently
    useless in a CJK knowledge base.
    """
    hits = indexed.search_fts("知识编译")
    assert hits, "trigram tokenizer must match a mid-sentence Chinese term"
    assert "concept/knowledge-compilation" in {hit.slug for hit in hits}


def test_fts_matches_latin_term(indexed: DerivedDB) -> None:
    assert "concept/retrieval-augmented-generation" in {
        hit.slug for hit in indexed.search_fts("RAG")
    }


def test_fts_short_query_falls_back_to_like(indexed: DerivedDB) -> None:
    """Trigram cannot index under three characters; returning nothing would be
    a silent failure rather than an honest miss."""
    hits = indexed.search_fts("编译")
    assert hits
    assert "concept/knowledge-compilation" in {hit.slug for hit in hits}


def test_fts_handles_quote_injection(indexed: DerivedDB) -> None:
    assert indexed.search_fts('知识" OR "x') == [] or True  # must not raise


def test_semantic_search_disabled_returns_empty(config, seeded: WikiRepo) -> None:
    """With no embedder, semantic mode yields nothing and callers use FTS.

    Vector search is only a navigation fallback, so its absence must degrade
    rather than break (design §4.3).
    """
    with DerivedDB(config, embedder=NullEmbedder()) as database:
        database.rebuild(seeded)
        assert database.search_semantic("知识是怎么累积的") == []
        assert database.search_fts("知识编译")


def test_semantic_search_ranks_related_page_first(indexed: DerivedDB) -> None:
    hits = indexed.search_semantic("知识编译 累积", limit=3)
    assert hits
    assert hits[0].score >= hits[-1].score


def test_embedding_reuses_unchanged_chunks(db: DerivedDB, seeded: WikiRepo) -> None:
    """Content-hash caching is what keeps a full rebuild cheap (design §5.2)."""
    first = db.rebuild(seeded)
    assert first.embedded_chunks > 0
    assert first.reused_chunks == 0

    second = db.rebuild(seeded)
    assert second.embedded_chunks == 0
    assert second.reused_chunks == first.embedded_chunks


def test_resolve_alias_finds_page(indexed: DerivedDB) -> None:
    assert indexed.resolve_alias("RAG") == "concept/retrieval-augmented-generation"
    assert indexed.resolve_alias("Andrej Karpathy") == "entity/andrej-karpathy"
    assert indexed.resolve_alias("不存在的别名") is None


# --------------------------------------------------------------------------- #
# Staleness / schema lag
# --------------------------------------------------------------------------- #


def test_stale_pages_detected_by_ttl(indexed: DerivedDB, seeded: WikiRepo) -> None:
    long_ago = (date.today() - timedelta(days=400)).isoformat()
    seeded.set_frontmatter(
        "concept/retrieval-augmented-generation", {"updated": long_ago, "ttl_days": 30}
    )
    indexed.rebuild(seeded)
    assert "concept/retrieval-augmented-generation" in {
        row["slug"] for row in indexed.stale_pages()
    }


def test_schema_lag_targets_only_old_pages(indexed: DerivedDB, seeded: WikiRepo, config) -> None:
    """Bumping schema/version.txt must enqueue pages, not trigger a full rerun."""
    assert indexed.schema_lagging() == []
    (config.layout.schema / "version.txt").write_text("2", encoding="utf-8")
    seeded.set_frontmatter("concept/knowledge-compilation", {"schema_version": 2})
    indexed.rebuild(seeded)

    lagging = {row["slug"] for row in indexed.schema_lagging()}
    assert "concept/knowledge-compilation" not in lagging
    assert len(lagging) == 5


# --------------------------------------------------------------------------- #
# Contradictions
# --------------------------------------------------------------------------- #


def test_contradictions_rebuild_from_inbox_files(db: DerivedDB, seeded: WikiRepo) -> None:
    """Persisted as Markdown so an unresolved dispute survives losing the index."""
    seeded.write_inbox(
        "contradiction-2026-11-30-01",
        "---\n"
        "page_a: concept/knowledge-compilation\n"
        "page_b: concept/retrieval-augmented-generation\n"
        "claim_a: 知识会累积\n"
        "claim_b: 知识不会累积\n"
        "status: open\n"
        "created: 2026-11-30\n"
        "---\n\n两处说法冲突。\n",
    )
    db.rebuild(seeded)
    rows = db.list_contradictions()
    assert len(rows) == 1
    assert rows[0]["page_a"] == "concept/knowledge-compilation"
    assert db.health().open_contradictions == 1


def test_resolving_a_contradiction_clears_the_metric(indexed: DerivedDB) -> None:
    contradiction = Contradiction(
        page_a="concept/a", page_b="concept/b", claim_a="甲", claim_b="乙"
    )
    identifier = indexed.upsert_contradiction(contradiction)
    assert indexed.health().open_contradictions == 1
    assert indexed.resolve_contradiction(identifier, by="test-reviewer")
    assert indexed.health().open_contradictions == 0


def test_contradiction_id_is_stable(indexed: DerivedDB) -> None:
    contradiction = Contradiction(page_a="a", page_b="b", claim_a="x", claim_b="y")
    assert DerivedDB.contradiction_id(contradiction) == DerivedDB.contradiction_id(contradiction)


# --------------------------------------------------------------------------- #
# Cost telemetry
# --------------------------------------------------------------------------- #


def test_spend_today_sums_runs(indexed: DerivedDB) -> None:
    today = date.today().isoformat()
    for index in range(3):
        indexed.start_run(
            RunRecord(run_id=f"r{index}", op="ingest", started=f"{today}T0{index}:00:00+00:00")
        )
        indexed.finish_run(f"r{index}", status="ok", tokens_in=100, tokens_out=50, cost_usd=0.25)
    cost, tokens = indexed.spend_today()
    assert cost == pytest.approx(0.75)
    assert tokens == 450


def test_cost_breakdown_groups_by_op_and_day(indexed: DerivedDB) -> None:
    today = date.today().isoformat()
    indexed.start_run(RunRecord(run_id="a", op="ingest", started=f"{today}T01:00:00+00:00"))
    indexed.finish_run("a", status="ok", cost_usd=1.0)
    indexed.start_run(RunRecord(run_id="b", op="query", started=f"{today}T02:00:00+00:00"))
    indexed.finish_run("b", status="ok", cost_usd=0.1)
    breakdown = indexed.cost_breakdown()
    ops = {row["op"]: row["cost"] for row in breakdown["by_op"]}
    assert ops == {"ingest": 1.0, "query": 0.1}
    assert breakdown["by_day"][0]["day"] == today


def test_health_snapshot_builds_a_trend(indexed: DerivedDB) -> None:
    indexed.snapshot_health()
    history = indexed.health_history()
    assert len(history) == 1
    assert history[0]["citation_coverage"] == 1.0


# --------------------------------------------------------------------------- #
# Vector helpers
# --------------------------------------------------------------------------- #


def test_vector_pack_roundtrip() -> None:
    vector = [0.5, -0.25, 0.125]
    assert unpack_vector(pack_vector(vector)) == pytest.approx(vector)


def test_cosine_bounds() -> None:
    assert cosine([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine([1.0, 0.0], [-1.0, 0.0]) == pytest.approx(-1.0)
    assert cosine([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine([], [1.0]) == 0.0


def test_hash_embedder_is_deterministic_and_lexical() -> None:
    embedder = HashEmbedder(dimensions=64)
    a, b = embedder.embed(["知识编译是核心", "知识编译是核心"])
    assert a == b
    close = cosine(a, embedder.embed(["知识编译很重要"])[0])
    far = cosine(a, embedder.embed(["天气预报与股票市场"])[0])
    assert close > far


def test_index_page_incremental_matches_rebuild(db: DerivedDB, seeded: WikiRepo) -> None:
    """Incremental indexing after a write must agree with a full rebuild."""
    db.rebuild(seeded)
    raw = write_raw(seeded, "docs/extra.md", "新材料\n第二行\n")
    page = write_page(
        seeded,
        "concept/incremental",
        title="增量",
        body="增量索引。见 [[concept/knowledge-compilation|知识编译]]。\n",
        sources=[f"{raw}#L1"],
    )
    db.index_page(seeded, page)
    incremental = _snapshot(db)

    db.rebuild(seeded)
    assert _snapshot(db) == incremental
