"""Exact and semantic caches on Postgres (SPEC §15)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, func, select, update

from app.cache.config import ExactConfig, SemanticConfig
from app.cache.exact import ExactCache
from app.cache.semantic import KIND, SemanticAnswerCache
from app.db.models import CacheEntry, MetricEvent
from app.integrations.embeddings.base import EmbeddingConfig
from app.kb.answer import RagResponse, _from_cache


class VecEmbedder:
    """Hand-built vectors so paraphrase similarity is controlled."""

    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self.vectors = vectors

    @property
    def dim(self) -> int:
        return 4

    @property
    def config(self) -> EmbeddingConfig:
        return EmbeddingConfig("fake", "vec", "test", 4)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed_query(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        v = self.vectors[text]
        n = math.sqrt(sum(x * x for x in v))
        return [x / n for x in v]


Q1 = "How do I reset my portal password?"
Q1_PARAPHRASE = "I forgot my password for the portal, how can I reset it?"
Q_OTHER = "What file formats can I upload?"
VECTORS = {
    Q1: [1.0, 0.0, 0.0, 0.0],
    Q1_PARAPHRASE: [0.97, 0.2, 0.0, 0.0],  # cosine ~0.98
    Q_OTHER: [0.0, 1.0, 0.0, 0.0],
}
CITATION = {
    "id": "kb:abc123", "title": "Portal access", "ref": "kb_authored/portal_access.md",
    "section": "Reset", "version": 1, "updated": "2026-11-26", "audience": "external",
    "source_id": "authored", "trust_level": "synthetic",
}  # fmt: skip
SENTENCES = [
    {"text": "Use the Forgot password link on the sign-in page.", "citations": ["kb:abc123"]}
]


def semantic(engine: Engine) -> SemanticAnswerCache:
    return SemanticAnswerCache(engine, VecEmbedder(VECTORS), SemanticConfig())


def store(cache: SemanticAnswerCache, **over: object) -> bool:
    kwargs: dict[str, object] = {
        "intent": "portal_access", "audiences": ("external",), "kb_version": 2,
        "text": "Use the Forgot password link on the sign-in page.", "sentences": SENTENCES,
        "citations": [CITATION], "coverage": 1.0,
    }  # fmt: skip
    kwargs.update(over)
    return cache.store(Q1, **kwargs)  # type: ignore[arg-type]


def test_paraphrase_hits_and_unrelated_misses(engine: Engine) -> None:
    cache = semantic(engine)
    assert store(cache)
    hit = cache.lookup(Q1_PARAPHRASE, intent="portal_access", audiences=("external",), kb_version=2)
    assert hit is not None
    assert hit.similarity > 0.92
    assert (
        cache.lookup(Q_OTHER, intent="portal_access", audiences=("external",), kb_version=2) is None
    )


def test_status_intents_are_never_cached(engine: Engine) -> None:
    cache = semantic(engine)
    assert not store(cache, intent="app_status")
    assert cache.lookup(Q1, intent="app_status", audiences=("external",), kb_version=2) is None
    assert cache.lookup(Q1, intent="missing_info", audiences=("external",), kb_version=2) is None


def test_internal_answers_never_reach_external_requesters(engine: Engine) -> None:
    cache = semantic(engine)
    assert store(cache, audiences=("external", "internal"))
    assert cache.lookup(Q1, intent="portal_access", audiences=("external",), kb_version=2) is None
    assert (
        cache.lookup(Q1, intent="portal_access", audiences=("internal", "external"), kb_version=2)
        is not None
    )


def test_new_kb_version_invalidates_and_purge_deletes(engine: Engine) -> None:
    cache = semantic(engine)
    assert store(cache)
    assert cache.lookup(Q1, intent="portal_access", audiences=("external",), kb_version=3) is None
    assert cache.purge_stale(3) == 1
    with engine.connect() as conn:
        left = conn.execute(select(func.count()).select_from(CacheEntry)).scalar_one()
    assert left == 0


def test_personal_answers_and_data_citations_are_refused(engine: Engine) -> None:
    cache = semantic(engine)
    assert not store(cache, text="Your application APP-123456 is in verification.")
    assert not store(cache, citations=[{**CITATION, "id": "data:application.status"}])
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(CacheEntry)).scalar_one() == 0
        refused = conn.execute(
            select(func.count())
            .select_from(MetricEvent)
            .where(MetricEvent.name == f"cache.{KIND}.refused")
        ).scalar_one()
    assert refused == 2


def test_cached_answer_rebuilds_a_rag_response(engine: Engine) -> None:
    cache = semantic(engine)
    store(cache)
    hit = cache.lookup(Q1, intent="portal_access", audiences=("external",), kb_version=2)
    assert hit is not None
    response = RagResponse(status="error", text="")
    _from_cache(response, hit)
    assert response.status == "answered"
    assert response.citations[0].id == "kb:abc123"
    assert response.confidence == 1.0
    assert "[1]" in response.render()


def test_exact_cache_roundtrip_expiry_and_pii_refusal(engine: Engine) -> None:
    cache = ExactCache(engine, ExactConfig())
    assert cache.get("llm:k") is None
    assert cache.put("llm:k", {"value": {"intent": "caqh"}}, tokens=42)
    hit = cache.get("llm:k")
    assert hit is not None
    assert hit["value"] == {"intent": "caqh"}
    assert not cache.put("llm:p", {"value": {"note": "DOB 03/14/1979"}}, tokens=1)
    with engine.begin() as conn:
        conn.execute(update(CacheEntry).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    assert cache.get("llm:k") is None
    with engine.connect() as conn:
        names = dict(
            conn.execute(
                select(MetricEvent.name, func.sum(MetricEvent.value)).group_by(MetricEvent.name)
            ).all()
        )
    assert names["cache.llm_exact.hit"] == 1
    assert names["cache.llm_exact.miss"] == 2
    assert names["cache.llm_exact.tokens_saved"] == 42
    assert not cache.accepts("generator")
    assert cache.accepts("triage")
