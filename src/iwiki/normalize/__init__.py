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

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from iwiki.config import IwikiConfig

if TYPE_CHECKING:
    from iwiki.codegraph import CodeGraph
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
    "locate_repo",
    "normalize_repo",
    "normalize_source",
    "normalize_url",
    "snapshot_root_rel",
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
    """Absolute path of the normalized Markdown — what anchors point at.

    For a code-repository snapshot this is the snapshot *directory*; the text
    a model reads is ``digest`` and citations point at files inside it."""
    cached: bool = False
    """True when the content hash matched and no conversion ran (design §8)."""
    digest: str | None = None
    """Code repositories only: the deterministic codegraph digest the analyst
    reads in place of a file body. None for every other source kind."""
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


def snapshot_root_rel(origin: Path, *, name: str | None = None) -> str:
    """The manifest key and anchor prefix a repository snapshot will occupy.

    One derivation, shared by normalize and by every consumer that needs to
    reason about a snapshot before it exists (the withdrawn-source gate, the
    withdraw endpoints): the readable name, else ``repo-<hash8>`` of the
    resolved path. Pure and deterministic — same origin, same key.
    """
    readable = slugify(name or origin.name, fallback="")
    if readable:
        return f"raw/code/{readable}"
    digest = hashlib.sha256(str(origin).encode()).hexdigest()[:8]
    return f"raw/code/repo-{digest}"


def locate_repo(source: Path | str, config: IwikiConfig) -> Path | None:
    """The resolved path when *source* names a code-repository directory, else None.

    Two deterministic markers qualify a directory as a repository: a ``.git``
    entry, or at least one recognized code file. A folder of PDFs (docs to
    expand per-file) matches neither, so the caller falls through to the
    per-file normalizer. A mixed folder counts as a repo — the snapshot
    keeps every byte, and a stray ``.py`` beside PDFs is more likely intent
    than accident.
    """
    from iwiki.codegraph import CODE_SUFFIXES

    candidate = Path(source).expanduser()
    if not candidate.is_absolute():
        candidate = config.root / candidate
    if not candidate.is_dir():
        return None
    if (candidate / ".git").exists():
        return candidate
    for found in candidate.rglob("*"):
        if found.is_file() and found.suffix.lower() in CODE_SUFFIXES:
            return candidate
    return None


