"""Embedder interface, shared validation, the local fastembed embedder and a deterministic fake.

The default provider is the self-hosted gateway (`gateway.py`, ADR-007): `qwen3-embedding:0.6b`,
1024 dims, verified by `python -m app.integrations.embeddings.probe`. fastembed stays as an explicit
alternative (`EMBEDDINGS_PROVIDER=fastembed`); vectors from different configs never share an index
generation (`EmbeddingConfig.key`).

fastembed: `TextEmbedding(model_name=..., cache_dir=..., threads=..., lazy_load=...)`;
`embed(docs, batch_size=256)` / `query_embed` / `passage_embed` yield numpy arrays.
BAAI/bge-small-en-v1.5 gives 384-dim normalized vectors.
https://github.com/qdrant/fastembed/blob/main/fastembed/text/text_embedding.py
"""

from __future__ import annotations

import hashlib
import math
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from app.integrations.llm.errors import LLMError

DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"
DEFAULT_DIM = 384
GATEWAY_DIM = 1024
# Upper bound per input; chunks are ~350 tokens, so this only stops runaway inputs.
MAX_INPUT_CHARS = 8000


@dataclass(frozen=True)
class EmbeddingConfig:
    """Everything that makes two vectors comparable. Vectors with different keys never mix."""

    provider: str
    model: str
    revision: str
    dim: int
    query_instruction: str | None = None

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}@{self.revision}/{self.dim}"


@runtime_checkable
class Embedder(Protocol):
    @property
    def dim(self) -> int: ...

    @property
    def config(self) -> EmbeddingConfig: ...

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class EmbeddingInputError(ValueError):
    """Empty, non-string or oversized input: a caller bug, never retried."""


class EmbeddingOutputError(LLMError):
    """The provider returned the wrong vector count, the wrong dimension, or non-finite values."""


class EmbeddingCancelled(RuntimeError):
    """The caller's cancel event was set between batches."""


def validate_inputs(texts: Sequence[str], *, max_chars: int = MAX_INPUT_CHARS) -> list[str]:
    if isinstance(texts, str):
        raise EmbeddingInputError("expected a sequence of strings, got one string")
    items = list(texts)
    if not items:
        raise EmbeddingInputError("no texts to embed")
    for i, text in enumerate(items):
        if not isinstance(text, str):
            raise EmbeddingInputError(f"input {i} is not a string")
        if not text.strip():
            raise EmbeddingInputError(f"input {i} is empty")
        if len(text) > max_chars:
            raise EmbeddingInputError(f"input {i} has {len(text)} characters (max {max_chars})")
    return items


def normalize_vector(values: Sequence[float], dim: int) -> list[float]:
    """Check one vector (dimension, finite values, non-zero) and return it L2-normalized."""
    if len(values) != dim:
        raise EmbeddingOutputError(f"expected {dim} dimensions, got {len(values)}")
    vector = [float(v) for v in values]
    if not all(math.isfinite(v) for v in vector):
        raise EmbeddingOutputError("vector has NaN or infinite values")
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0.0:
        raise EmbeddingOutputError("vector is all zeros")
    return [v / norm for v in vector]


def validate_vectors(
    vectors: Sequence[Sequence[float]], *, count: int, dim: int
) -> list[list[float]]:
    if len(vectors) != count:
        raise EmbeddingOutputError(f"expected {count} vectors, got {len(vectors)}")
    return [normalize_vector(v, dim) for v in vectors]


class FastEmbedEmbedder:
    """Local ONNX model, loaded on first use. Not the default since ADR-007."""

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL,
        *,
        dim: int = DEFAULT_DIM,
        cache_dir: str | None = None,
        threads: int | None = None,
        batch_size: int = 64,
    ) -> None:
        self.model_name = model_name
        self._dim = dim
        self._cache_dir = cache_dir
        self._threads = threads
        self._batch_size = batch_size
        self._model: Any = None
        self._lock = threading.Lock()

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def config(self) -> EmbeddingConfig:
        return EmbeddingConfig("fastembed", self.model_name, "local", self._dim)

    def _load(self) -> Any:
        if self._model is None:
            with self._lock:
                if self._model is None:
                    from fastembed import TextEmbedding

                    self._model = TextEmbedding(
                        model_name=self.model_name,
                        cache_dir=self._cache_dir,
                        threads=self._threads,
                    )
        return self._model

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        items = validate_inputs(texts)
        vectors = self._load().passage_embed(items, batch_size=self._batch_size)
        return validate_vectors([list(v) for v in vectors], count=len(items), dim=self._dim)

    def embed_query(self, text: str) -> list[float]:
        (item,) = validate_inputs([text])
        vector = next(iter(self._load().query_embed(item)))
        return normalize_vector(list(vector), self._dim)


class FakeEmbedder:
    """Deterministic, normalized pseudo-embeddings from a hash of the text (tests only).

    Similar texts don't get similar vectors, so retrieval-quality tests use keyword search or
    hand-built vectors; the fake is for plumbing, filters and incremental-indexing tests. `calls`
    and `embedded` count usage so tests can prove "0 chunks re-embedded".
    """

    def __init__(self, dim: int = GATEWAY_DIM, *, model: str = "fake-embedding") -> None:
        self._dim = dim
        self._model = model
        self.calls = 0
        self.embedded: list[str] = []

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def config(self) -> EmbeddingConfig:
        return EmbeddingConfig("fake", self._model, "test", self._dim)

    def _vector(self, text: str) -> list[float]:
        values: list[float] = []
        counter = 0
        while len(values) < self._dim:
            digest = hashlib.sha256(f"{counter}:{text}".encode()).digest()
            values.extend((byte - 127.5) / 127.5 for byte in digest)
            counter += 1
        return normalize_vector(values[: self._dim], self._dim)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        items = validate_inputs(texts)
        self.calls += 1
        self.embedded.extend(items)
        return [self._vector(text) for text in items]

    def embed_query(self, text: str) -> list[float]:
        (item,) = validate_inputs([text])
        self.calls += 1
        return self._vector(item)


def build_embedder(provider: str) -> Embedder:
    """Local embedders only; the gateway embedder needs settings: use `factory.build_embedder`."""
    if provider == "fake":
        return FakeEmbedder()
    if provider == "fastembed":
        return FastEmbedEmbedder()
    raise ValueError(f"use app.integrations.embeddings.factory for provider {provider!r}")
