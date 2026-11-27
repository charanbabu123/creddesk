"""Loads config/cache.yaml (SPEC §15)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

CACHE_CONFIG = Path(__file__).resolve().parents[2] / "config" / "cache.yaml"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExactConfig(_Strict):
    enabled: bool = True
    roles: tuple[str, ...] = ("triage", "judge")
    ttl_hours: int = Field(default=168, ge=1)


class SemanticConfig(_Strict):
    enabled: bool = True
    intents: tuple[str, ...] = ("portal_access", "admin_vs_practitioner", "caqh", "document_upload")
    threshold: float = Field(default=0.92, gt=0, le=1)
    ttl_hours: int = Field(default=72, ge=1)
    max_entries_per_partition: int = Field(default=500, ge=1)


class CacheConfig(_Strict):
    version: int
    exact: ExactConfig = ExactConfig()
    semantic: SemanticConfig = SemanticConfig()


@lru_cache(maxsize=1)
def cache_config(path: Path = CACHE_CONFIG) -> CacheConfig:
    return CacheConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