def normalize_repo(
    origin: Path | str,
    config: IwikiConfig,
    *,
    force: bool = False,
    name: str | None = None,
) -> tuple[NormalizeResult, CodeGraph]:
    """Snapshot a code repository into ``raw/code/<name>/`` and graph it.

    Returns the manifest record (one per repository — a hundred-file repo is
    one source, not a hundred) together with the extracted codegraph, so the
    caller can index the graph and render the digest without re-parsing.

    Cache and replacement semantics, mirroring ``normalize_source``:

    * unchanged repository at the recorded origin → cached, zero-cost, the
      graph is re-extracted from the existing snapshot (cheap, deterministic);
    * changed repository at the recorded origin → the snapshot is replaced,
      exactly like a changed PDF is re-converted;
    * a *different* origin under an existing snapshot name → refused unless
      ``force``, so pointing ingest at another repo can never silently mix
      with the old snapshot's citation anchors.
    """
    from iwiki.codegraph import BINARY_SUFFIXES, extract_codegraph, snapshot_repo
    from iwiki.codegraph import _language as language_of

    path = Path(origin).expanduser().resolve()
    if not path.is_dir():
        raise ConversionError(f"not a directory: {origin}")

    repo = WikiRepo(config)

    # The web workbench refers to a repository by its PREVIEW path, which is
    # the snapshot directory itself (raw/code/<name>/). A snapshot is already
    # in its final home: register it in place — never re-copy it, and never
    # mistake its path for a different origin fighting over the same name.
    # Semantics mirror _register_in_place for Markdown sources: raw/ is
    # human-owned, and copying would shift the line numbers every citation
    # anchor points at.
    raw_code_root = (config.layout.raw / "code").resolve()
    try:
        under_code = path.relative_to(raw_code_root)
    except ValueError:
        under_code = None
    if under_code is not None and str(under_code) != ".":
        return _register_snapshot_in_place(
            raw_code_root / under_code.parts[0], config, repo
        )

    root_rel = snapshot_root_rel(path, name=name)
    snapshot_name = root_rel.rsplit("/", 1)[-1]
    dest = config.layout.raw / "code" / snapshot_name
    existing = repo.read_manifest().get(root_rel)
    origin_hash = _tree_hash(path)

    same_origin = bool(existing) and existing.get("original_path") == str(path)
    if dest.exists() and not (same_origin or force):
        raise FileExistsError(
            f"snapshot {root_rel} already exists for a different origin; "
            "pass force=True (or --force) to replace it"
        )
    if (
        dest.exists()
        and same_origin
        and existing.get("original_sha256") == origin_hash
        and not force
    ):
        graph = extract_codegraph(dest, root_rel)
        record = SourceRecord.from_dict(existing)
        return (
            NormalizeResult(
                record=record, markdown_path=dest, cached=True,
                digest=repo_digest(graph, root_rel),
            ),
            graph,
        )

    snapshot = snapshot_repo(path, config.layout.raw / "code", name=name, force=True)
    root_rel = snapshot.root_rel
    graph = extract_codegraph(snapshot.root_path, root_rel)

    languages: dict[str, int] = {}
    total_lines = 0
    for relative in snapshot.files:
        file_path = snapshot.root_path / relative
        if file_path.suffix in BINARY_SUFFIXES:
            continue
        try:
            total_lines += len(file_path.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            continue
        lang = language_of(file_path.suffix)
        languages[lang] = languages.get(lang, 0) + 1

    langs = ", ".join(f"{lang} {count}" for lang, count in sorted(languages.items()) if lang)
    record = SourceRecord(
        path=root_rel,
        sha256=origin_hash,
        status="normalized",
        original_path=str(path),
        original_sha256=origin_hash,
        title=snapshot_name,
        category="code",
        media_type="code",
        bytes=snapshot.bytes_total,
        lines=total_lines,
        normalizer="codegraph",
        notes=[
            f"{len(snapshot.files)} files ({langs or 'no recognized languages'})",
            *(
                [f"{len(graph.nodes) - len(snapshot.files)} symbols extracted"]
                if len(graph.nodes) > len(snapshot.files)
                else []
            ),
            *(["symbol cap reached; graph truncated"] if graph.truncated else []),
        ],
    )
    repo.append_manifest(record.to_dict())
    result = NormalizeResult(
        record=record, markdown_path=snapshot.root_path, cached=False,
        digest=repo_digest(graph, root_rel),
    )
    return result, graph


def _register_snapshot_in_place(
    snapshot_root: Path, config: IwikiConfig, repo: WikiRepo
) -> tuple[NormalizeResult, CodeGraph]:
    """Register a snapshot that already lives under ``raw/code/``, without copying.

    The web workbench refers to a repository by its preview path — the
    snapshot directory itself. Its bytes were written once by
    ``snapshot_repo`` and its line numbers are citation anchors, so the tree
    is left byte-for-byte as it is and the manifest record is refreshed only
    when the tree hash changed (a human edited the snapshot in place —
    raw/ is theirs to edit; the record must tell the truth about it).
    """
    from iwiki.codegraph import BINARY_SUFFIXES, _iter_snapshot_files, extract_codegraph
    from iwiki.codegraph import _language as language_of

    root_rel = f"raw/code/{snapshot_root.name}"
    tree_hash = _tree_hash(snapshot_root)
    existing = repo.read_manifest().get(root_rel)
    graph = extract_codegraph(snapshot_root, root_rel)

    if existing and existing.get("sha256") == tree_hash:
        record = SourceRecord.from_dict(existing)
        return (
            NormalizeResult(
                record=record, markdown_path=snapshot_root, cached=True,
                digest=repo_digest(graph, root_rel),
            ),
            graph,
        )

    files = [p.relative_to(snapshot_root).as_posix() for p in _iter_snapshot_files(snapshot_root)]
    languages: dict[str, int] = {}
    total_lines = 0
    bytes_total = 0
    for relative in files:
        file_path = snapshot_root / relative
        bytes_total += file_path.stat().st_size
        if file_path.suffix in BINARY_SUFFIXES:
            continue
        try:
            total_lines += len(file_path.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            continue
        lang = language_of(file_path.suffix)
        languages[lang] = languages.get(lang, 0) + 1

    langs = ", ".join(f"{lang} {count}" for lang, count in sorted(languages.items()) if lang)
    record = SourceRecord(
        path=root_rel,
        sha256=tree_hash,
        status="normalized",
        original_path=(existing or {}).get("original_path"),
        original_sha256=tree_hash,
        title=snapshot_root.name,
        category="code",
        media_type="code",
        bytes=bytes_total,
        lines=total_lines,
        normalizer="codegraph",
        notes=[
            f"{len(files)} files ({langs or 'no recognized languages'})",
            "registered in place (snapshot already under raw/code/)",
        ],
    )
    repo.append_manifest(record.to_dict())
    result = NormalizeResult(
        record=record, markdown_path=snapshot_root, cached=False,
        digest=repo_digest(graph, root_rel),
    )
    return result, graph


def _tree_hash(origin: Path) -> str:
    """One hash over a repository tree: path and bytes of every snapshot file.

    Same role as a file's sha256 in :func:`normalize_source`, but over a
    tree — any changed, added, or removed file invalidates the cache, while
    an untouched repository re-ingests at zero cost.
    """
    from iwiki.codegraph import _iter_snapshot_files

    digest = hashlib.sha256()
    for file_path in _iter_snapshot_files(origin):
        relative = file_path.relative_to(origin).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(file_path.read_bytes())
    return digest.hexdigest()


def repo_digest(graph: CodeGraph, root_rel: str, *, max_chars: int = 48_000) -> str:
    """Render the deterministic digest a model reads in place of repo text.

    Per file: line count, first docstring line, and its symbols with their
    definition lines; then the resolved import edges. This is the codegraph
    in prose form — the analyst reads it inline and pulls whole files with
    ``read_raw`` where the plan needs detail. Soft-capped at ``max_chars``
    (the inline-source budget) by trimming symbol lists, never by hiding the
    truncation.
    """
    files = [node for node in graph.nodes if node.kind == "file"]
    symbols: dict[str, list] = {}
    for node in graph.nodes:
        if node.kind != "file":
            symbols.setdefault(node.id.rsplit("#", 1)[0], []).append(node)

    imports = [
        edge for edge in graph.edges if edge.kind == "imports" and edge.src.startswith(root_rel)
    ]
    imports.sort(key=lambda edge: (edge.src, edge.dst))

    lines = [
        f"# 代码仓库快照:{root_rel}",
        "",
        f"文件 {len(files)} 个;符号 {len(graph.nodes) - len(files)} 个;"
        f"仓库内 import 边 {len(imports)} 条。",
        "引用锚点格式:`<文件相对路径>#L<起>-L<止>`(相对本快照根,行号即文件真实行号)。",
        "下面的符号表是导航地图;写 evidence 前用 `read_raw` 读对应文件核对真实代码。",
        "",
    ]
    for node in files:
        relative = node.name
        entries = symbols.get(node.id, [])
        doc = f" —— {node.doc}" if node.doc else ""
        lines.append(f"## {relative}{doc}")
        for symbol in entries[:12]:
            symbol_doc = f" —— {symbol.doc}" if symbol.doc else ""
            lines.append(f"- `{symbol.name}`:{symbol.kind}(L{symbol.line}){symbol_doc}")
        if len(entries) > 12:
            lines.append(f"- …还有 {len(entries) - 12} 个符号,见文件本体")
        lines.append("")
    if imports:
        lines.append("## 仓库内依赖(import 边)")
        for edge in imports:
            src = edge.src.removeprefix(f"{root_rel}/")
            dst = edge.dst.removeprefix(f"{root_rel}/")
            lines.append(f"- `{src}` → `{dst}`")
        lines.append("")
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n\n…(摘要超长被截断;完整符号信息请用 read_raw 逐文件读取)"
    return text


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
