"""Parse the librarian's templated research notes into an ``Answer``.

The query prompt (``schema/prompts/query.md``) asks the librarian to write its
findings in a fixed five-section markdown format and says so explicitly:
"你不需要输出 JSON,后面有一个专门的转换步骤". This module is that
conversion step — deterministic, zero tokens, zero latency.

It replaces the structurer *model call* for the common case. The economics:
the librarian's notes are already shaped; paying a heavyweight model to
re-emit them as JSON cost 81 of 130 seconds on a measured run, 62% of wall
time, for a pure transcription job. Parsing in code costs microseconds.

Design contract:

* ``parse_answer_notes`` returns ``None`` — never raises — when the notes are
  structurally unusable, so the pipeline can fall back to the structurer
  without a special-case exception dance.
* Tolerance is deliberate: the notes are model output, not a wire format.
  Headings may be fenced, citation entries may be malformed, sections may be
  absent. Everything that parses is kept; what does not is skipped. The
  mechanical citation verification downstream stays the quality gate either
  way, so a slightly-wrong parse can never smuggle an unverified answer
  through — it can only produce an answer that then gets rejected or tidied.
"""

from __future__ import annotations

import re

from iwiki.models import Answer, Citation

__all__ = ["parse_answer_notes"]

# Section headings, in template order. Matched loosely (allow surrounding
# whitespace) but specifically (##, not #) — a single # is a page title, not
# a section.
_SECTIONS = ("答案", "引用", "置信度", "缺口", "值得归档")

_FENCE = re.compile(r"^\s*```(?:markdown|md)?\s*\n(.*)\n```\s*$", re.DOTALL)
# Line-level patterns must match *within* a line: \s would happily cross \n and
# glue two lines into one bogus capture. [ \t] is the horizontal-only fix.
_HEADING = re.compile(r"^##[ \t]*(.+?)[ \t]*$", re.MULTILINE)

_CITE_PAGE = re.compile(r"^[-*][ \t]*page:[ \t]*(.+?)[ \t]*$", re.MULTILINE)
_CITE_FIELD = re.compile(r"^(?:[ \t]{2,}|\t)(raw_anchor|quote):[ \t]*(.*?)[ \t]*$", re.MULTILINE)

_CONFIDENCE = {
    "high": "high",
    "medium": "medium",
    "low": "low",
    "高": "high",
    "中": "medium",
    "低": "low",
}

# A raw anchor of "-", "—", "无", "none" or empty means "no anchor".
_NO_ANCHOR = {"-", "—", "无", "none", "n/a", ""}
_NO_LIST = {"无", "-", "—", "none", "(无)"}


def parse_answer_notes(notes: str) -> Answer | None:
    """Convert templated research notes into an :class:`Answer`, or ``None``.

    ``None`` means "these notes are not in the template shape at all" — the
    signal for the pipeline to fall back to the structurer. Missing optional
    sections degrade to defaults instead; only a missing or empty answer
    section makes the notes unusable, because everything else orbits it.
    """
    text = (notes or "").strip()
    fenced = _FENCE.match(text)
    if fenced:
        text = fenced.group(1).strip()

    sections = _split_sections(text)
    answer_text = sections.get("答案", "").strip()
    if not answer_text:
        return None

    return Answer(
        text=answer_text,
        citations=_parse_citations(sections.get("引用", "")),
        confidence=_parse_confidence(sections.get("置信度", "")),
        gaps=_parse_list(sections.get("缺口", "")),
        worth_archiving=_parse_archiving(sections.get("值得归档", "")),
    )


def _split_sections(text: str) -> dict[str, str]:
    """Split on ``##`` headings, keeping only the known template sections."""
    marks = [
        (match.start(), match.group(1).strip())
        for match in _HEADING.finditer(text)
        if match.group(1).strip() in _SECTIONS
    ]
    sections: dict[str, str] = {}
    for index, (start, title) in enumerate(marks):
        body_start = text.find("\n", start)
        body_start = len(text) if body_start == -1 else body_start + 1
        body_end = marks[index + 1][0] if index + 1 < len(marks) else len(text)
        # First occurrence wins: a repeated heading is model noise, not a
        # second section.
        sections.setdefault(title, text[body_start:body_end].strip())
    return sections


def _parse_citations(block: str) -> list[Citation]:
    """Parse ``- page:`` entries with indented ``raw_anchor:``/``quote:`` fields."""
    citations: list[Citation] = []
    pages = list(_CITE_PAGE.finditer(block))
    for index, page_match in enumerate(pages):
        page = page_match.group(1).strip()
        if not page or page in _NO_LIST:
            continue
        field_start = page_match.end()
        field_end = pages[index + 1].start() if index + 1 < len(pages) else len(block)
        fields = dict(_CITE_FIELD.findall(block[field_start:field_end]))

        anchor = fields.get("raw_anchor", "").strip()
        if anchor.lower() in _NO_ANCHOR or not anchor:
            anchor = None
        quote = fields.get("quote", "").strip()
        if quote in _NO_LIST:
            quote = ""

        citations.append(Citation(page=page, raw_anchor=anchor, quote=quote))
    return citations


def _parse_confidence(block: str) -> str:
    token = block.strip().lower()
    for prefix in ("high", "medium", "low"):
        if token.startswith(prefix):
            return prefix
    for key, value in _CONFIDENCE.items():
        if token.startswith(key):
            return value
    return "medium"


def _parse_list(block: str) -> list[str]:
    text = block.strip()
    if not text or text in _NO_LIST:
        return []
    items = [
        stripped
        for line in text.splitlines()
        if (stripped := line.strip().lstrip("-*").strip()) and stripped not in _NO_LIST
    ]
    return items


def _parse_archiving(block: str) -> bool:
    token = block.strip().lower()
    return token.startswith(("yes", "true", "是", "y"))
