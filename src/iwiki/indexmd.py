"""``index.md`` maintenance — the navigation backbone (design §2.3).

The index is a *content-oriented* table of contents: one line per page, each
with a one-sentence summary, grouped by category. It is the first thing an
agent reads when answering a query, which is what lets one tool call establish
what the knowledge base already contains.

Regeneration is a **merge, not a rewrite**. A human who reorganizes categories
or rewrites a summary must not have that work erased by the next ingest — the
knowledge base is supposed to be theirs. So existing lines are preserved
verbatim, missing pages are appended to their category, and only entries for
pages that no longer exist are dropped.

Above ``hierarchical_index_threshold`` pages the single file becomes a context
bottleneck in its own right, so it splits into per-category indexes while
keeping the same "read the index first" shape (design §4.3, §12).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from iwiki.config import IwikiConfig
from iwiki.db.index import DerivedDB
from iwiki.markdown import TYPE_DIRS
from iwiki.repo import WikiRepo

__all__ = [
    "IndexEntry",
    "IndexUpdate",
    "parse_index",
    "rebuild_index",
    "summarize_page",
]

_SECTION_TITLES: dict[str, str] = {
    "synthesis": "## 综述 / Syntheses",
    "concept": "## 概念 / Concepts",
    "entity": "## 实体 / Entities",
    "source": "## 源摘要 / Sources",
}
_SECTION_ORDER = ("synthesis", "concept", "entity", "source")

_ENTRY = re.compile(r"^-\s*\[\[(?P<slug>[^\]|#]+?)(?:\|(?P<display>[^\]]*))?\]\]\s*(?P<rest>.*)$")
_TYPE_MARKER = re.compile(r"<!--\s*(?P<type>source|entity|concept|synthesis)\s*-->")

_HEADER = """# 索引 / Index

> 内容导向的目录。每页一行:链接 + 一句摘要 + 元数据,按类目组织。
> 智能体回答查询时**第一个读它**,每次 ingest 后更新它。
> 手工编辑这个文件是安全的 —— 下次 ingest 会保留你的分类调整与摘要改写,只补充缺失的条目。

"""

_CATEGORY_HEADER = """# 索引 · {label}

> 本类目的分页索引。根索引见 [[index|index.md]]。

