"""Read-only sync from folders maintained by cloud-drive clients.

iwiki does not speak any cloud protocol. A desktop client (Weiyun, WeDrive,
Nextcloud, and similar) mirrors remote files into a local folder, and this
module reads that folder. Everything that needs a credential or a network
connection stays in the client, which is where it already lives.

Guarantees:

* The sync folder is only read. Nothing is written, moved, or deleted in it.
* Each file is normalised into ``raw/`` through the same path as a manual
  ingest, so provenance and the SHA-256 cache apply unchanged.
* A file already present and unchanged is skipped at zero cost.
* Files that are still being written by the client (temporary or partial
  download names) are skipped, so a half-synced file is never ingested.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from iwiki.config import IwikiConfig
from iwiki.normalize import SUPPORTED_SUFFIXES, ConversionError, normalize_source

__all__ = ["SyncReport", "is_partial_download", "sync_directories"]

# Names clients use while a download is in flight. Ingesting these would record
# a truncated file as if it were a complete source.
_PARTIAL_SUFFIXES = frozenset({".part", ".tmp", ".crdownload", ".download", ".partial"})
_PARTIAL_PREFIXES = ("~$", ".~", "._")


def is_partial_download(path: Path) -> bool:
    """True for names a sync client uses for files that are not finished yet."""
    name = path.name
    if name.startswith(_PARTIAL_PREFIXES) or name.startswith("."):
        return True
    return path.suffix.lower() in _PARTIAL_SUFFIXES


@dataclass
class SyncReport:
    """What one sync pass did. Counts are for the summary line; ``new`` and
    ``changed`` name the raw paths that now need an ingest."""

    scanned: int = 0
    new: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    unchanged: int = 0
    skipped_partial: int = 0
    unsupported: int = 0
    failed: list[str] = field(default_factory=list)
    missing_dirs: list[str] = field(default_factory=list)

    @property
    def needs_ingest(self) -> list[str]:
        return [*self.new, *self.changed]


def _stable_slug(folder: Path, path: Path) -> str:
    """A raw name that is the same on every sync and different for every file.

    Derived from the folder name and the path inside it, not from the title.
    Titles collide: Chinese file names fold to nothing ASCII, and two different
    documents called "笔记" would overwrite each other in ``raw/``. Identity
    comes from the location, so an edited file keeps its name and a new file
    gets a new one.
    """
    import hashlib
    import re
    import unicodedata

    rel = path.relative_to(folder).as_posix()
    digest = hashlib.sha256(f"{folder.name}/{rel}".encode()).hexdigest()[:8]
    folded = unicodedata.normalize("NFKD", path.stem).encode("ascii", "ignore").decode()
    readable = re.sub(r"[^a-z0-9]+", "-", folded.lower()).strip("-")[:40] or "src"
    return f"{readable}-{digest}"


def _iter_candidates(folder: Path):
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            yield path


def sync_directories(
    config: IwikiConfig,
    folders: list[str] | None = None,
    *,
    dry_run: bool = False,
) -> SyncReport:
    """Normalise new and changed files from sync folders into ``raw/``.

    Args:
        folders: Folders to read. Defaults to ``[sources] sync_dirs`` in
            ``iwiki.toml``.
        dry_run: Report what would change without writing anything to ``raw/``.
    """
    from iwiki.repo import WikiRepo

    roots = folders if folders is not None else config.sources.sync_dirs
    report = SyncReport()
    repo = WikiRepo(config)
    manifest = repo.read_manifest()

    for raw_root in roots:
        folder = Path(raw_root).expanduser().resolve()
        if not folder.is_dir():
            report.missing_dirs.append(str(folder))
            continue

        for path in _iter_candidates(folder):
            if is_partial_download(path):
                report.skipped_partial += 1
                continue
            if path.suffix.lower() not in SUPPORTED_SUFFIXES:
                report.unsupported += 1
                continue

            report.scanned += 1
            slug = _stable_slug(folder, path)
            try:
                outcome = _classify(path, slug, manifest)
            except OSError:
                report.failed.append(str(path))
                continue

            if outcome == "unchanged":
                report.unchanged += 1
                continue
            if dry_run:
                (report.new if outcome == "new" else report.changed).append(slug)
                continue

            try:
                result = normalize_source(path, config, slug=slug)
            except ConversionError:
                report.failed.append(str(path))
                continue
            (report.new if outcome == "new" else report.changed).append(result.raw_rel)
            manifest = repo.read_manifest()

    return report


def _classify(path: Path, slug: str, manifest: dict[str, dict]) -> str:
    """'new', 'changed', or 'unchanged' for one file.

    Unchanged means a record already holds these exact bytes. Changed means the
    file's stable name is already in ``raw/`` but its bytes differ, so the
    source was edited. Anything else is new.
    """
    from iwiki.normalize import category_for
    from iwiki.normalize.manifest import sha256_file

    digest = sha256_file(path)
    if any(record.get("original_sha256") == digest for record in manifest.values()):
        return "unchanged"
    candidate = f"raw/{category_for(path)}/{slug}.md"
    return "changed" if candidate in manifest else "new"


