"""Embedding backends for the semantic navigation fallback.

Semantic search occupies a deliberately small role here. It is **not** an
answer source — answers always come from whole pages, never from chunks
(design §4.3, §12). Its only job is to help the model find *which page to read*
when index navigation comes up short, which is what lets the system scale past
a few hundred pages without giving up the precision of explicit structure.

That narrow role is why ``NullEmbedder`` is the default and a perfectly usable
configuration: with no embeddings available, ``search_wiki(mode="semantic")``
degrades to full-text search and the paradigm is untouched. The gateway this
was first deployed against serves no embeddings endpoint at all.
"""

from __future__ import annotations

import hashlib
import math
import struct
from typing import Protocol, runtime_checkable

from iwiki.config import EmbeddingConfig

__all__ = [
    "Embedder",
    "HashEmbedder",
    "NullEmbedder",
    "OpenAIEmbedder",
    "build_embedder",
    "cosine",
    "pack_vector",
    "unpack_vector",
]


@runtime_checkable
class Embedder(Protocol):
    """Turns text into vectors. ``enabled`` False means "do not even try"."""

    @property
    def enabled(self) -> bool: ...

    @property
    def dimensions(self) -> int: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class NullEmbedder:
    """The default. Reports disabled so callers fall back to FTS."""

    enabled = False
    dimensions = 0

    def embed(self, texts: list[str]) -> list[list[float]]:
        return []


class HashEmbedder:
    """Deterministic pseudo-embeddings from token hashing.

    Exists so the vector code path — chunking, packing, storage, cosine
    ranking, incremental re-embedding — is exercised by the test suite without
    a network call or an API key. Its vectors carry real lexical signal (shared
    tokens produce shared dimensions), so ranking tests are meaningful, but it
    is no substitute for a real model and never the production default.
    """

    enabled = True

    def __init__(self, dimensions: int = 256) -> None:
        self.dimensions = dimensions

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(text) for text in texts]

    def _one(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        for token in _tokenize(text):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            slot = int.from_bytes(digest[:4], "little") % self.dimensions
            sign = 1.0 if digest[4] & 1 else -1.0
            vector[slot] += sign
        return _normalize(vector)


class OpenAIEmbedder:
    """Real embeddings via an OpenAI-compatible ``/embeddings`` endpoint.

    ``base_url`` is configured separately from the chat gateway because the two
    frequently live in different places.
    """

    enabled = True

    def __init__(self, config: EmbeddingConfig, api_key: str, base_url: str | None) -> None:
        self._config = config
        self._api_key = api_key
        self._base_url = (base_url or "https://api.openai.com/v1").rstrip("/")
        self.dimensions = config.dimensions
        self._client = None

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        import httpx

        if self._client is None:
            self._client = httpx.Client(timeout=60.0)
        response = self._client.post(
            f"{self._base_url}/embeddings",
            headers={"Authorization": f"Bearer {self._api_key}"},
            json={"model": self._config.model, "input": texts},
        )
        response.raise_for_status()
        payload = response.json()
        vectors = [item["embedding"] for item in sorted(payload["data"], key=lambda d: d["index"])]
        if vectors:
            self.dimensions = len(vectors[0])
        return [_normalize(v) for v in vectors]


def build_embedder(config: EmbeddingConfig, *, api_key: str | None, base_url: str | None):
    """Construct the configured backend, degrading rather than raising.

    A misconfigured embedder must not take the knowledge base down: semantic
    search is a convenience, and losing it costs a navigation shortcut, not
    correctness. So an ``openai`` backend with no key resolves to Null.
    """
    if config.backend == "none":
        return NullEmbedder()
    if config.backend == "hash":
        return HashEmbedder(dimensions=config.dimensions or 256)
    if config.backend == "openai":
        if not api_key:
            return NullEmbedder()
        return OpenAIEmbedder(config, api_key, config.base_url or base_url)
    return NullEmbedder()


# --------------------------------------------------------------------------- #
# Vector helpers
# --------------------------------------------------------------------------- #


def pack_vector(vector: list[float]) -> bytes:
    """float32 little-endian — the layout sqlite-vec expects."""
    return struct.pack(f"<{len(vector)}f", *vector)


def unpack_vector(blob: bytes) -> list[float]:
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob[: count * 4]))


def cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity, used for the pure-Python ranking fallback.

    Vectors from this module are already normalized, so this is a dot product
    in practice; the full form is kept so externally supplied vectors behave.
    """
    if not a or not b:
        return 0.0
    size = min(len(a), len(b))
    dot = sum(a[i] * b[i] for i in range(size))
    norm_a = math.sqrt(sum(x * x for x in a[:size]))
    norm_b = math.sqrt(sum(x * x for x in b[:size]))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    if norm == 0.0:
        return vector
    return [x / norm for x in vector]


def _tokenize(text: str) -> list[str]:
    """Word tokens plus CJK bigrams.

    Chinese has no whitespace token boundaries, so bigrams stand in for
    segmentation — the same reason FTS5 is configured with the trigram
    tokenizer rather than unicode61.
    """
    tokens: list[str] = []
    buffer: list[str] = []
    cjk: list[str] = []

    def flush_word() -> None:
        if buffer:
            tokens.append("".join(buffer).lower())
            buffer.clear()

    def flush_cjk() -> None:
        if cjk:
            tokens.extend(cjk)
            for index in range(len(cjk) - 1):
                tokens.append(cjk[index] + cjk[index + 1])
            cjk.clear()

    for char in text:
        if "一" <= char <= "鿿":
            flush_word()
            cjk.append(char)
        elif char.isalnum():
            flush_cjk()
            buffer.append(char)
        else:
            flush_word()
            flush_cjk()
    flush_word()
    flush_cjk()
    return tokens
