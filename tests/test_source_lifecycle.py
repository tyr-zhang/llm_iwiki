"""Source lifecycle: which pages a source supports, and what withdrawing it touches."""

from __future__ import annotations

from helpers import write_page, write_raw


def test_pages_for_source_counts_anchors(config, seeded, db) -> None:
    db.rebuild(seeded)
    rows = {
        row["slug"]: row["anchors"]
        for row in db.pages_for_source("raw/docs/karpathy-llm-wiki.md")
    }
    assert "concept/knowledge-compilation" in rows
    assert all(count >= 1 for count in rows.values())


def test_sole_sources_excludes_pages_with_other_support(config, seeded, db) -> None:
    """A page with a second source survives the first being withdrawn."""
    raw_b = write_raw(seeded, "docs/second.md", "第二份\n材料\n")
    write_page(
        seeded, "concept/shared",
        title="共享", body="两份源都支持。\n",
        sources=["raw/docs/karpathy-llm-wiki.md#L1", f"{raw_b}#L1"],
    )
    write_page(
        seeded, "concept/only-first",
        title="仅一份", body="只有第一份源。\n",
        sources=["raw/docs/karpathy-llm-wiki.md#L2"],
    )
    db.rebuild(seeded)
    sole = {row["slug"] for row in db.sole_sources("raw/docs/karpathy-llm-wiki.md")}
    assert "concept/only-first" in sole
    assert "concept/shared" not in sole
