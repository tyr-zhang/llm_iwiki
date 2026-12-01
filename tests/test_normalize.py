"""Normalization: fidelity, the SHA-256 cache, and provenance preservation."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from iwiki.config import IwikiConfig
from iwiki.normalize import ConversionError, category_for, normalize_source
from iwiki.normalize.converters import guess_title, slugify, tidy_markdown
from iwiki.normalize.manifest import SourceRecord, sha256_text
from iwiki.repo import WikiRepo


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    """Downloaded sources live in their own directory, away from any code."""
    directory = tmp_path / "incoming"
    directory.mkdir()
    return directory


# --------------------------------------------------------------------------- #
# tidy_markdown: allowed to change whitespace, never words
# --------------------------------------------------------------------------- #


def test_tidy_normalizes_line_endings_and_blank_runs() -> None:
    assert tidy_markdown("a\r\n\r\n\r\n\r\nb") == "a\n\nb\n"


def test_tidy_strips_zero_width_characters() -> None:
    """Invisible characters hide injected instructions and corrupt offsets."""
    assert tidy_markdown("知识​编﻿译") == "知识编译\n"


def test_tidy_repairs_extractor_hyphenation() -> None:
    assert tidy_markdown("knowl-\nedge compilation") == "knowledge compilation\n"


def test_tidy_preserves_every_word() -> None:
    original = "# 标题\n\n第一段有具体数字 120ms 和 800ms。\n\n## 小节\n\n结论。\n"
    assert tidy_markdown(original) == original


def test_tidy_drops_page_number_noise() -> None:
    assert "3 / 12" not in tidy_markdown("内容\n\n3 / 12\n\n更多内容")


# --------------------------------------------------------------------------- #
# Titles and slugs
# --------------------------------------------------------------------------- #


def test_guess_title_prefers_heading() -> None:
    assert guess_title("\n\n# 真标题\n\n正文") == "真标题"
    assert guess_title("没有标题的第一行足够长\n下一行") == "没有标题的第一行足够长"


def test_guess_title_skips_pdf_banner() -> None:
    """Real arXiv PDFs open with a copyright grant, not the title.

    Taking line one verbatim named the Transformer paper "Provided proper
    attribution is provided, Google hereby grants permission…".
    """
    extracted = (
        "Provided proper attribution is provided, Google hereby grants permission to "
        "reproduce the tables and\n\n# **Attention Is All You Need**\n\n**Ashish Vaswani**\n"
    )
    assert guess_title(extracted) == "Attention Is All You Need"


def test_guess_title_skips_boilerplate_without_heading() -> None:
    assert guess_title("arXiv:1706.03762v7 [cs.CL]\n\n真正的标题在第二行\n") == "真正的标题在第二行"


def test_guess_title_strips_markdown_emphasis() -> None:
    assert guess_title("# **粗体标题**") == "粗体标题"


def test_slugify_falls_back_for_cjk_titles() -> None:
    """Slugs must be ASCII, and a Chinese title transliterates to nothing."""
    assert slugify("知识编译", fallback="karpathy-llm-wiki") == "karpathy-llm-wiki"
    assert slugify("Attention Is All You Need") == "attention-is-all-you-need"
    assert slugify("", fallback="") == "source"


def test_category_inferred_from_suffix() -> None:
    assert category_for("a.pdf") == "docs"
    assert category_for("a.html") == "clips"
    assert category_for("a.unknown") == "docs"


# --------------------------------------------------------------------------- #
# normalize_source
# --------------------------------------------------------------------------- #


def test_markdown_passthrough_keeps_content(config: IwikiConfig, inbox: Path) -> None:
    source = inbox / "notes.md"
    source.write_text("# 笔记\n\n知识编译的要点。\n", encoding="utf-8")

    result = normalize_source(source, config)
    assert not result.cached
    assert result.record.path == "raw/docs/notes.md"
    text = result.markdown_path.read_text(encoding="utf-8")
    assert "知识编译的要点。" in text
    assert text.startswith("<!-- iwiki:normalized")


def test_manifest_line_written(config: IwikiConfig, inbox: Path) -> None:
    source = inbox / "notes.md"
    source.write_text("# 笔记\n\n正文。\n", encoding="utf-8")
    normalize_source(source, config)

    entries = WikiRepo(config).read_manifest()
    record = entries["raw/docs/notes.md"]
    assert record["status"] == "normalized"
    assert record["normalizer"] == "passthrough"
    assert len(record["original_sha256"]) == 64


def test_unchanged_file_hits_the_cache(config: IwikiConfig, inbox: Path) -> None:
    """The single most effective cost lever: unchanged bytes cost nothing."""
    source = inbox / "notes.md"
    source.write_text("# 笔记\n\n正文。\n", encoding="utf-8")

    first = normalize_source(source, config)
    assert not first.cached
    stamp = first.markdown_path.stat().st_mtime_ns

    second = normalize_source(source, config)
    assert second.cached
    assert second.markdown_path.stat().st_mtime_ns == stamp, "cache hit must not rewrite the file"


def test_changed_file_is_reconverted(config: IwikiConfig, inbox: Path) -> None:
    source = inbox / "notes.md"
    source.write_text("# 笔记\n\n第一版。\n", encoding="utf-8")
    normalize_source(source, config)

    source.write_text("# 笔记\n\n第二版,内容变了。\n", encoding="utf-8")
    second = normalize_source(source, config)
    assert not second.cached
    assert "第二版" in second.markdown_path.read_text(encoding="utf-8")


def test_force_bypasses_cache(config: IwikiConfig, inbox: Path) -> None:
    source = inbox / "notes.md"
    source.write_text("# 笔记\n\n正文。\n", encoding="utf-8")
    normalize_source(source, config)
    assert not normalize_source(source, config, force=True).cached


def test_original_is_preserved_alongside(config: IwikiConfig, inbox: Path) -> None:
    """A citation that cannot be checked against the real document is not provenance."""
    source = inbox / "report.txt"
    source.write_text("纯文本报告内容。\n", encoding="utf-8")

    result = normalize_source(source, config)
    assert result.record.original_path == "raw/docs/report.txt"
    assert (config.root / result.record.original_path).read_bytes() == source.read_bytes()


def test_anchors_point_at_real_lines(config: IwikiConfig, inbox: Path, repo: WikiRepo) -> None:
    """Line numbers in the normalized file are the citation anchors."""
    source = inbox / "notes.md"
    source.write_text("# 标题\n\n第一段。\n\n第二段。\n", encoding="utf-8")
    result = normalize_source(source, config)

    total = len(result.markdown_path.read_text(encoding="utf-8").splitlines())
    assert repo.anchor_resolves(result.record.path, f"L1-L{total}")
    assert not repo.anchor_resolves(result.record.path, f"L{total + 5}")


def test_oversized_source_rejected(config: IwikiConfig, inbox: Path) -> None:
    config.normalize.max_source_mb = 0.0001
    source = inbox / "big.md"
    source.write_text("x" * 5000, encoding="utf-8")
    with pytest.raises(ConversionError, match="over the"):
        normalize_source(source, config)


def test_unsupported_suffix_names_the_fix(config: IwikiConfig, inbox: Path) -> None:
    source = inbox / "archive.tar.gz"
    source.write_bytes(b"\x1f\x8b\x08")
    with pytest.raises(ConversionError, match="unsupported source type"):
        normalize_source(source, config)


def test_missing_file_rejected(config: IwikiConfig, inbox: Path) -> None:
    with pytest.raises(ConversionError, match="not a file"):
        normalize_source(inbox / "ghost.md", config)


def test_normalize_cannot_escape_raw(config: IwikiConfig, inbox: Path) -> None:
    source = inbox / "notes.md"
    source.write_text("# x\n", encoding="utf-8")
    from iwiki.paths import PathViolation

    with pytest.raises(PathViolation):
        normalize_source(source, config, category="../../escape")


# --------------------------------------------------------------------------- #
# docx (stdlib reader)
# --------------------------------------------------------------------------- #


def _make_docx(path: Path, paragraphs: list[tuple[str, str]]) -> None:
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = []
    for style, text in paragraphs:
        style_xml = (
            f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        )
        body.append(f"<w:p>{style_xml}<w:r><w:t>{text}</w:t></w:r></w:p>")
    document = (
        f'<?xml version="1.0"?><w:document xmlns:w="{namespace}">'
        f"<w:body>{''.join(body)}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", document)


def test_docx_headings_become_markdown(config: IwikiConfig, inbox: Path) -> None:
    source = inbox / "spec.docx"
    _make_docx(source, [("Heading1", "设计文档"), ("", "正文内容。"), ("Heading2", "小节")])

    result = normalize_source(source, config)
    text = result.markdown_path.read_text(encoding="utf-8")
    assert "# 设计文档" in text
    assert "## 小节" in text
    assert "正文内容。" in text
    assert result.record.normalizer == "docx-stdlib"
    assert any("footnotes" in note for note in result.notes)


def test_corrupt_docx_reports_clearly(config: IwikiConfig, inbox: Path) -> None:
    source = inbox / "broken.docx"
    source.write_bytes(b"not a zip")
    with pytest.raises(ConversionError, match=r"not a readable \.docx"):
        normalize_source(source, config)


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #


def test_html_extracts_main_content(config: IwikiConfig, inbox: Path) -> None:
    source = inbox / "post.html"
    source.write_text(
        "<html><head><title>当文档不再腐烂</title></head><body>"
        "<nav>导航菜单 首页 关于</nav>"
        "<article><h1>当文档不再腐烂</h1>"
        "<p>知识编译的核心判断是把综合结果当作正式产物保存。这一段是正文的主要内容,"
        "需要足够长才能被主内容提取器识别为正文而不是样板。</p>"
        "<p>第二段继续论证,同样需要一定长度以便被保留下来参与抽取。</p></article>"
        "<footer>版权所有 保留一切权利</footer></body></html>",
        encoding="utf-8",
    )

    result = normalize_source(source, config)
    text = result.markdown_path.read_text(encoding="utf-8")
    assert "知识编译的核心判断" in text
    assert "导航菜单" not in text, "boilerplate must be stripped"
    assert "版权所有" not in text
    assert result.record.category == "clips"


def test_html_without_main_content_names_the_workaround(
    config: IwikiConfig, inbox: Path
) -> None:
    source = inbox / "empty.html"
    source.write_text("<html><head><title>t</title></head><body></body></html>", encoding="utf-8")
    with pytest.raises(ConversionError, match="Save the article as Markdown"):
        normalize_source(source, config)


# --------------------------------------------------------------------------- #
# Manifest record
# --------------------------------------------------------------------------- #


def test_record_roundtrip_drops_empties() -> None:
    record = SourceRecord(path="raw/docs/a.md", sha256=sha256_text("x"))
    data = record.to_dict()
    assert "quarantine_reason" not in data
    assert SourceRecord.from_dict(data).path == "raw/docs/a.md"


def test_record_from_dict_ignores_unknown_keys() -> None:
    record = SourceRecord.from_dict(
        {"path": "raw/a.md", "sha256": "aa", "future_field": "ignored"}
    )
    assert record.path == "raw/a.md"
