"""Parse the analyst's research record into an :class:`IngestPlan`.

The record format is specified in ``schema/prompts/analyst.md`` — our own
format, written by us, for us. Parsing it is therefore deterministic work, and
by now the pattern is familiar: deterministic work belongs in code (design
§4.1).

This exists because the LLM structuring step was the most fragile link in the
chain. It failed twice in live testing, the second time silently: handed an
18k-token research record, the structurer returned
``{"concepts":[],"entities":[],...}`` — schema-valid, and a complete loss of
the analysis. A parser cannot do that. It either reads the entries or it does
not, and when it does not the pipeline still falls back to the model.

Deliberately tolerant, because models format loosely: ``slug:`` and ``- slug:``
both work, section headings are matched by keyword rather than exact text, and
Chinese or ASCII punctuation are equivalent. A field it cannot understand is
skipped rather than fatal — a partial plan the model can complete beats no
plan at all.
"""

from __future__ import annotations

import re

from iwiki.markdown import is_valid_slug
from iwiki.models import Contradiction, IngestPlan, ProposedLink, ProposedPage

__all__ = ["parse_research_record"]

_HEADING = re.compile(r"^#{1,4}\s*(?P<title>.+?)\s*$", re.MULTILINE)
# "- slug: concept/x" or "slug: concept/x", ASCII or full-width colon.
# The full-width form is written as \uff1a rather than literally: the two are
# indistinguishable at a glance, which is how the first version of this
# pattern silently matched only ASCII.
_FIELD = re.compile(
    r"^\s*(?:[-*]\s*)?(?P<key>[A-Za-z_]+)\s*[:\uff1a]\s*(?P<value>.*?)\s*$"
)
# "source/x -> concept/y : mentions"
_LINK = re.compile(
    r"^\s*[-*]?\s*(?P<src>[\w./-]+)\s*(?:->|→|=>)\s*(?P<dst>[\w./-]+)"
    r"(?:\s*[:\uff1a]\s*(?P<kind>[\w_]+))?\s*$"
)
_BULLET = re.compile(r"^\s*[-*]\s+(?P<text>.+?)\s*$")

_SECTION_KINDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("summary", ("源摘要", "摘要", "summary")),
    ("source", ("源页面", "source page", "sources")),
    ("entity", ("实体页面", "实体", "entities", "entity")),
    ("concept", ("概念页面", "概念", "concepts", "concept")),
    ("synthesis", ("综述页面", "综述", "syntheses", "synthesis")),
    ("links", ("链接", "links")),
    ("contradictions", ("矛盾", "contradiction")),
    ("needs_human", ("需要人工", "人工介入", "needs human", "needs_human")),
    ("judgements", ("既有页面判定", "既有页面", "existing page", "judgement", "judgment")),
)

_VALID_KINDS = frozenset({"mentions", "defines", "contradicts", "supersedes", "part_of"})
_EMPTY_MARKERS = frozenset({"无", "none", "(无)", "（无）", "n/a", "-", "—"})


_JUDGEMENT = re.compile(
    r"^\s*[-*]?\s*(?P<slug>[a-z]+/[\w.-]+)\s*[:：]\s*"
    r"(?P<verdict>update|unchanged)\b\s*[:：—\-]?\s*(?P<rest>.*)$",
    re.IGNORECASE,
)


def parse_judgements(text: str) -> dict[str, tuple[str, list[str], str]]:
    """Read the per-page update judgements: slug -> (verdict, sections, reason).

    One line per existing page, in the form ``slug: update | unchanged``.
    Update lines carry their sections after the verdict, separated by commas.
    """
    found: dict[str, tuple[str, list[str], str]] = {}
    for line in text.splitlines():
        match = _JUDGEMENT.match(line)
        if match is None:
            continue
        verdict = match.group("verdict").lower()
        rest = match.group("rest").strip()
        sections = _split_list(rest) if verdict == "update" else []
        reason = "" if verdict == "update" else rest
        found[match.group("slug")] = (verdict, sections, reason)
    return found


def parse_research_record(text: str) -> IngestPlan:
    """Build a plan from a research record. Returns an empty plan on no match.

    An empty result is the caller's signal to fall back to the LLM
    structurer — it means the record did not follow the format, not that the
    analyst found nothing.
    """
    sections = _split_sections(text)
    plan = IngestPlan(source_summary=_clean_block(sections.get("summary", "")))

    for kind, bucket in (
        ("source", plan.entities),
        ("entity", plan.entities),
        ("concept", plan.concepts),
        ("synthesis", plan.syntheses),
    ):
        for page in _parse_pages(sections.get(kind, ""), default_type=kind):
            if not any(existing.slug == page.slug for existing in plan.all_pages()):
                bucket.append(page)

    plan.links.extend(_parse_links(sections.get("links", "")))
    plan.contradictions.extend(_parse_contradictions(sections.get("contradictions", "")))
    plan.needs_human.extend(_parse_bullets(sections.get("needs_human", "")))
    _apply_judgements(plan, sections.get("judgements", ""))

    known = {page.slug for page in plan.all_pages()}
    source_page = next((page for page in plan.all_pages() if page.type == "source"), None)
    if source_page is not None:
        plan.source_slug = source_page.slug
        plan.source_title = source_page.title or ""

    # Drop links whose endpoints are neither planned nor plausibly existing;
    # a malformed arrow should not become a dead edge.
    plan.links = [
        link
        for link in plan.links
        if is_valid_slug(link.src) and is_valid_slug(link.dst)
        and (link.src in known or link.dst in known)
    ]
    return plan


