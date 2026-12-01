"""Per-page update judgements: the analyst answers the question for every related page.

The change turns an implicit choice ("maybe update") into an explicit verdict per
page, and makes a skipped page visible instead of silently ignored.
"""

from __future__ import annotations

from helpers import write_raw
from iwiki.normalize import NormalizeResult
from iwiki.normalize.manifest import SourceRecord
from iwiki.pipelines.ingest import IngestPipeline
from iwiki.pipelines.plan_parser import parse_judgements, parse_research_record

RECORD = """## 源摘要

讨论知识编译与增量索引的关系。

## 源页面

- slug: source/new
  title: 新材料
  action: create
  evidence: raw/docs/new.md#L1-L3

## 既有页面判定

- concept/knowledge-compilation: update 与相邻概念的区别, 存疑与边界
- concept/retrieval-augmented-generation: unchanged 只顺带提及,没有新的事实
"""


def test_parses_both_verdicts() -> None:
    verdicts = parse_judgements(RECORD)
    assert verdicts["concept/knowledge-compilation"][0] == "update"
    assert verdicts["concept/knowledge-compilation"][1] == [
        "与相邻概念的区别",
        "存疑与边界",
    ]
    assert verdicts["concept/retrieval-augmented-generation"][0] == "unchanged"
    assert "顺带提及" in verdicts["concept/retrieval-augmented-generation"][2]


def test_update_verdict_becomes_a_targeted_proposal() -> None:
    plan = parse_research_record(RECORD)
    updates = [page for page in plan.all_pages() if page.action == "update"]
    assert [page.slug for page in updates] == ["concept/knowledge-compilation"]
    assert updates[0].target_sections == ["与相邻概念的区别", "存疑与边界"]
    assert not updates[0].is_high_risk, "a sectioned update is routine, not a rewrite"


def test_unchanged_verdict_produces_no_change() -> None:
    plan = parse_research_record(RECORD)
    assert "concept/retrieval-augmented-generation" not in {
        page.slug for page in plan.all_pages()
    }


def test_judgement_headings_are_recognised_in_english() -> None:
    plan = parse_research_record(
        "## Existing page judgements\n\n"
        "- concept/x: update Intro\n"
    )
    assert any(page.slug == "concept/x" and page.action == "update" for page in plan.all_pages())


def test_unjudged_related_page_is_raised_for_a_human(config, seeded, db) -> None:
    """A related page the analyst never answered must be visible, not dropped."""
    write_raw(seeded, "docs/new.md", "# 新\n\n知识编译的又一次讨论。\n")
    record = SourceRecord(path="raw/docs/new.md", sha256="x" * 64, title="新", lines=3)
    normalized = NormalizeResult(record=record, markdown_path=None, cached=False)  # type: ignore[arg-type]
    pipeline = IngestPipeline(config, repo=seeded, db=db)
    plan = parse_research_record(RECORD.replace("concept/knowledge-compilation: update", "# 略"))

    gaps = pipeline._judgement_gaps(plan, normalized, judged=set())
    assert any("concept/knowledge-compilation" in gap for gap in gaps)


def test_judged_pages_are_not_raised_again(config, seeded, db) -> None:
    write_raw(seeded, "docs/new.md", "# 新\n\n知识编译的又一次讨论。\n")
    record = SourceRecord(path="raw/docs/new.md", sha256="x" * 64, title="新", lines=3)
    normalized = NormalizeResult(record=record, markdown_path=None, cached=False)  # type: ignore[arg-type]
    pipeline = IngestPipeline(config, repo=seeded, db=db)
    plan = parse_research_record(RECORD)

    gaps = pipeline._judgement_gaps(
        plan,
        normalized,
        judged={"concept/knowledge-compilation", "concept/retrieval-augmented-generation"},
    )
    assert gaps == []
