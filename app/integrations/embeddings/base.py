"""Embedder interface plus the default local fastembed implementation and a deterministic fake.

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
from typing import Any, Protocol, runtime_checkable

DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"
DEFAULT_DIM = 384


@runtime_checkable
class Embedder(Protocol):
    @property
    def dim(self) -> int: ...

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class FastEmbedEmbedder:
    """Loads the ONNX model on first use (the Docker image bakes it in, SPEC §26)."""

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
        model = self._load()
        vectors = model.passage_embed(list(texts), batch_size=self._batch_size)
        return [[float(x) for x in vector] for vector in vectors]

    def embed_query(self, text: str) -> list[float]:
        model = self._load()
        vector = next(iter(model.query_embed(text)))
        return [float(x) for x in vector]


class FakeEmbedder:
    """Deterministic, normalized pseudo-embeddings from a hash of the text (tests only)."""

    def __init__(self, dim: int = DEFAULT_DIM) -> None:
        self._dim = dim

    @property
    def dim(self) -> int:
        return self._dim

    def _vector(self, text: str) -> list[float]:
        values: list[float] = []
        counter = 0
        while len(values) < self._dim:
            digest = hashlib.sha256(f"{counter}:{text}".encode()).digest()
            values.extend((byte - 127.5) / 127.5 for byte in digest)
            counter += 1
        values = values[: self._dim]
        norm = math.sqrt(sum(v * v for v in values)) or 1.0
        return [v / norm for v in values]

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


def build_embedder(provider: str) -> Embedder:
    if provider == "fake":
        return FakeEmbedder()
    return FastEmbedEmbedder()
