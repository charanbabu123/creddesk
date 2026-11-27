"""Semantic answer cache (SPEC §15): Postgres `cache_entries` rows of kind `semantic_answer`.

- Only general how-to intents (config/cache.yaml: portal_access, admin_vs_practitioner, caqh,
  document_upload). Status, account and verified-data answers are never cached or served.
- Partitioned by intent, audience and kb_version: an entry is served only to the same audience
  (an internal answer can never reach an external requester) and only while the KB version it was
  built from is still the active one (stale knowledge is invalidated by construction, and
  `purge_stale` deletes it).
- A hit needs cosine similarity >= threshold (start 0.92, tuned on dev paraphrase pairs).
- Refuses PII-shaped questions or answers, data citations and application ids.
Metrics: `cache.semantic_answer.hit|miss|store|refused` in `metric_events`.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.cache.config import SemanticConfig, cache_config
from app.db.models import CacheEntry
from app.guardrails.redaction import find_pii
from app.integrations.embeddings.base import Embedder
from app.metrics.events import emit_metric

log = logging.getLogger(__name__)

KIND = "semantic_answer"
_APP_ID = re.compile(r"\bAPP-\d{3,9}\b")
_NPI = re.compile(r"(?<!\d)\d{10}(?!\d)")


@dataclass
class CachedAnswer:
    key: str
    text: str
    sentences: list[dict[str, Any]]
    citations: list[dict[str, Any]]
    coverage: float
    similarity: float
    kb_version: str


def audience_key(audiences: Sequence[str]) -> str:
    return "+".join(sorted(audiences))


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _norm_question(question: str) -> str:
    return " ".join(question.lower().split())


class SemanticAnswerCache:
    def __init__(
        self, engine: Engine, embedder: Embedder, config: SemanticConfig | None = None
    ) -> None:
        self.engine = engine
        self.embedder = embedder
        self.config = config or cache_config().semantic

    def eligible(self, intent: str | None) -> bool:
        return self.config.enabled and intent is not None and intent in self.config.intents

    @staticmethod
    def safe_text(*texts: str) -> bool:
        """No PII, no application ids or NPIs: answers that carry them are personal data."""
        for text in texts:
            if find_pii(text) or _APP_ID.search(text) or _NPI.search(text):
                return False
        return True

    def lookup(
        self, question: str, *, intent: str | None, audiences: Sequence[str], kb_version: Any
    ) -> CachedAnswer | None:
        if not self.eligible(intent) or kb_version is None or not self.safe_text(question):
            return None
        vector = self.embedder.embed_query(question)
        aud = audience_key(audiences)
        now = datetime.now(UTC)
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(CacheEntry.key, CacheEntry.value).where(
                    CacheEntry.kind == KIND,
                    CacheEntry.kb_version == str(kb_version),
                    CacheEntry.value["intent"].astext == str(intent),
                    CacheEntry.value["audience"].astext == aud,
                    (CacheEntry.expires_at.is_(None)) | (CacheEntry.expires_at > now),
                )
            ).all()
        best: tuple[float, str, dict[str, Any]] | None = None
        for key, value in rows:
            sim = _cosine(vector, value.get("embedding") or [])
            if best is None or sim > best[0]:
                best = (sim, key, value)
        if best is None or best[0] < self.config.threshold:
            self._metric("miss", intent)
            return None
        sim, key, value = best
        with self.engine.begin() as conn:
            conn.execute(
                update(CacheEntry).where(CacheEntry.key == key).values(hits=CacheEntry.hits + 1)
            )
        self._metric("hit", intent)
        return CachedAnswer(
            key=key,
            text=str(value["text"]),
            sentences=list(value.get("sentences") or []),
            citations=list(value.get("citations") or []),
            coverage=float(value.get("coverage", 0.0)),
            similarity=round(sim, 4),
            kb_version=str(kb_version),
        )

    def store(
        self,
        question: str,
        *,
        intent: str | None,
        audiences: Sequence[str],
        kb_version: Any,
        text: str,
        sentences: list[dict[str, Any]],
        citations: list[dict[str, Any]],
        coverage: float,
    ) -> bool:
        if not self.eligible(intent) or kb_version is None:
            return False
        if any(str(c.get("id", "")).startswith("data:") for c in citations):
            self._metric("refused", intent)
            return False
        if not self.safe_text(question, text):
            self._metric("refused", intent)
            return False
        aud = audience_key(audiences)
        digest = hashlib.sha256(
            f"{intent}|{aud}|{kb_version}|{_norm_question(question)}".encode()
        ).hexdigest()
        key = f"sem:{digest}"
        value = {
            "intent": intent,
            "audience": aud,
            "embedding": self.embedder.embed_query(question),
            "text": text,
            "sentences": sentences,
            "citations": citations,
            "coverage": coverage,
        }
        expires = datetime.now(UTC) + timedelta(hours=self.config.ttl_hours)
        stmt = pg_insert(CacheEntry).values(
            key=key, kind=KIND, value=value, kb_version=str(kb_version), expires_at=expires
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[CacheEntry.key],
            set_={"value": stmt.excluded.value, "expires_at": stmt.excluded.expires_at},
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)
            self._trim(conn, str(intent), aud, str(kb_version))
        self._metric("store", intent)
        return True

    def purge_stale(self, current_kb_version: Any) -> int:
        """Delete entries built from any KB version other than the current one, and expired ones."""
        now = datetime.now(UTC)
        with self.engine.begin() as conn:
            result = conn.execute(
                delete(CacheEntry).where(
                    CacheEntry.kind == KIND,
                    (CacheEntry.kb_version != str(current_kb_version))
                    | (CacheEntry.expires_at <= now),
                )
            )
        return int(result.rowcount or 0)

    def _trim(self, conn: Any, intent: str, aud: str, kb_version: str) -> None:
        limit = self.config.max_entries_per_partition
        part = (
            CacheEntry.kind == KIND,
            CacheEntry.kb_version == kb_version,
            CacheEntry.value["intent"].astext == intent,
            CacheEntry.value["audience"].astext == aud,
        )
        count = conn.execute(select(func.count()).select_from(CacheEntry).where(*part)).scalar_one()
        if count <= limit:
            return
        oldest = (
            select(CacheEntry.key).where(*part).order_by(CacheEntry.created_at).limit(count - limit)
        )
        conn.execute(delete(CacheEntry).where(CacheEntry.key.in_(oldest)))

    def _metric(self, what: str, intent: str | None) -> None:
        try:
            emit_metric(self.engine, f"cache.{KIND}.{what}", 1.0, {"intent": intent})
        except Exception:
            log.warning("could not record a cache metric")
