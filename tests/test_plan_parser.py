"""Parsing the analyst's research record.

The record format is ours, so reading it is deterministic work. This parser
exists because the LLM structuring step was the most fragile link in the chain
— it failed twice in live testing, once silently, converting an 18k-token
analysis into ``{"concepts":[],"entities":[],...}``. A parser cannot lose
entries that way.

So these tests lean on two things: that a well-formed record is read
*completely*, and that a loosely-formed one degrades to an empty plan (the
caller's signal to fall back) rather than to a wrong one.
"""

from __future__ import annotations

import pytest

from iwiki.pipelines.plan_parser import parse_research_record

RECORD = """## 源摘要

NIPS 2017 的 Transformer 论文,用自注意力完全替代循环与卷积结构。
提出编码器-解码器各 6 层的架构。

## 源页面

- slug: source/attention
  title: Attention Is All You Need
  action: create
  evidence: raw/docs/attention.md#L1-L40
  rationale: 本次 ingest 的源摘要页。

## 实体页面

- slug: entity/transformer
  title: Transformer
  action: create
  target_sections: -
  evidence: raw/docs/attention.md#L55-L80, raw/docs/attention.md#L180-L196
  rationale: 论文提出的具名模型架构。

- slug: entity/vaswani
  title: Ashish Vaswani
  action: create
  evidence: raw/docs/attention.md#L13
  rationale: 第一作者。

## 概念页面

- slug: concept/self-attention
  title: 自注意力
  action: create
  evidence: raw/docs/attention.md#L105-L180
  rationale: 论文的核心机制。

- slug: concept/knowledge-compilation
  title: 知识编译
  action: update
  target_sections: 与相邻概念的区别, 在本库中的脉络
  evidence: raw/docs/attention.md#L41-L48
  rationale: 既有页面需要补充对照。

## 链接

- source/attention -> entity/transformer : mentions
- source/attention -> concept/self-attention : mentions
- entity/transformer -> concept/self-attention : part_of
- concept/self-attention -> concept/knowledge-compilation : contradicts

## 矛盾

- page_a: concept/self-attention
  page_b: concept/knowledge-compilation
  claim_a: 注意力足以替代循环结构
  claim_b: 循环结构在长序列上仍有优势
  evidence: raw/docs/attention.md#L43-L53
  suggested_resolution: 两者针对的序列长度不同,可能不是真矛盾。

## 需要人工介入

- 源第 220 行附近的表格在转换后丢失了列对齐,数字对应关系需人工核对
"""


def test_parses_every_page() -> None:
    """A parser either reads the entries or it does not — it cannot drop some."""
    plan = parse_research_record(RECORD)
    slugs = {page.slug for page in plan.all_pages()}
    assert slugs == {
        "source/attention",
        "entity/transformer",
        "entity/vaswani",
        "concept/self-attention",
        "concept/knowledge-compilation",
    }
    assert plan.est_pages_touched == 5


def test_parses_page_fields() -> None:
    plan = parse_research_record(RECORD)
    transformer = next(p for p in plan.all_pages() if p.slug == "entity/transformer")
    assert transformer.type == "entity"
    assert transformer.action == "create"
    assert transformer.title == "Transformer"
    assert transformer.evidence == [
        "raw/docs/attention.md#L55-L80",
        "raw/docs/attention.md#L180-L196",
    ]
    assert transformer.target_sections == [], "a '-' placeholder must not become a section"
    assert "具名模型架构" in transformer.rationale


def test_parses_target_sections_for_an_update() -> None:
    """Without these, the update is judged a whole-page rewrite and gated."""
    plan = parse_research_record(RECORD)
    page = next(p for p in plan.all_pages() if p.action == "update")
    assert page.target_sections == ["与相邻概念的区别", "在本库中的脉络"]
    assert not page.is_high_risk


def test_parses_typed_links() -> None:
    plan = parse_research_record(RECORD)
    edges = {(link.src, link.dst, link.kind) for link in plan.links}
    assert ("entity/transformer", "concept/self-attention", "part_of") in edges
    assert ("concept/self-attention", "concept/knowledge-compilation", "contradicts") in edges
    assert ("source/attention", "entity/transformer", "mentions") in edges


