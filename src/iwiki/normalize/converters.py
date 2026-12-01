"""Format converters. Deterministic code only — never an LLM (design §4.2 ①).

Using a model for format conversion is both a waste of money and a corruption
risk: it will quietly paraphrase, reorder or drop passages. Since ``raw/``
fidelity is the root of trust for every citation in the wiki, a normalizer that
"improves" the text would undermine the one thing the whole design depends on.

Each converter is therefore a plain parser, and each reports which backend
produced the output so the manifest records how a given file was read.
"""

from __future__ import annotations

import html
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "ConversionError",
    "Converted",
    "MissingBackend",
    "convert_docx",
    "convert_html",
    "convert_pdf",
    "convert_text",
    "guess_title",
    "slugify",
    "tidy_markdown",
]

_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_BLANK_RUN = re.compile(r"\n{3,}")
_TRAILING_WS = re.compile(r"[ \t]+$", re.MULTILINE)
# PDF extractors routinely leave a hyphen where a word wrapped across lines.
_HYPHEN_WRAP = re.compile(r"(\w)-\n(\w)")
_PAGE_NOISE = re.compile(r"^\s*(?:page\s+)?\d+\s*/\s*\d+\s*$", re.IGNORECASE | re.MULTILINE)
_SLUG_STRIP = re.compile(r"[^a-z0-9]+")
# Front-matter banners that are never the document's title.
_BOILERPLATE = re.compile(
    r"(?:arxiv:\s*\d|copyright|all rights reserved|proper attribution|hereby grants"
    r"|licen[cs]ed under|preprint\b|under review|doi:|issn|confidential"
    r"|版权所有|保留一切权利|仅供内部)",
    re.IGNORECASE,
)


class ConversionError(RuntimeError):
    """The file could not be read as its apparent format."""


class MissingBackend(ConversionError):
    """An optional converter dependency is not installed.

    Raised with the exact install command rather than a generic failure,
    because the fix is one line and the user should not have to go find it.
    """


@dataclass(frozen=True)
class Converted:
    text: str
    backend: str
    title: str = ""
    media_type: str = ""
    notes: tuple[str, ...] = ()


def convert_pdf(path: Path) -> Converted:
    try:
        import pymupdf4llm
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise MissingBackend(
            "PDF support needs pymupdf4llm. Install it with: "
            "uv sync --extra normalize  (or: pip install pymupdf4llm)"
        ) from exc

    try:
        text = pymupdf4llm.to_markdown(str(path), show_progress=False)
    except Exception as exc:
        raise ConversionError(f"could not read PDF {path.name}: {exc}") from exc

    cleaned = tidy_markdown(text)
    notes: list[str] = []
    if len(cleaned) < 200:
        # Scanned pages extract as near-nothing. Saying so up front beats
        # letting the analyst burn a run on an empty document.
        notes.append(
            "extracted text is very short — the PDF may be a scan with no text layer; "
            "OCR it before ingesting"
        )
    return Converted(
        text=cleaned,
        backend="pymupdf4llm",
        title=guess_title(cleaned) or path.stem,
        media_type="application/pdf",
        notes=tuple(notes),
    )


def convert_html(source: str | Path, *, url: str | None = None) -> Converted:
    """HTML (file or string) to Markdown, main content only."""
    raw = Path(source).read_text(encoding="utf-8", errors="replace") if isinstance(
        source, Path
    ) else source
    try:
        import trafilatura
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise MissingBackend(
            "HTML support needs trafilatura. Install it with: "
            "uv sync --extra normalize  (or: pip install trafilatura)"
        ) from exc

    extracted = trafilatura.extract(
        raw,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_comments=False,
        favor_precision=True,
    )
    if not extracted:
        raise ConversionError(
            "no main content found in the HTML. Save the article as Markdown or "
            "plain text and ingest that instead."
        )

    metadata = trafilatura.extract_metadata(raw, default_url=url)
    title = getattr(metadata, "title", None) or guess_title(extracted) or "untitled"
    return Converted(
        text=tidy_markdown(extracted),
        backend="trafilatura",
        title=title,
        media_type="text/html",
    )


