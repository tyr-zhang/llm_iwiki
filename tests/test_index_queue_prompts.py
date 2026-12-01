"""index.md maintenance, prompt assembly, and the single-writer queue."""

from __future__ import annotations

import os
import threading
import time

import pytest
from helpers import write_page, write_raw
from iwiki.indexmd import parse_index, rebuild_index, summarize_page
from iwiki.prompts import load_schema_prompt, render_includes
from iwiki.taskqueue import LockTimeout, RepoLock, TaskQueue


@pytest.fixture
def indexed(db, seeded):
    db.rebuild(seeded)
    return db


# --------------------------------------------------------------------------- #
# index.md
# --------------------------------------------------------------------------- #


def test_index_lists_every_page_by_category(config, seeded, indexed) -> None:
    update = rebuild_index(seeded, indexed, config)
    text = config.layout.index_md.read_text(encoding="utf-8")

    assert len(update.added) == 6
    for slug in seeded.list_slugs():
        assert slug in text
    assert "## 概念 / Concepts" in text
    assert "## 源摘要 / Sources" in text


def test_index_entries_carry_a_summary_and_metadata(config, seeded, indexed) -> None:
    rebuild_index(seeded, indexed, config)
    text = config.layout.index_md.read_text(encoding="utf-8")
    line = next(
        row for row in text.splitlines() if "concept/knowledge-compilation" in row
    )
    assert "—" in line, "an index line without a summary is a zero-information line"
    assert "confidence:high" in line
    assert "refs:" in line


def test_index_merge_is_stable_across_rebuilds(config, seeded, indexed) -> None:
    """Rebuilding twice must produce the same file.

    The rebuild reads its own previous output, so any lossy parse would make
    summaries erode a little on every ingest.
    """
    rebuild_index(seeded, indexed, config)
    first = config.layout.index_md.read_text(encoding="utf-8")
    rebuild_index(seeded, indexed, config)
    assert config.layout.index_md.read_text(encoding="utf-8") == first


def test_index_preserves_human_edits(config, seeded, indexed) -> None:
    """A human's reorganization must survive the next ingest.

    The knowledge base is theirs. An index rebuild that discards a rewritten
    summary or a regrouped section teaches people not to touch it.
    """
    rebuild_index(seeded, indexed, config)
    text = config.layout.index_md.read_text(encoding="utf-8")
    edited = text.replace(
        "— 把综合的结果本身当作正式产物保存,而非每次重新推导",
        "— 我自己改写的摘要",
    )
    edited += "\n## 我自己加的分组\n\n- 随手记的笔记\n"
    config.layout.index_md.write_text(edited, encoding="utf-8")

    rebuild_index(seeded, indexed, config)
    after = config.layout.index_md.read_text(encoding="utf-8")
    assert "我自己改写的摘要" in after


def test_index_refreshes_summaries_for_pages_just_written(config, seeded, indexed) -> None:
    """A rewritten page gets a current summary; its neighbours are left alone."""
    rebuild_index(seeded, indexed, config)
    seeded.write_page(
        "concept/knowledge-compilation",
        seeded.read_page("concept/knowledge-compilation").raw_frontmatter,
        "全新的一句话定义,与之前完全不同。\n",
    )
    indexed.rebuild(seeded)
    rebuild_index(
        seeded, indexed, config, force_refresh=frozenset({"concept/knowledge-compilation"})
    )
    text = config.layout.index_md.read_text(encoding="utf-8")
    assert "全新的一句话定义" in text


def test_index_drops_deleted_pages(config, seeded, indexed) -> None:
    rebuild_index(seeded, indexed, config)
    seeded.delete_page("entity/andrej-karpathy")
    indexed.rebuild(seeded)
    update = rebuild_index(seeded, indexed, config)

    assert "entity/andrej-karpathy" in update.removed
    assert "entity/andrej-karpathy" not in config.layout.index_md.read_text(encoding="utf-8")


def test_index_splits_into_categories_past_the_threshold(config, seeded, indexed) -> None:
    """Above the threshold the single index is itself a context bottleneck."""
    config.retrieval.hierarchical_index_threshold = 3
    update = rebuild_index(seeded, indexed, config)

    assert update.hierarchical
    root = config.layout.index_md.read_text(encoding="utf-8")
    assert "按类目切分" in root
    assert "[[index-concept|" in root

    category = (config.layout.wiki / "index-concept.md").read_text(encoding="utf-8")
    assert "concept/knowledge-compilation" in category
    assert "entity/andrej-karpathy" not in category


def test_index_recombines_when_the_base_shrinks(config, seeded, indexed) -> None:
    config.retrieval.hierarchical_index_threshold = 3
    rebuild_index(seeded, indexed, config)
    assert (config.layout.wiki / "index-concept.md").is_file()

    config.retrieval.hierarchical_index_threshold = 300
    rebuild_index(seeded, indexed, config)
    assert not (config.layout.wiki / "index-concept.md").is_file()


def test_parse_index_roundtrips_an_entry() -> None:
    entries, _ = parse_index(
        "## 概念\n\n- [[concept/x|知识编译]] — 一句摘要。 `confidence:high` `refs:7`\n"
    )
    entry = entries["concept/x"]
    assert entry.display == "知识编译"
    assert entry.summary == "一句摘要。"
    assert "confidence:high" in entry.metadata


