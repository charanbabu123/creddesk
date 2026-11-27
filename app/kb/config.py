"""`config/retrieval.yaml` loader: chunking, search, gate and context settings (plan D4-D6)."""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.kb.chunker import ChunkParams

RETRIEVAL_PATH = Path(__file__).resolve().parents[2] / "config" / "retrieval.yaml"


class ChunkingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_tokens: int = Field(default=350, ge=50, le=2000)
    overlap: float = Field(default=0.15, ge=0.0, le=0.5)

    def params(self) -> ChunkParams:
        return ChunkParams(self.target_tokens, self.overlap)


class SearchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["hybrid", "vector", "keyword"] = "hybrid"
    vector_candidates: int = Field(default=50, ge=1, le=500)
    keyword_candidates: int = Field(default=50, ge=1, le=500)
    rrf_k: int = Field(default=60, ge=1, le=1000)
    top_k: int = Field(default=6, ge=1, le=50)
    hnsw_ef_search: int = Field(default=100, ge=1, le=1000)
    keyword_match: Literal["any", "all"] = "any"
    query_instruction: bool = True
    reranker: Literal["none", "cross_encoder"] = "none"

    @model_validator(mode="after")
    def _ef_covers_candidates(self) -> SearchConfig:
        if self.hnsw_ef_search < self.vector_candidates:
            raise ValueError("hnsw_ef_search must be >= vector_candidates")
        return self


class GateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_similarity: float = Field(default=0.45, ge=0.0, le=1.0)
    min_supporting_chunks: int = Field(default=1, ge=1, le=10)
    # Conflicts are only judged among hits this close to the best similarity: two documents that
    # are both the best answer and disagree, not a weak neighbour.
    conflict_band: float = Field(default=0.08, ge=0.0, le=0.5)


class ContextConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_tokens: int = Field(default=2500, ge=200, le=32000)
    max_chunks: int = Field(default=6, ge=1, le=20)


class RetrievalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int
    chunking: ChunkingConfig = ChunkingConfig()
    search: SearchConfig = SearchConfig()
    gate: GateConfig = GateConfig()
    context: ContextConfig = ContextConfig()

    @property
    def fingerprint(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()[:12]


def load_retrieval_config(path: Path = RETRIEVAL_PATH) -> RetrievalConfig:
    return RetrievalConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def retrieval_config() -> RetrievalConfig:
    return load_retrieval_config()
