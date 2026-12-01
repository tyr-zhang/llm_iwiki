"""Markdown primitives: frontmatter stability, link extraction, section spans,
and the exact-replacement rule that makes ``patch_page`` safe."""

from __future__ import annotations

import pytest

from iwiki.markdown import (
    CANONICAL_FM_KEYS,
    MarkdownError,
    PatchError,
    extract_wikilinks,
    find_section,
    is_valid_slug,
    join_frontmatter,
    parse_source_ref,
    path_to_slug,
    replace_section,
    replace_unique,
    slug_to_path,
    split_frontmatter,
    split_sections,
)

PAGE = """---
title: 知识编译
type: concept
slug: concept/knowledge-compilation
sources:
  - raw/docs/a.md#L1-L10
---

把综合的结果当作正式产物保存。

## 解决什么问题

知识不沉淀。链接到 [[concept/rag|RAG]] 和 [[entity/karpathy]]。

### 子节

细节。

## 与相邻概念的区别

见 [[concept/rag]] 对比。
"""


def test_split_and_rejoin_roundtrip() -> None:
    frontmatter, body = split_frontmatter(PAGE)
    assert frontmatter["title"] == "知识编译"
    assert body.startswith("\n把综合的结果")
    assert "## 解决什么问题" in body


def test_no_frontmatter_returns_text_unchanged() -> None:
    frontmatter, body = split_frontmatter("# 标题\n\n正文")
    assert frontmatter == {}
    assert body == "# 标题\n\n正文"


def test_frontmatter_keys_written_in_canonical_order() -> None:
    """Key order is fixed so a diff shows the one line that changed.

    Alphabetizing (PyYAML's default) would reshuffle the block on every write
    and bury the real change — and the diff is the human review surface for
    every agent edit.
    """
    scrambled = {
        "status": "active",
        "title": "X",
        "schema_version": 1,
        "slug": "concept/x",
        "type": "concept",
        "custom_extra": "kept",
        "sources": ["raw/a.md"],
    }
    rendered = join_frontmatter(scrambled, "body")
    header = rendered.split("---")[1]
    positions = [header.index(f"{key}:") for key in ("slug", "title", "type", "sources", "status")]
    assert positions == sorted(positions)
    # Unknown keys survive, appended after the known ones.
    assert "custom_extra: kept" in header
    assert header.index("schema_version:") < header.index("custom_extra:")


def test_canonical_order_matches_design_header() -> None:
    assert CANONICAL_FM_KEYS[:4] == ("slug", "title", "type", "aliases")


def test_frontmatter_preserves_unicode() -> None:
    rendered = join_frontmatter({"title": "知识编译", "slug": "concept/x"}, "正文")
    assert "知识编译" in rendered  # not 知识...


def test_invalid_yaml_frontmatter_raises() -> None:
    with pytest.raises(MarkdownError, match="not valid YAML"):
        split_frontmatter("---\ntitle: [unclosed\n---\n\nbody")


def test_non_mapping_frontmatter_raises() -> None:
    with pytest.raises(MarkdownError, match="must be a mapping"):
        split_frontmatter("---\n- a\n- b\n---\n\nbody")


# --------------------------------------------------------------------------- #
# Links
# --------------------------------------------------------------------------- #


def test_extract_wikilinks_handles_display_and_bare() -> None:
    _, body = split_frontmatter(PAGE)
    links = extract_wikilinks(body)
    targets = [link.target for link in links]
    assert targets == ["concept/rag", "entity/karpathy", "concept/rag"]
    assert links[0].display == "RAG"
    assert links[1].display is None


def test_extract_wikilinks_parses_anchor() -> None:
    links = extract_wikilinks("见 [[concept/x#解决什么问题|那一节]]")
    assert links[0].target == "concept/x"
    assert links[0].anchor == "解决什么问题"
    assert links[0].display == "那一节"


def test_extract_wikilinks_skips_fenced_code() -> None:
    """A page documenting the link syntax must not register a dead link."""
    body = "真链接 [[concept/real]]\n\n```markdown\n[[concept/example-only]]\n```\n"
    assert [link.target for link in extract_wikilinks(body)] == ["concept/real"]


def test_unterminated_fence_treated_as_code() -> None:
    body = "[[concept/real]]\n\n```\n[[concept/in-code]]\n"
    assert [link.target for link in extract_wikilinks(body)] == ["concept/real"]


def test_wikilink_raw_roundtrip() -> None:
    link = extract_wikilinks("[[concept/x#节|名]]")[0]
    assert link.raw == "[[concept/x#节|名]]"


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #


def test_split_sections_nests_correctly() -> None:
    _, body = split_frontmatter(PAGE)
    sections = split_sections(body)
    titles = [(s.level, s.title) for s in sections]
    assert titles == [
        (2, "解决什么问题"),
        (3, "子节"),
        (2, "与相邻概念的区别"),
    ]
    # A level-2 section swallows its level-3 child but stops at the next level-2.
    first = sections[0]
    assert "### 子节" in first.text(body)
    assert "与相邻概念的区别" not in first.text(body)


