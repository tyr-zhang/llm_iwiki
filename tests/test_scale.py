"""Behaviour at scale: the hierarchical index path, exercised with many pages.

Real scale (200-500 pages) costs too much to run in CI, so these tests use the
threshold to reach the hierarchical code path with a small, fast base. What
they guard is structural: the switch must not drop pages or leave a dangling
category index, and the root must stay short.
"""

from __future__ import annotations

from helpers import write_page, write_raw
from iwiki.indexmd import rebuild_index


def _populate(repo, count: int) -> None:
    raw = write_raw(repo, "docs/bulk.md", "\n".join(f"第 {i} 行的内容。" for i in range(1, 60)))
    for index in range(count):
        write_page(
            repo,
            f"concept/topic-{index:03d}",
            title=f"主题 {index}",
            body=f"主题 {index} 的一句话定义。\n",
            sources=[f"{raw}#L{(index % 50) + 1}"],
        )
    repo.commit("test: bulk population")


def test_hierarchical_switch_keeps_every_page_listed(config, seeded, db) -> None:
    _populate(seeded, 40)
    config.retrieval.hierarchical_index_threshold = 20
    db.rebuild(seeded)
    update = rebuild_index(seeded, db, config)

    assert update.hierarchical
    category = (config.layout.wiki / "index-concept.md").read_text(encoding="utf-8")
    for index in range(40):
        assert f"concept/topic-{index:03d}" in category, f"page {index} fell out of the index"


def test_root_index_stays_short_at_scale(config, seeded, db) -> None:
    """The root is the file every query reads first; it must not regrow into the bottleneck."""
    _populate(seeded, 120)
    config.retrieval.hierarchical_index_threshold = 20
    db.rebuild(seeded)
    rebuild_index(seeded, db, config)

    root = config.layout.index_md.read_text(encoding="utf-8")
    assert "concept/topic-" not in root, "individual pages belong in category indexes"
    assert len(root) < 3000


def test_switch_back_below_threshold_leaves_no_stale_category(config, seeded, db) -> None:
    _populate(seeded, 30)
    config.retrieval.hierarchical_index_threshold = 20
    db.rebuild(seeded)
    rebuild_index(seeded, db, config)
    assert (config.layout.wiki / "index-concept.md").is_file()

    config.retrieval.hierarchical_index_threshold = 1000
    rebuild_index(seeded, db, config)
    assert not (config.layout.wiki / "index-concept.md").is_file()
    assert "concept/topic-000" in config.layout.index_md.read_text(encoding="utf-8")
