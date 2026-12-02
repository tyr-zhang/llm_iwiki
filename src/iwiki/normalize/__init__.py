"""Stage ① of ingest: deterministic normalization into ``raw/`` (design §4.2 ①).

This module is the **only** code in iwiki that writes to ``raw/``, and it is
plain Python with no model in the loop. ``WikiRepo`` deliberately exposes no raw
writer at all, so nothing an agent can reach is able to alter a source document.
That asymmetry is what makes a citation meaningful: the text a page cites is the
text the human supplied, byte for byte.

The output of this stage is a normalized Markdown file whose *line numbers* are
the citation anchors used throughout the wiki, plus the untouched original
stored alongside it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from iwiki.config import IwikiConfig
from iwiki.normalize.converters import (
    ConversionError,
    Converted,
    MissingBackend,
    convert_docx,
    convert_html,
    convert_pdf,
    convert_text,
    guess_title,
    slugify,
    tidy_markdown,
)
from iwiki.normalize.manifest import SourceRecord, sha256_file, sha256_text
from iwiki.paths import resolve_within
from iwiki.repo import WikiRepo

__all__ = [
    "SUPPORTED_SUFFIXES",
    "ConversionError",
    "MissingBackend",
    "NormalizeResult",
    "category_for",
    "normalize_source",
    "normalize_url",
]

SUPPORTED_SUFFIXES: frozenset[str] = frozenset(
    {".pdf", ".md", ".markdown", ".txt", ".text", ".html", ".htm", ".docx", ".json", ".csv"}
)

_CATEGORY_BY_SUFFIX = {
    ".pdf": "docs",
    ".docx": "docs",
    ".md": "docs",
    ".markdown": "docs",
    ".txt": "docs",
    ".text": "docs",
    ".html": "clips",
    ".htm": "clips",
}


@dataclass
class NormalizeResult:
    """Outcome of normalizing one source."""

    record: SourceRecord
    markdown_path: Path
    """Absolute path of the normalized Markdown — what anchors point at."""
    cached: bool = False
    """True when the content hash matched and no conversion ran (design §8)."""
    notes: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.notes is None:
            self.notes = list(self.record.notes)

    @property
    def raw_rel(self) -> str:
        return self.record.path


def _base_name(origin: Path, content_hash: str) -> str:
    """The raw filename stem for a file ingested without an explicit name.

    A Chinese file name folds to nothing ASCII, and the old fallback then named
    every such file ``source``, so a second document silently overwrote the
    first. When the readable part is empty the name is derived from the content
    hash instead. Identical content maps to the same name, and different
    content cannot collide.
    """
    readable = slugify(origin.stem, fallback="")
    if readable and readable != "source":
        return readable
    return f"src-{content_hash[:10]}"


def category_for(path: Path | str, *, default: str = "docs") -> str:
    """Pick the ``raw/`` subdirectory for a source."""
    suffix = Path(path).suffix.lower()
    return _CATEGORY_BY_SUFFIX.get(suffix, default)


def _locate(source: Path | str, config: IwikiConfig) -> Path:
    """Resolve a source reference to a real file.

    Accepts a filesystem path (``~/Downloads/paper.pdf``) or a repo-relative
    one (``raw/docs/paper.md``). Both forms occur naturally: a human drops a
    file in from anywhere, while the web app and the re-ingest path refer to
    sources by the repo-relative name the manifest records.
    """
    candidate = Path(source).expanduser()
    if candidate.is_file():
        return candidate
    if not candidate.is_absolute():
        in_repo = (config.root / candidate).resolve()
        if in_repo.is_file():
            return in_repo
    raise ConversionError(f"not a file: {source}")


def _raw_relative(path: Path, config: IwikiConfig) -> str | None:
    """Repo-relative path if *path* already lives under ``raw/``, else None."""
    try:
        return f"raw/{path.resolve().relative_to(config.layout.raw.resolve()).as_posix()}"
    except ValueError:
        return None


def _register_in_place(
    origin: Path,
    raw_rel: str,
    content_hash: str,
    config: IwikiConfig,
    repo: WikiRepo,
    *,
    force: bool,
    source_url: str | None,
) -> NormalizeResult:
    """Record an already-normalized source without touching the file.

    The file is left byte-for-byte as the human left it, so its line numbers —
    which are the citation anchors — stay stable across re-ingests, and the
    content hash actually caches.
    """
    existing = repo.read_manifest().get(raw_rel)
    if not force and existing and existing.get("original_sha256") == content_hash:
        return NormalizeResult(
            record=SourceRecord.from_dict(existing), markdown_path=origin, cached=True
        )

    text = origin.read_text(encoding="utf-8", errors="replace")
    record = SourceRecord(
        path=raw_rel,
        sha256=content_hash,
        status="normalized",
        original_path=raw_rel,
        original_sha256=content_hash,
        title=guess_title(text) or origin.stem,
        category=Path(raw_rel).parent.name or "docs",
        source_url=source_url,
        media_type=(
            "text/markdown" if origin.suffix.lower() in {".md", ".markdown"} else "text/plain"
        ),
        bytes=len(text.encode("utf-8")),
        lines=len(text.splitlines()),
        normalizer="in-place",
        notes=["source was already under raw/; left unmodified"],
    )
    repo.append_manifest(record.to_dict())
    return NormalizeResult(record=record, markdown_path=origin, cached=False)


def _convert(path: Path, *, config: IwikiConfig, url: str | None) -> Converted:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        if config.normalize.pdf_backend == "none":
            raise ConversionError("PDF normalization is disabled in iwiki.toml")
        return convert_pdf(path)
    if suffix in {".html", ".htm"}:
        if config.normalize.html_backend == "none":
            raise ConversionError("HTML normalization is disabled in iwiki.toml")
        return convert_html(path, url=url)
    if suffix == ".docx":
        return convert_docx(path)
    if suffix in {".md", ".markdown", ".txt", ".text", ".json", ".csv"}:
        return convert_text(path)
    raise ConversionError(
        f"unsupported source type {suffix or '(no extension)'}. Supported: "
        f"{', '.join(sorted(SUPPORTED_SUFFIXES))}. Convert it to Markdown and ingest that."
    )


def normalize_source(
    source: Path | str,
    config: IwikiConfig,
    *,
    category: str | None = None,
    slug: str | None = None,
    source_url: str | None = None,
    force: bool = False,
) -> NormalizeResult:
    """Convert one file into ``raw/<category>/<slug>.md`` and record it.

    Args:
        source: Path to the file. May be outside the knowledge base — the
            original is copied in, so the repo stays self-contained.
        category: ``raw/`` subdirectory. Inferred from the extension by default.
        slug: Base filename. Derived from the title by default.
        source_url: Provenance URL, for web clips.
        force: Re-convert even when the content hash already matches.

    Returns:
        A :class:`NormalizeResult`; ``cached=True`` means nothing was converted
        because the bytes were unchanged.
    """
    origin = _locate(source, config)

    size_mb = origin.stat().st_size / (1024 * 1024)
    if size_mb > config.normalize.max_source_mb:
        raise ConversionError(
            f"{origin.name} is {size_mb:.1f} MB, over the "
            f"{config.normalize.max_source_mb:.0f} MB limit (normalize.max_source_mb)"
        )

    repo = WikiRepo(config)
    original_hash = sha256_file(origin)

    # A source that already lives under raw/ is already in its final home. Do
    # not rewrite it: raw/ is human-owned, and prepending a provenance header
    # would both mutate their file and shift every citation anchor that points
    # into it. Register it as-is instead.
    in_place = _raw_relative(origin, config)
    if in_place is not None and origin.suffix.lower() in {".md", ".markdown", ".txt", ".text"}:
        return _register_in_place(
            origin, in_place, original_hash, config, repo, force=force, source_url=source_url
        )

    bucket = category or category_for(origin)
    base = slug or _base_name(origin, original_hash)

    raw_dir = resolve_within(config.layout.raw, bucket)
    raw_dir.mkdir(parents=True, exist_ok=True)
    markdown_path = raw_dir / f"{base}.md"
    markdown_rel = f"raw/{bucket}/{base}.md"

    existing = repo.read_manifest().get(markdown_rel)
    if (
        not force
        and existing
        and existing.get("original_sha256") == original_hash
        and markdown_path.is_file()
    ):
        # The whole point of the hash: an unchanged file costs nothing.
        return NormalizeResult(
            record=SourceRecord.from_dict(existing),
            markdown_path=markdown_path,
            cached=True,
        )

    converted = _convert(origin, config=config, url=source_url)

    # Keep the original next to the normalized text. A citation that cannot be
    # checked against the real document is not provenance.
    original_rel: str | None = None
    if origin.suffix.lower() not in {".md", ".markdown"}:
        original_copy = raw_dir / f"{base}{origin.suffix.lower()}"
        if origin.resolve() != original_copy.resolve():
            original_copy.write_bytes(origin.read_bytes())
        original_rel = f"raw/{bucket}/{original_copy.name}"

    text = _with_provenance_header(
        converted, origin=origin, url=source_url, original_rel=original_rel
    )
    markdown_path.write_text(text, encoding="utf-8")

    record = SourceRecord(
        path=markdown_rel,
        sha256=sha256_text(text),
        status="normalized",
        original_path=original_rel,
        original_sha256=original_hash,
        title=converted.title or guess_title(text) or base,
        category=bucket,
        source_url=source_url,
        media_type=converted.media_type,
        bytes=len(text.encode("utf-8")),
        lines=len(text.splitlines()),
        normalizer=converted.backend,
        notes=list(converted.notes),
    )
    repo.append_manifest(record.to_dict())
    return NormalizeResult(record=record, markdown_path=markdown_path, cached=False)


def normalize_url(
    url: str,
    config: IwikiConfig,
    *,
    category: str = "clips",
    slug: str | None = None,
) -> NormalizeResult:
    """Fetch a web page and normalize it into ``raw/clips/``.

    The fetch sends no identifying information about the user or their project:
    a generic client name only.
    """
    import httpx

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ConversionError(f"unsupported URL scheme: {parsed.scheme or '(none)'}")

    try:
        response = httpx.get(
            url,
            timeout=config.normalize.fetch_timeout_s,
            follow_redirects=True,
            headers={"User-Agent": "iwiki/0.1 (knowledge base ingest)"},
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise ConversionError(f"could not fetch {url}: {exc}") from exc

    converted = convert_html(response.text, url=url)
    base = slug or slugify(converted.title, fallback=parsed.netloc or "clip")

    raw_dir = resolve_within(config.layout.raw, category)
    raw_dir.mkdir(parents=True, exist_ok=True)
    original_rel = f"raw/{category}/{base}.html"
    (raw_dir / f"{base}.html").write_text(response.text, encoding="utf-8")

    markdown_rel = f"raw/{category}/{base}.md"
    text = _with_provenance_header(converted, origin=None, url=url, original_rel=original_rel)
    (raw_dir / f"{base}.md").write_text(text, encoding="utf-8")

    repo = WikiRepo(config)
    record = SourceRecord(
        path=markdown_rel,
        sha256=sha256_text(text),
        status="normalized",
        original_path=original_rel,
        original_sha256=sha256_text(response.text),
        title=converted.title,
        category=category,
        source_url=url,
        media_type="text/html",
        bytes=len(text.encode("utf-8")),
        lines=len(text.splitlines()),
        normalizer=converted.backend,
        notes=list(converted.notes),
    )
    repo.append_manifest(record.to_dict())
    return NormalizeResult(record=record, markdown_path=raw_dir / f"{base}.md", cached=False)


def _with_provenance_header(
    converted: Converted,
    *,
    origin: Path | None,
    url: str | None,
    original_rel: str | None,
) -> str:
    """Prepend a small provenance block to the normalized Markdown.

    Written as an HTML comment rather than YAML frontmatter on purpose: this
    file lives in ``raw/``, where frontmatter would invite the mistake of
    treating a source as a wiki page. The header also pushes the document's
    first real line to a stable offset, so anchors stay meaningful.
    """
    lines = [
        "<!-- iwiki:normalized",
        f"  title: {converted.title}",
        f"  backend: {converted.backend}",
        f"  normalized_at: {datetime.now(UTC).isoformat(timespec='seconds')}",
    ]
    if origin is not None:
        lines.append(f"  original_name: {origin.name}")
    if original_rel:
        lines.append(f"  original: {original_rel}")
    if url:
        lines.append(f"  url: {url}")
    for note in converted.notes:
        lines.append(f"  note: {note}")
    lines.append("-->")
    return tidy_markdown("\n".join(lines) + "\n\n" + converted.text)