def test_split_sections_ignores_headings_in_code() -> None:
    body = "## 真\n\n```\n## 假\n```\n"
    assert [s.title for s in split_sections(body)] == ["真"]


@pytest.mark.parametrize(
    "needle", ["解决什么问题", "## 解决什么问题", "§解决什么问题", "  解决什么问题  "]
)
def test_find_section_tolerates_decoration(needle: str) -> None:
    """Models reference sections loosely; matching normalizes rather than fails."""
    _, body = split_frontmatter(PAGE)
    section = find_section(body, needle)
    assert section is not None and section.title == "解决什么问题"


def test_find_section_missing_returns_none() -> None:
    _, body = split_frontmatter(PAGE)
    assert find_section(body, "不存在的小节") is None


def test_replace_section_swaps_whole_block() -> None:
    _, body = split_frontmatter(PAGE)
    updated = replace_section(body, "子节", "### 子节\n\n改写后的细节。")
    assert "改写后的细节" in updated
    assert "细节。" in updated
    assert "## 解决什么问题" in updated
    assert "## 与相邻概念的区别" in updated


def test_replace_section_missing_raises() -> None:
    _, body = split_frontmatter(PAGE)
    with pytest.raises(PatchError, match="section not found"):
        replace_section(body, "幽灵小节", "x")


# --------------------------------------------------------------------------- #
# replace_unique — the core of patch_page
# --------------------------------------------------------------------------- #


def test_replace_unique_applies_single_match() -> None:
    assert replace_unique("a b c", "b", "B") == "a B c"


def test_replace_unique_refuses_ambiguous_match() -> None:
    """Ambiguity is refused, never resolved by guessing.

    If ``old`` matched twice and we silently took the first, a vague edit could
    land on the wrong paragraph with no trace in the diff that it was the wrong
    one.
    """
    with pytest.raises(PatchError, match="appears 3 times"):
        replace_unique("x\nx\nx\n", "x", "y")


def test_replace_unique_refuses_missing_match() -> None:
    with pytest.raises(PatchError, match="not found"):
        replace_unique("hello", "goodbye", "x")


def test_replace_unique_refuses_empty_old() -> None:
    with pytest.raises(PatchError, match="must not be empty"):
        replace_unique("hello", "", "x")


def test_replace_unique_preserves_everything_else() -> None:
    """The anti-data-loss property, stated as a test."""
    original = "第一段保留。\n\n## 小节\n\n要改的句子。\n\n## 另一节\n\n也要保留。\n"
    patched = replace_unique(original, "要改的句子。", "改过的句子。")
    assert "第一段保留。" in patched
    assert "也要保留。" in patched
    assert "## 另一节" in patched
    assert "要改的句子。" not in patched


# --------------------------------------------------------------------------- #
# Slugs and source refs
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "slug,expected",
    [
        ("concept/knowledge-compilation", "concepts/knowledge-compilation.md"),
        ("entity/andrej-karpathy", "entities/andrej-karpathy.md"),
        ("source/paper-1706", "sources/paper-1706.md"),
        ("synthesis/rag-vs-wiki", "syntheses/rag-vs-wiki.md"),
    ],
)
def test_slug_to_path(slug: str, expected: str) -> None:
    assert slug_to_path(slug) == expected
    assert path_to_slug(expected) == slug


@pytest.mark.parametrize(
    "bad",
    [
        "concept/Knowledge-Compilation",  # uppercase
        "concept/知识编译",  # non-ascii
        "topic/x",  # unknown type
        "concept/",  # empty name
        "knowledge-compilation",  # no type
        "concept/x/y",  # nested
        "concept/-leading-dash",
        "../etc/passwd",
    ],
)
def test_invalid_slugs_rejected(bad: str) -> None:
    assert not is_valid_slug(bad)
    with pytest.raises(MarkdownError):
        slug_to_path(bad)


@pytest.mark.parametrize(
    "ref,path,start,end",
    [
        ("raw/docs/a.md#L12-L40", "raw/docs/a.md", 12, 40),
        ("raw/docs/a.md#L12-40", "raw/docs/a.md", 12, 40),
        ("raw/im/w.md#L88", "raw/im/w.md", 88, None),
        ("raw/clips/p.md", "raw/clips/p.md", None, None),
    ],
)
def test_parse_source_ref(ref: str, path: str, start: int | None, end: int | None) -> None:
    parsed = parse_source_ref(ref)
    assert (parsed.path, parsed.start_line, parsed.end_line) == (path, start, end)
    assert str(parsed) == ref.replace("#L12-40", "#L12-L40")


def test_parse_source_ref_rejects_inverted_range() -> None:
    with pytest.raises(MarkdownError, match="ends before"):
        parse_source_ref("raw/docs/a.md#L40-L12")
