"""KB consistency check (plan D1): settings, `config/embeddings.yaml`, the `kb_chunks.embedding`
column type and the active serving generation must all agree before vector search runs.

On any mismatch, `vector_enabled` is False: the retriever serves keyword-only results, flagged as
degraded, and an alert says why. Nothing is silently re-dimensioned or mixed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import Engine, select, text

from app.core.settings import Settings
from app.db.models import KB_EMBEDDING_DIM, KbIndexGeneration
from app.integrations.embeddings.config import (
    EmbeddingConfigError,
    check_settings,
    load_embedding_file,
)


@dataclass
class KbHealth:
    vector_enabled: bool
    problems: list[str] = field(default_factory=list)
    generation: str | None = None
    generation_id: int | None = None
    kb_version: int | None = None
    column_dim: int | None = None


def column_dimension(engine: Engine) -> int | None:
    """`vector(n)` stores n in atttypmod."""
    with engine.connect() as conn:
        value = conn.execute(
            text(
                "SELECT atttypmod FROM pg_attribute "
                "WHERE attrelid = 'kb_chunks'::regclass AND attname = 'embedding'"
            )
        ).scalar()
    return int(value) if value is not None else None


def check_kb_health(engine: Engine, settings: Settings) -> KbHealth:
    problems: list[str] = []
    config = None
    if settings.embeddings_provider == "bifrost":
        try:
            config = check_settings(settings, load_embedding_file())
        except EmbeddingConfigError as exc:
            problems.append(str(exc))
    elif settings.embeddings_provider == "fastembed":
        # The local fallback must match the serving generation too: a 384-dim model can't query
        # the 1024-dim gateway index (vectors from different configs never mix, ADR-007).
        from app.integrations.embeddings.base import FastEmbedEmbedder

        config = FastEmbedEmbedder().config
        if config.dim != KB_EMBEDDING_DIM:
            problems.append(
                f"EMBEDDINGS_PROVIDER=fastembed produces {config.dim}-dim vectors; the KB index "
                f"is vector({KB_EMBEDDING_DIM}). Set EMBEDDINGS_PROVIDER=bifrost (ADR-007)."
            )
    if settings.embedding_dimension != KB_EMBEDDING_DIM:
        problems.append(
            f"EMBEDDING_DIMENSION={settings.embedding_dimension} but the KB column is "
            f"vector({KB_EMBEDDING_DIM})"
        )
    dim = column_dimension(engine)
    if dim != KB_EMBEDDING_DIM:
        problems.append(f"kb_chunks.embedding is vector({dim}), expected {KB_EMBEDDING_DIM}")
    with engine.connect() as conn:
        gen = conn.execute(
            select(KbIndexGeneration).where(
                KbIndexGeneration.purpose == "serving", KbIndexGeneration.status == "active"
            )
        ).first()
    health = KbHealth(vector_enabled=False, column_dim=dim)
    if gen is None:
        problems.append("no active serving index generation: run `python -m app.kb.index`")
    else:
        health.generation, health.generation_id = gen.name, gen.id
        health.kb_version = gen.kb_version
        if config is not None and (
            gen.embedding_model != config.model
            or gen.embedding_revision != config.revision
            or gen.embedding_dim != config.dim
        ):
            problems.append(
                f"active generation {gen.name} was embedded with {gen.embedding_model}@"
                f"{gen.embedding_revision}/{gen.embedding_dim}, but the configured model is "
                f"{config.key}: rebuild with `python -m app.kb.index --full --activate`"
            )
    health.problems = problems
    health.vector_enabled = not problems
    return health
