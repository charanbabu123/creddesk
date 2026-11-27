"""Optional reranking behind `search.reranker` in config/retrieval.yaml (plan D5).

The default is `none`. An LLM reranker on the gateway is ruled out: qwen3-14b takes ~9 s per call
at p50 and its thinking can't be turned off (ADR-006). The `cross_encoder` option is a small local
CPU model through fastembed, kept as an experiment that's adopted only if the dev-split eval shows
a meaningful gain (MRR +0.05 or more) within the latency budget (docs/RETRIEVAL_EVALUATION.md).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol

CROSS_ENCODER_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"


class Reranker(Protocol):
    name: str

    def rerank(self, query: str, passages: Sequence[str]) -> list[float]: ...


class NoopReranker:
    name = "none"

    def rerank(self, query: str, passages: Sequence[str]) -> list[float]:
        return [0.0] * len(passages)


class CrossEncoderReranker:
    """fastembed `TextCrossEncoder` (ONNX, CPU), loaded on first use.
    https://github.com/qdrant/fastembed (rerank/cross_encoder)."""

    name = "cross_encoder"

    def __init__(self, model_name: str = CROSS_ENCODER_MODEL) -> None:
        self.model_name = model_name
        self._model: Any = None

    def rerank(self, query: str, passages: Sequence[str]) -> list[float]:
        if not passages:
            return []
        if self._model is None:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            self._model = TextCrossEncoder(model_name=self.model_name)
        return [float(s) for s in self._model.rerank(query, list(passages))]


def build_reranker(name: str) -> Reranker:
    if name == "cross_encoder":
        return CrossEncoderReranker()
    return NoopReranker()
