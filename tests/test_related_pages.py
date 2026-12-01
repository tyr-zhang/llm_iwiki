"""Related-page gathering: the material an analyst needs to judge an update."""

from __future__ import annotations

from helpers import write_raw
from iwiki.normalize import NormalizeResult
from iwiki.normalize.manifest import SourceRecord
from iwiki.pipelines.ingest import IngestPipeline


def _normalized(path: str, title: str, lines: int = 5) -> NormalizeResult:
    record = SourceRecord(path=path, sha256="x" * 64, title=title, lines=lines)
    return NormalizeResult(record=record, markdown_path=None, cached=False)  # type: ignore[arg-type]


def test_source_naming_an_existing_page_pulls_it_in(config, seeded, db) -> None:
    """A source that discusses 'knowledge compilation' must bring that page forward."""
    write_raw(
        seeded,
        "docs/new.md",
        "# 新材料\n\n本文进一步讨论知识编译在团队中的落地方式。\n",
    )
    pipeline = IngestPipeline(config, repo=seeded, db=db)
    related = pipeline._related_pages(_normalized("raw/docs/new.md", "新材料"))
    assert "concept/knowledge-compilation" in {page.slug for page in related}


def test_alias_mention_also_counts(config, seeded, db) -> None:
    """'RAG' in the text should reach the page titled 检索增强生成."""
    write_raw(seeded, "docs/new.md", "# 对比\n\n本文比较了 RAG 与新方法。\n")
    pipeline = IngestPipeline(config, repo=seeded, db=db)
    related = pipeline._related_pages(_normalized("raw/docs/new.md", "对比"))
    assert "concept/retrieval-augmented-generation" in {page.slug for page in related}


def test_unrelated_source_gathers_nothing(config, seeded, db) -> None:
    write_raw(seeded, "docs/new.md", "# 天气\n\n今天下雨,明天转晴。\n")
    pipeline = IngestPipeline(config, repo=seeded, db=db)
    assert pipeline._related_pages(_normalized("raw/docs/new.md", "天气")) == []


def test_source_pages_are_never_offered_as_update_targets(config, seeded, db) -> None:
    """Each source keeps its own summary page; overwriting another source is wrong."""
    write_raw(seeded, "docs/new.md", "# 讨论\n\n提到 Karpathy 与 llm-wiki 的提案。\n")
    pipeline = IngestPipeline(config, repo=seeded, db=db)
    related = pipeline._related_pages(_normalized("raw/docs/new.md", "讨论"))
    assert not any(page.slug.startswith("source/") for page in related)


def test_existing_block_carries_the_full_body_and_section_names(config, seeded, db) -> None:
    """Update judgements need the body, and target_sections need the heading names."""
    write_raw(seeded, "docs/new.md", "# 新\n\n知识编译的又一次讨论。\n")
    pipeline = IngestPipeline(config, repo=seeded, db=db)
    block = pipeline._existing_pages_block(_normalized("raw/docs/new.md", "新"))
    assert '<existing_page slug="concept/knowledge-compilation">' in block
    assert "解决什么问题" in block
    assert "update" in block and "unchanged" in block, "both verdicts must be spelled out"