def convert_docx(path: Path) -> Converted:
    """Minimal, dependency-free ``.docx`` reader.

    Word stores document text as flat XML inside a zip, so paragraphs and
    heading levels can be recovered with the standard library alone. Lists,
    footnotes and embedded objects are not reconstructed — that is stated in
    the returned notes rather than silently approximated, so a human can
    decide whether the extraction is good enough to cite.
    """
    try:
        with zipfile.ZipFile(path) as archive:
            xml_bytes = archive.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ConversionError(f"{path.name} is not a readable .docx file: {exc}") from exc

    root = ET.fromstring(xml_bytes)
    blocks: list[str] = []
    for paragraph in root.iter(f"{_WORD_NS}p"):
        text = "".join(node.text or "" for node in paragraph.iter(f"{_WORD_NS}t")).strip()
        if not text:
            continue
        style = paragraph.find(f"{_WORD_NS}pPr/{_WORD_NS}pStyle")
        name = (style.get(f"{_WORD_NS}val") or "") if style is not None else ""
        match = re.match(r"Heading(\d)", name, re.IGNORECASE)
        if match:
            level = min(int(match.group(1)), 6)
            blocks.append(f"{'#' * level} {text}")
        else:
            blocks.append(text)

    if not blocks:
        raise ConversionError(f"no text found in {path.name}")
    return Converted(
        text=tidy_markdown("\n\n".join(blocks)),
        backend="docx-stdlib",
        title=guess_title("\n\n".join(blocks)) or path.stem,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        notes=("lists, footnotes and embedded objects are not reconstructed",),
    )


def convert_text(path: Path) -> Converted:
    """Markdown and plain text pass through, normalized only for whitespace."""
    text = path.read_text(encoding="utf-8", errors="replace")
    suffix = path.suffix.lower()
    return Converted(
        text=tidy_markdown(text),
        backend="passthrough",
        title=guess_title(text) or path.stem,
        media_type="text/markdown" if suffix in {".md", ".markdown"} else "text/plain",
    )


# --------------------------------------------------------------------------- #
# Shared cleanup
# --------------------------------------------------------------------------- #


def tidy_markdown(text: str) -> str:
    """Normalize whitespace and extraction artifacts, changing no words.

    Deliberately conservative. Line numbers in this output become citation
    anchors, so the only transformations allowed are ones that cannot alter
    meaning: line endings, invisible characters, extractor hyphenation, and
    runs of blank lines.
    """
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = unicodedata.normalize("NFC", cleaned)
    # Zero-width and BOM characters are a hiding place for injected
    # instructions, and they corrupt offsets. Strip them, keep real content.
    cleaned = cleaned.replace("﻿", "")
    cleaned = re.sub(r"[​-‏  ‪-‮⁠-⁤]", "", cleaned)
    cleaned = html.unescape(cleaned) if "&" in cleaned and "&lt;" in cleaned else cleaned
    cleaned = _HYPHEN_WRAP.sub(r"\1\2", cleaned)
    cleaned = _PAGE_NOISE.sub("", cleaned)
    cleaned = _TRAILING_WS.sub("", cleaned)
    cleaned = _BLANK_RUN.sub("\n\n", cleaned)
    return cleaned.strip() + "\n"


def guess_title(text: str, *, scan_lines: int = 60) -> str:
    """Best guess at a document title from its extracted text.

    A heading anywhere in the opening pages beats the first prose line, because
    PDFs routinely begin with a banner — an arXiv stamp, a copyright grant, a
    conference footer — and taking line one verbatim produces titles like
    "Provided proper attribution is provided, Google hereby grants…" for a
    paper actually called "Attention Is All You Need".

    The result is only a suggestion: the analyst writes the page's real title.
    """
    lines = text.splitlines()[:scan_lines]

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            candidate = _strip_emphasis(stripped.lstrip("#").strip())
            if len(candidate) > 2:
                return candidate[:160]

    for line in lines:
        stripped = _strip_emphasis(line.strip())
        if len(stripped) <= 4 or _BOILERPLATE.search(stripped):
            continue
        return stripped[:160]
    return ""


def _strip_emphasis(text: str) -> str:
    """Drop Markdown emphasis so a title is plain text."""
    return re.sub(r"[*_`]{1,3}", "", text).strip()


def slugify(text: str, *, fallback: str = "source") -> str:
    """ASCII kebab-case slug, with a stable fallback for CJK-only titles.

    Slugs must be ASCII (``schema/style.md``), and a Chinese title transliterates
    to nothing — so rather than emit an empty slug, the caller's fallback (the
    original filename) is used.
    """
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = _SLUG_STRIP.sub("-", folded.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return (slug or _SLUG_STRIP.sub("-", fallback.lower()).strip("-") or "source")[:64]