def test_parses_contradictions_and_needs_human() -> None:
    plan = parse_research_record(RECORD)
    assert len(plan.contradictions) == 1
    contradiction = plan.contradictions[0]
    assert contradiction.page_a == "concept/self-attention"
    assert "循环结构" in contradiction.claim_b
    assert contradiction.evidence == ["raw/docs/attention.md#L43-L53"]
    assert "不是真矛盾" in contradiction.suggested_resolution

    assert len(plan.needs_human) == 1
    assert "列对齐" in plan.needs_human[0]


def test_sets_source_slug_from_the_source_page() -> None:
    plan = parse_research_record(RECORD)
    assert plan.source_slug == "source/attention"
    assert plan.source_title == "Attention Is All You Need"
    assert "Transformer" in plan.source_summary


def test_empty_markers_are_not_content() -> None:
    """Models write 「无」 for an empty section; it must not become an item."""
    plan = parse_research_record(
        RECORD.replace(
            "- 源第 220 行附近的表格在转换后丢失了列对齐,数字对应关系需人工核对", "无"
        ).replace(
            """- page_a: concept/self-attention
  page_b: concept/knowledge-compilation
  claim_a: 注意力足以替代循环结构
  claim_b: 循环结构在长序列上仍有优势
  evidence: raw/docs/attention.md#L43-L53
  suggested_resolution: 两者针对的序列长度不同,可能不是真矛盾。""",
            "无",
        )
    )
    assert plan.needs_human == []
    assert plan.contradictions == []


# --------------------------------------------------------------------------- #
# Tolerance — models format loosely
# --------------------------------------------------------------------------- #


def test_tolerates_full_width_colons_and_missing_bullets() -> None:
    plan = parse_research_record(
        "## 概念页面\n\n"
        "slug：concept/x\n"
        "title：某概念\n"
        "action：create\n"
        "evidence：raw/docs/a.md#L1-L5\n"
    )
    assert [page.slug for page in plan.all_pages()] == ["concept/x"]
    assert plan.concepts[0].title == "某概念"


def test_tolerates_english_headings() -> None:
    plan = parse_research_record(
        "## Concepts\n\n- slug: concept/x\n  action: create\n  evidence: raw/a.md#L1\n"
    )
    assert plan.concepts and plan.concepts[0].slug == "concept/x"


def test_skips_invalid_slugs_rather_than_failing() -> None:
    """A partial plan the model can complete beats no plan at all."""
    plan = parse_research_record(
        "## 概念页面\n\n"
        "- slug: NotAValidSlug\n  action: create\n\n"
        "- slug: concept/good\n  action: create\n  evidence: raw/a.md#L1\n"
    )
    assert [page.slug for page in plan.all_pages()] == ["concept/good"]


def test_duplicate_slugs_collapse() -> None:
    plan = parse_research_record(
        "## 概念页面\n\n"
        "- slug: concept/x\n  action: create\n\n"
        "## 实体页面\n\n"
        "- slug: concept/x\n  action: update\n"
    )
    assert len([page for page in plan.all_pages() if page.slug == "concept/x"]) == 1


def test_links_to_unplanned_pages_are_dropped() -> None:
    """A malformed arrow must not become a dead edge in the graph."""
    plan = parse_research_record(
        "## 概念页面\n\n- slug: concept/x\n  action: create\n\n"
        "## 链接\n\n"
        "- concept/x -> concept/y : mentions\n"
        "- 随便写的一行 -> 另一行\n"
        "- nothing/real -> also/fake : mentions\n"
    )
    edges = {(link.src, link.dst) for link in plan.links}
    assert edges == {("concept/x", "concept/y")}


def test_unknown_link_kind_falls_back_to_mentions() -> None:
    plan = parse_research_record(
        "## 概念页面\n\n- slug: concept/x\n  action: create\n\n"
        "## 链接\n\n- concept/x -> concept/y : invented_kind\n"
    )
    assert plan.links[0].kind == "mentions"


def test_unknown_action_falls_back_to_create() -> None:
    plan = parse_research_record(
        "## 概念页面\n\n- slug: concept/x\n  action: 大改\n  evidence: raw/a.md#L1\n"
    )
    assert plan.concepts[0].action == "create"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "这不是一份调研记录,只是一段自由文本。",
        "## 一些别的标题\n\n内容无关。",
        "我决定不按格式输出,直接说:这篇论文讲了 Transformer。",
    ],
)
def test_unparseable_record_yields_an_empty_plan(text: str) -> None:
    """Empty is the caller's signal to fall back, not a claim of 'found nothing'."""
    plan = parse_research_record(text)
    assert plan.est_pages_touched == 0
