"""`config/embeddings.yaml`: the embedding configuration verified against the gateway.

Written by `python -m app.integrations.embeddings.probe`. Its model and dimension must match
`EMBEDDING_MODEL` and `EMBEDDING_DIMENSION`; the KB column type and the active index generation are
checked against it at startup (`app/kb/health.py`). `revision` names this exact model behaviour:
when the probe's canary vector stops matching, the model changed under the same name, and the
index must be rebuilt as a new generation (docs/RAG_OPERATIONS.md).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from app.core.settings import Settings
from app.integrations.embeddings.base import EmbeddingConfig

EMBEDDINGS_PATH = Path(__file__).resolve().parents[3] / "config" / "embeddings.yaml"
DEFAULT_QUERY_INSTRUCTION = (
    "Given a web search query, retrieve relevant passages that answer the query"
)
CANARY_MATCH = 0.999


class Canary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    head: list[float] = Field(min_length=8)


class EmbeddingFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    probed_at: str
    provider: str
    model: str
    revision: str
    dimension: int = Field(gt=0)
    normalized: bool
    batch_input: bool
    encoding_format: str
    query_instruction: str | None = DEFAULT_QUERY_INSTRUCTION
    canary: Canary

    def to_config(self) -> EmbeddingConfig:
        return EmbeddingConfig(
            provider=self.provider,
            model=self.model,
            revision=self.revision,
            dim=self.dimension,
            query_instruction=self.query_instruction,
        )


class EmbeddingConfigError(RuntimeError):
    """Settings, `config/embeddings.yaml` and the index disagree: vector search must not run."""


def load_embedding_file(path: Path = EMBEDDINGS_PATH) -> EmbeddingFile | None:
    if not path.exists():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return EmbeddingFile.model_validate(data)


def check_settings(settings: Settings, file: EmbeddingFile | None) -> EmbeddingConfig:
    """The gateway embedding config, or `EmbeddingConfigError` if it isn't verified or disagrees."""
    if file is None:
        raise EmbeddingConfigError(
            "config/embeddings.yaml is missing: run `uv run python -m "
            "app.integrations.embeddings.probe` to verify the model and dimension"
        )
    problems = []
    if file.model != settings.embedding_model:
        problems.append(f"EMBEDDING_MODEL={settings.embedding_model} but verified {file.model}")
    if file.dimension != settings.embedding_dimension:
        problems.append(
            f"EMBEDDING_DIMENSION={settings.embedding_dimension} but verified {file.dimension}"
        )
    if file.provider != settings.embeddings_provider:
        problems.append(
            f"EMBEDDINGS_PROVIDER={settings.embeddings_provider} but verified {file.provider}"
        )
    if problems:
        raise EmbeddingConfigError("; ".join(problems))
    return file.to_config()


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def canary_matches(stored: Canary, head: Sequence[float]) -> bool:
    n = min(len(stored.head), len(head))
    return cosine(stored.head[:n], head[:n]) >= CANARY_MATCH