def test_summarize_uses_the_pages_opening_line(seeded) -> None:
    """Style rules make the first line a standalone definition, so it is the
    right summary — and taking it from the page means the index cannot drift."""
    page = seeded.read_page("concept/knowledge-compilation")
    summary = summarize_page(page)
    assert summary.startswith("把综合的结果")
    assert "[[" not in summary, "wikilinks must be flattened in a summary"


def test_summarize_skips_headings_and_quotes(seeded) -> None:
    write_raw(seeded, "docs/s.md", "a\nb\n")
    page = write_page(
        seeded,
        "concept/leading-heading",
        title="X",
        body="## 小节标题\n\n> 引用块\n\n真正的第一句话。更多内容。\n",
        sources=["raw/docs/s.md#L1"],
    )
    assert summarize_page(page) == "真正的第一句话。"


# --------------------------------------------------------------------------- #
# Prompt assembly from L3
# --------------------------------------------------------------------------- #


def test_prompts_compose_the_rulebook(config) -> None:
    """Agent instructions come from versioned files, not string literals."""
    prompt = load_schema_prompt("analyst", config)
    assert "三层所有权" in prompt, "AGENTS.md should be included"
    assert "粒度规则" in prompt, "taxonomy.md should be included"
    assert "{{include" not in prompt, "every directive must be expanded"
    assert "正文语言 / language" in prompt


def test_editing_l3_changes_agent_behaviour(config) -> None:
    """The point of L3: a human edits a file and the agent follows it."""
    rules = config.layout.schema / "AGENTS.md"
    rules.write_text("# 我自己的规约\n\n只用英文写页面。\n", encoding="utf-8")

    prompt = load_schema_prompt("analyst", config)
    assert "只用英文写页面" in prompt
    assert "三层所有权" not in prompt


def test_include_cannot_escape_the_schema_directory(config) -> None:
    body = render_includes(
        "{{include: ../../../etc/passwd}}\n{{include: /etc/passwd}}", config.layout.schema
    )
    assert "root:" not in body
    assert body.strip() == ""


def test_prompts_fall_back_to_the_packaged_seed() -> None:
    """Usable before `iwiki init` has created a schema directory."""
    prompt = load_schema_prompt("editor", None)
    assert "patch_page" in prompt


def test_runtime_facts_are_appended_not_embedded(config) -> None:
    prompt = load_schema_prompt("editor", config, extra={"你负责的页面": "concept/x"})
    assert "本次运行的参数" in prompt
    assert "concept/x" in prompt


# --------------------------------------------------------------------------- #
# Single-writer lock and queue
# --------------------------------------------------------------------------- #


def test_lock_is_exclusive(config) -> None:
    lock = RepoLock(config)
    with lock.held():
        with pytest.raises(LockTimeout):
            with RepoLock(config).held(timeout_s=0.2):
                pass


def test_lock_is_released_after_use(config) -> None:
    lock = RepoLock(config)
    with lock.held():
        pass
    with lock.held(timeout_s=1.0):
        pass  # acquiring again must just work


def test_lock_serializes_concurrent_writers(config) -> None:
    """The actual guarantee: two writers never overlap."""
    lock = RepoLock(config)
    order: list[str] = []

    def worker(name: str) -> None:
        with lock.held(timeout_s=10):
            order.append(f"{name}-in")
            time.sleep(0.05)
            order.append(f"{name}-out")

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(order) == 4
    # Each writer's in/out must be adjacent — no interleaving.
    assert order[0].endswith("-in") and order[1].endswith("-out")
    assert order[2].endswith("-in") and order[3].endswith("-out")
    assert order[0][0] == order[1][0]


def test_lock_records_the_holder(config) -> None:
    lock = RepoLock(config)
    with lock.held():
        assert str(os.getpid()) in lock.path.read_text(encoding="utf-8")


def test_queue_claims_oldest_first(config) -> None:
    queue = TaskQueue(config)
    first = queue.enqueue("ingest", {"source": "a.md"})
    second = queue.enqueue("ingest", {"source": "b.md"})

    claimed = queue.claim()
    assert claimed is not None and claimed.id == first.id
    assert claimed.status == "running"
    assert queue.pending_count() == 1

    assert queue.claim().id == second.id
    assert queue.claim() is None
    queue.close()


def test_queue_records_results(config) -> None:
    queue = TaskQueue(config)
    job = queue.enqueue("lint")
    queue.claim()
    queue.finish(job.id, status="done", result={"findings": 3})

    stored = queue.get(job.id)
    assert stored is not None
    assert stored.status == "done"
    assert stored.result == {"findings": 3}
    queue.close()


def test_queue_cancel_only_affects_queued_jobs(config) -> None:
    queue = TaskQueue(config)
    pending = queue.enqueue("ingest")
    running = queue.enqueue("ingest")
    queue.claim()  # claims `pending`

    assert queue.cancel(running.id) is True
    assert queue.cancel(pending.id) is False, "a running job must not be cancelled out from under"
    queue.close()


def test_queue_reaps_orphaned_jobs(config) -> None:
    """A job stuck in `running` forever would make the queue look busy always."""
    queue = TaskQueue(config)
    queue.enqueue("ingest")
    queue.claim()

    assert queue.reap_orphans() == 1
    job = queue.list_jobs()[0]
    assert job.status == "failed"
    assert "without finishing" in job.error
    queue.close()
