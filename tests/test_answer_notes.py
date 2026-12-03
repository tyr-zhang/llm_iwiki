"""The deterministic answer-notes parser, table-driven.

This parser replaces a model call — the entire point of M1 in the latency
work. So its tests are deliberately pedantic: every tolerance the docstring
promises is pinned here, because a silent mis-parse would route queries to
the slow fallback (best case) or shape a subtly wrong answer (worst case,
and the reason mechanical citation verification still gates the result).
"""

from __future__ import annotations

import pytest

from iwiki.pipelines.answer_notes import parse_answer_notes

TEMPLATE = """## 答案

知识编译把综合的结果当作正式产物保存。

## 引用

- page: concept/knowledge-compilation
  raw_anchor: raw/docs/karpathy-llm-wiki.md#L3-L5
  quote: 把综合的结果本身当作正式产物保存

## 置信度

high

## 缺口

- 缺少大规模团队的实践数据

## 值得归档

no
"""


def test_happy_path():
    answer = parse_answer_notes(TEMPLATE)
    assert answer is not None
    assert answer.text.strip() == "知识编译把综合的结果当作正式产物保存。"
    assert [citation.model_dump() for citation in answer.citations] == [
        {
            "page": "concept/knowledge-compilation",
            "raw_anchor": "raw/docs/karpathy-llm-wiki.md#L3-L5",
            "quote": "把综合的结果本身当作正式产物保存",
        }
    ]
    assert answer.confidence == "high"
    assert answer.gaps == ["缺少大规模团队的实践数据"]
    assert answer.worth_archiving is False


def test_fenced_notes_parse_the_same():
    answer = parse_answer_notes(f"```markdown\n{TEMPLATE}\n```")
    assert answer is not None
    assert answer.text.strip() == "知识编译把综合的结果当作正式产物保存。"


def test_missing_optional_sections_degrade_to_defaults():
    minimal = "## 答案\n\n库里没有这方面的材料。\n"
    answer = parse_answer_notes(minimal)
    assert answer is not None
    assert answer.citations == []
    assert answer.confidence == "medium"
    assert answer.gaps == []
    assert answer.worth_archiving is False


@pytest.mark.parametrize(
    "notes",
    ["", "只是一段没有小节的自由文本。", "## 引用\n\n- page: x\n", "# 答案\n\n单井号是标题。\n"],
)
def test_unusable_notes_return_none(notes):
    # No answer section (or no sections at all) means the fallback fires.
    assert parse_answer_notes(notes) is None


def test_no_anchor_markers_map_to_none():
    notes = TEMPLATE.replace(
        "raw_anchor: raw/docs/karpathy-llm-wiki.md#L3-L5", "raw_anchor: -"
    )
    answer = parse_answer_notes(notes)
    assert answer is not None
    assert answer.citations[0].raw_anchor is None


def test_malformed_citation_entries_are_skipped():
    notes = TEMPLATE.replace(
        "- page: concept/knowledge-compilation",
        "- page: \n- page: concept/knowledge-compilation",
    )
    answer = parse_answer_notes(notes)
    assert answer is not None
    assert len(answer.citations) == 1
    assert answer.citations[0].page == "concept/knowledge-compilation"


def test_empty_lists_and_wu_markers():
    notes = TEMPLATE.replace(
        "## 缺口\n\n- 缺少大规模团队的实践数据", "## 缺口\n\n无"
    )
    answer = parse_answer_notes(notes)
    assert answer is not None
    assert answer.gaps == []


@pytest.mark.parametrize("marker", ["yes", "yes。", "是", "true", "YES"])
def test_archiving_yes_variants(marker):
    notes = TEMPLATE.replace("## 值得归档\n\nno", f"## 值得归档\n\n{marker}")
    answer = parse_answer_notes(notes)
    assert answer is not None
    assert answer.worth_archiving is True


@pytest.mark.parametrize("marker", ["no", "否", "false", "n"])
def test_archiving_no_variants(marker):
    notes = TEMPLATE.replace("## 值得归档\n\nno", f"## 值得归档\n\n{marker}")
    answer = parse_answer_notes(notes)
    assert answer is not None
    assert answer.worth_archiving is False


@pytest.mark.parametrize(
    ("value", "expected"),
    [("high", "high"), ("HIGH", "high"), ("low", "low"), ("中", "medium")],
)
def test_confidence_variants(value, expected):
    notes = TEMPLATE.replace("## 置信度\n\nhigh", f"## 置信度\n\n{value}")
    answer = parse_answer_notes(notes)
    assert answer is not None
    assert answer.confidence == expected


def test_confidence_chinese():
    notes = TEMPLATE.replace("## 置信度\n\nhigh", "## 置信度\n\n低")
    answer = parse_answer_notes(notes)
    assert answer is not None
    assert answer.confidence == "low"


def test_confidence_unknown_defaults_to_medium():
    notes = TEMPLATE.replace("## 置信度\n\nhigh", "## 置信度\n\n说不清")
    answer = parse_answer_notes(notes)
    assert answer is not None
    assert answer.confidence == "medium"


def test_repeated_heading_first_occurrence_wins():
    notes = (
        "## 答案\n\n第一版答案。\n\n## 答案\n\n第二版答案。\n"
    )
    answer = parse_answer_notes(notes)
    assert answer is not None
    assert answer.text.strip() == "第一版答案。"


def test_citation_without_quote():
    notes = TEMPLATE.replace(
        "  quote: 把综合的结果本身当作正式产物保存", "  quote: -"
    )
    answer = parse_answer_notes(notes)
    assert answer is not None
    assert answer.citations[0].quote == ""