"""


@dataclass
class IndexEntry:
    """One index line."""

    slug: str
    display: str = ""
    summary: str = ""
    metadata: str = ""

    def render(self) -> str:
        link = f"[[{self.slug}|{self.display}]]" if self.display else f"[[{self.slug}]]"
        parts = [f"- {link}"]
        if self.summary:
            parts.append(f"— {self.summary}")
        if self.metadata:
            parts.append(self.metadata)
        return " ".join(parts)


@dataclass
class IndexUpdate:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    kept: int = 0
    hierarchical: bool = False
    files_written: list[str] = field(default_factory=list)


def parse_index(text: str) -> tuple[dict[str, IndexEntry], list[str]]:
    """Extract existing entries and the raw line layout.

    Returns ``(entries by slug, lines)`` so a caller can preserve a human's
    section ordering and prose while editing individual lines.
    """
    entries: dict[str, IndexEntry] = {}
    lines = text.splitlines()
    for line in lines:
        match = _ENTRY.match(line.strip())
        if match is None:
            continue
        slug = match.group("slug").strip()
        rest = (match.group("rest") or "").strip()
        summary, metadata = _split_rest(rest)
        entries[slug] = IndexEntry(
            slug=slug,
            display=(match.group("display") or "").strip(),
            summary=summary,
            metadata=metadata,
        )
    return entries, lines


def _split_rest(rest: str) -> tuple[str, str]:
    """Separate the summary prose from trailing `code` metadata tokens.

    Punctuation is left intact. Stripping a trailing period here would make
    parse-then-render lossy, and since a rebuild is a *merge* that reads its
    own previous output, the summary would quietly erode on every ingest.
    """
    body = rest.lstrip("—-– ").strip()
    tokens = re.findall(r"`[^`]+`", body)
    metadata = " ".join(tokens)
    for token in tokens:
        body = body.replace(token, "")
    return body.strip(), metadata


def summarize_page(page, *, max_chars: int = 110) -> str:
    """One-sentence summary from the page's opening line.

    Style rules require a page to open with a standalone definition or
    conclusion, so the first line is by construction the right summary — and
    taking it from the page means the index cannot drift from the content.
    """
    for block in page.body.strip().split("\n\n"):
        candidate = block.strip()
        if not candidate or candidate.startswith(("#", ">", "-", "|", "<!--", "```")):
            continue
        sentence = re.split(r"(?<=[。!?.!?])\s*", candidate.replace("\n", " "), maxsplit=1)[0]
        cleaned = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", sentence)
        cleaned = re.sub(r"\[\[([^\]]+)\]\]", r"\1", cleaned).strip()
        if len(cleaned) > max_chars:
            cleaned = cleaned[: max_chars - 1].rstrip() + "…"
        return cleaned
    return ""


def rebuild_index(
    repo: WikiRepo,
    db: DerivedDB,
    config: IwikiConfig,
    *,
    force_refresh: frozenset[str] = frozenset(),
) -> IndexUpdate:
    """Merge the current page set into ``index.md``.

    Args:
        force_refresh: Slugs whose summary should be regenerated from the page
            even if the index already has one. The ingest pipeline passes the
            pages it just wrote, so a rewritten page gets a current summary
            while every other human-authored line is left alone.
    """
    layout = config.layout
    existing_text = layout.index_md.read_text(encoding="utf-8") if layout.index_md.is_file() else ""
    existing, _ = parse_index(existing_text)

    pages: dict[str, dict] = {}
    for slug in repo.list_slugs():
        page = repo.try_read_page(slug)
        if page is None:
            continue
        row = db.get_page_row(slug)
        refs = len(db.links_in(slug))
        pages[slug] = {
            "page": page,
            "type": page.type,
            "display": page.title,
            "confidence": page.frontmatter.confidence,
            "refs": refs,
            "status": row["status"] if row else page.frontmatter.status,
        }

    update = IndexUpdate()
    entries: dict[str, IndexEntry] = {}
    for slug, info in pages.items():
        prior = existing.get(slug)
        if prior is not None and slug not in force_refresh:
            entry = IndexEntry(
                slug=slug,
                display=prior.display or info["display"],
                summary=prior.summary or summarize_page(info["page"]),
                metadata=_metadata(info),
            )
            update.kept += 1
        else:
            entry = IndexEntry(
                slug=slug,
                display=info["display"],
                summary=summarize_page(info["page"]),
                metadata=_metadata(info),
            )
            if prior is None:
                update.added.append(slug)
        entries[slug] = entry

    update.removed = sorted(set(existing) - set(pages))

    threshold = config.retrieval.hierarchical_index_threshold
    if len(pages) >= threshold:
        update.hierarchical = True
        update.files_written = _write_hierarchical(config, pages, entries)
    else:
        layout.index_md.write_text(_render_single(pages, entries), encoding="utf-8")
        update.files_written = ["wiki/index.md"]
        _remove_category_indexes(config, update)

    return update


def _metadata(info: dict) -> str:
    tokens = [f"`confidence:{info['confidence']}`", f"`refs:{info['refs']}`"]
    if info["status"] != "active":
        tokens.append(f"`status:{info['status']}`")
    return " ".join(tokens)


def _render_single(pages: dict[str, dict], entries: dict[str, IndexEntry]) -> str:
    chunks = [_HEADER.rstrip() + "\n"]
    for page_type in _SECTION_ORDER:
        slugs = sorted(slug for slug, info in pages.items() if info["type"] == page_type)
        if not slugs:
            continue
        chunks.append(
            f"{_SECTION_TITLES[page_type]}\n\n<!-- {page_type} -->\n"
            + "\n".join(entries[slug].render() for slug in slugs)
            + "\n"
        )
    if len(chunks) == 1:
        chunks.append("_(知识库还没有页面。)_\n")
    return "\n".join(chunks)


def _write_hierarchical(
    config: IwikiConfig, pages: dict[str, dict], entries: dict[str, IndexEntry]
) -> list[str]:
    """Split into a root index plus one file per category.

    The root degrades to a category directory with counts, so the model reads a
    short file to decide which category index to open — the same index-first
    navigation, one level deeper.
    """
    layout = config.layout
    written: list[str] = []
    root_lines = [
        _HEADER.rstrip(),
        "",
        f"> 本库已有 {len(pages)} 页,索引已按类目切分。先读本文件选类目,再读对应的类目索引。",
        "",
    ]
    for page_type in _SECTION_ORDER:
        slugs = sorted(slug for slug, info in pages.items() if info["type"] == page_type)
        if not slugs:
            continue
        label = _SECTION_TITLES[page_type].removeprefix("## ")
        category_file = f"index-{page_type}.md"
        root_lines.append(f"- [[index-{page_type}|{label}]] — {len(slugs)} 页")

        body = _CATEGORY_HEADER.format(label=label).rstrip() + "\n\n"
        body += "\n".join(entries[slug].render() for slug in slugs) + "\n"
        (layout.wiki / category_file).write_text(body, encoding="utf-8")
        written.append(f"wiki/{category_file}")

    layout.index_md.write_text("\n".join(root_lines) + "\n", encoding="utf-8")
    written.insert(0, "wiki/index.md")
    return written


def _remove_category_indexes(config: IwikiConfig, update: IndexUpdate) -> None:
    """Drop category indexes if the base shrank back below the threshold."""
    for page_type in TYPE_DIRS:
        candidate = config.layout.wiki / f"index-{page_type}.md"
        if candidate.is_file():
            candidate.unlink()
            update.removed.append(f"index-{page_type}.md")