def _apply_judgements(plan: IngestPlan, body: str) -> None:
    """Turn ``update`` judgements into planned update proposals.

    An ``update`` with sections becomes a targeted proposal the editor can
    patch. A bare ``update`` with no sections is kept as a proposal but stays
    high-risk, so the approval gate sees it.
    """
    if not body.strip():
        return
    known = {page.slug for page in plan.all_pages()}
    for slug, (verdict, sections, _reason) in parse_judgements(body).items():
        if verdict != "update" or slug in known or not is_valid_slug(slug):
            continue
        plan.concepts.append(
            ProposedPage(
                slug=slug,
                type=slug.split("/", 1)[0],  # type: ignore[arg-type]
                action="update",
                rationale="既有页面判定为需要更新。",
                target_sections=sections,
            )
        )


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #


def _split_sections(text: str) -> dict[str, str]:
    """Map section kind -> body, matching headings by keyword."""
    headings = list(_HEADING.finditer(text))
    if not headings:
        return {}

    sections: dict[str, str] = {}
    for index, match in enumerate(headings):
        kind = _classify(match.group("title"))
        if kind is None:
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        body = text[match.end() : end]
        # Repeated headings append rather than overwrite.
        sections[kind] = f"{sections.get(kind, '')}\n{body}" if kind in sections else body
    return sections


def _classify(title: str) -> str | None:
    lowered = title.strip().lower()
    for kind, keywords in _SECTION_KINDS:
        if any(keyword in lowered for keyword in keywords):
            return kind
    return None


def _clean_block(body: str) -> str:
    lines = [
        line.strip()
        for line in body.splitlines()
        if line.strip() and not line.strip().startswith(("```", "<!--"))
    ]
    text = " ".join(lines).strip()
    return "" if text.casefold() in _EMPTY_MARKERS else text


# --------------------------------------------------------------------------- #
# Entries
# --------------------------------------------------------------------------- #


def _parse_pages(body: str, *, default_type: str) -> list[ProposedPage]:
    pages: list[ProposedPage] = []
    for record in _group_records(body, key="slug"):
        slug = record.get("slug", "").strip().strip("`")
        if not is_valid_slug(slug):
            continue
        action = record.get("action", "create").strip().lower()
        if action not in {"create", "update", "merge", "split"}:
            action = "create"
        page_type = slug.split("/", 1)[0]
        pages.append(
            ProposedPage(
                slug=slug,
                type=page_type if page_type else default_type,  # type: ignore[arg-type]
                action=action,  # type: ignore[arg-type]
                title=_optional(record.get("title")),
                rationale=record.get("rationale", "") or record.get("reason", ""),
                target_sections=_split_list(record.get("target_sections")),
                evidence=_split_list(record.get("evidence")),
                merge_from=_split_list(record.get("merge_from")),
            )
        )
    return pages


def _parse_contradictions(body: str) -> list[Contradiction]:
    found: list[Contradiction] = []
    for record in _group_records(body, key="page_a"):
        if not record.get("page_a") or not record.get("page_b"):
            continue
        found.append(
            Contradiction(
                page_a=record["page_a"].strip(),
                page_b=record["page_b"].strip(),
                claim_a=record.get("claim_a", ""),
                claim_b=record.get("claim_b", ""),
                evidence=_split_list(record.get("evidence")),
                suggested_resolution=record.get("suggested_resolution", ""),
            )
        )
    return found


def _parse_links(body: str) -> list[ProposedLink]:
    links: list[ProposedLink] = []
    for line in body.splitlines():
        match = _LINK.match(line)
        if match is None:
            continue
        kind = (match.group("kind") or "mentions").strip().lower()
        links.append(
            ProposedLink(
                src=match.group("src").strip().strip("`[]"),
                dst=match.group("dst").strip().strip("`[]"),
                kind=kind if kind in _VALID_KINDS else "mentions",  # type: ignore[arg-type]
            )
        )
    return links


def _parse_bullets(body: str) -> list[str]:
    items: list[str] = []
    for line in body.splitlines():
        match = _BULLET.match(line)
        if match is None:
            continue
        text = match.group("text").strip()
        if text and text.casefold() not in _EMPTY_MARKERS:
            items.append(text)
    return items


def _group_records(body: str, *, key: str) -> list[dict[str, str]]:
    """Split a block of ``field: value`` lines into records.

    A new record begins at each occurrence of *key*, which is how the format's
    repeated ``- slug:`` entries are delimited without relying on blank lines
    or indentation that models format inconsistently.
    """
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in body.splitlines():
        match = _FIELD.match(line)
        if match is None:
            continue
        field = match.group("key").strip().lower()
        value = match.group("value").strip()
        if field == key:
            if current:
                records.append(current)
            current = {}
        if field:
            current[field] = value
    if current:
        records.append(current)
    return [record for record in records if key in record]


def _split_list(value: str | None) -> list[str]:
    if not value:
        return []
    cleaned = value.strip().strip("[]`")
    if cleaned.casefold() in _EMPTY_MARKERS:
        return []
    parts = re.split(r"[,\uff0c;\uff1b]\s*|\s{2,}", cleaned)
    return [part.strip().strip("`\"'") for part in parts if part.strip() not in {"", "-", "—"}]


def _optional(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip().strip("`")
    return None if cleaned.casefold() in _EMPTY_MARKERS else cleaned
