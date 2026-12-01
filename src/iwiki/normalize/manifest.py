"""``raw/.manifest.jsonl`` — one line per source (design §2.2, §4.2 ①).

Append-only JSONL so it stays greppable with ordinary Unix tools and merges
without ceremony. The SHA-256 of the original bytes is the ingest cache key:
an unchanged file is skipped outright, which is the single most effective cost
lever in the system (design §8 lever 1).
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

__all__ = ["SourceRecord", "SourceStatus", "sha256_file", "sha256_text"]

SourceStatus = Literal["normalized", "ingested", "quarantined", "failed", "skipped"]

_HASH_CHUNK = 1 << 20


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class SourceRecord:
    """One manifest line.

    ``path`` is the *normalized* Markdown, because that is what page anchors
    point at and what the analyst reads. ``original_path`` keeps the untouched
    original next to it — a citation that cannot be checked against the real
    document is not provenance.
    """

    path: str
    sha256: str
    status: SourceStatus = "normalized"
    original_path: str | None = None
    original_sha256: str | None = None
    title: str = ""
    category: str = "docs"
    source_url: str | None = None
    media_type: str = ""
    bytes: int = 0
    lines: int = 0
    normalizer: str = ""
    ingested_at: str | None = None
    run_id: str | None = None
    quarantine_reason: str | None = None
    notes: list[str] = field(default_factory=list)
    recorded_at: str = ""

    def __post_init__(self) -> None:
        if not self.recorded_at:
            self.recorded_at = datetime.now(UTC).isoformat()

    def to_dict(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value not in (None, [], "")}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceRecord:
        allowed = {field_name for field_name in cls.__dataclass_fields__}
        return cls(**{key: value for key, value in data.items() if key in allowed})
