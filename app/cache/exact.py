"""Exact LLM cache (SPEC §15): Postgres `cache_entries` rows of kind `llm_exact`.

Key = sha256 over provider, model, prompt id@version + prompt hash, the output schema's hash
(the schema version of what is parsed), the redacted messages and the decoding params. Only the
temperature-0 roles in config/cache.yaml (triage, judge) are cached, never the generator. Nothing
PII-shaped is stored: inputs reach the LLM redacted, and a value that still holds PII is refused.
Hits and misses go to `metric_events` (`cache.llm_exact.hit|miss`, `cache.llm_exact.tokens_saved`).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import Engine, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.cache.config import ExactConfig, cache_config
from app.cache.keys import exact_key
from app.db.models import CacheEntry
from app.guardrails.redaction import find_pii
from app.metrics.events import emit_metric

log = logging.getLogger(__name__)

KIND = "llm_exact"
__all__ = ["KIND", "ExactCache", "ExactCacheProtocol", "MemoryExactCache", "exact_key"]


def _has_pii(value: Any) -> bool:
    blob = json.dumps(value, ensure_ascii=False, default=str)
    return bool(find_pii(blob))


class ExactCacheProtocol(Protocol):
    def accepts(self, role: str) -> bool: ...

    def get(self, key: str) -> dict[str, Any] | None: ...

    def put(self, key: str, value: dict[str, Any], *, tokens: int) -> bool: ...


class ExactCache:
    def __init__(self, engine: Engine, config: ExactConfig | None = None) -> None:
        self.engine = engine
        self.config = config or cache_config().exact

    def accepts(self, role: str) -> bool:
        return self.config.enabled and role in self.config.roles

    def get(self, key: str) -> dict[str, Any] | None:
        now = datetime.now(UTC)
        with self.engine.begin() as conn:
            row = conn.execute(
                select(CacheEntry.value, CacheEntry.expires_at).where(
                    CacheEntry.key == key, CacheEntry.kind == KIND
                )
            ).first()
            if row is None or (row[1] is not None and row[1] <= now):
                hit = None
            else:
                conn.execute(
                    update(CacheEntry).where(CacheEntry.key == key).values(hits=CacheEntry.hits + 1)
                )
                hit = dict(row[0])
        self._metric("hit" if hit else "miss")
        if hit:
            self._metric("tokens_saved", float(hit.get("tokens", 0)))
        return hit

    def put(self, key: str, value: dict[str, Any], *, tokens: int) -> bool:
        if _has_pii(value):
            log.warning("exact cache refused a value holding PII-shaped text")
            return False
        expires = datetime.now(UTC) + timedelta(hours=self.config.ttl_hours)
        stmt = pg_insert(CacheEntry).values(
            key=key, kind=KIND, value={**value, "tokens": tokens}, expires_at=expires
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[CacheEntry.key],
            set_={"value": stmt.excluded.value, "expires_at": stmt.excluded.expires_at},
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)
        return True

    def _metric(self, what: str, value: float = 1.0) -> None:
        try:
            emit_metric(self.engine, f"cache.{KIND}.{what}", value)
        except Exception:
            log.warning("could not record a cache metric")


class MemoryExactCache:
    """In-process cache with the same contract (tests and DB-less runs)."""

    def __init__(self, roles: tuple[str, ...] = ("triage", "judge")) -> None:
        self.roles = roles
        self.entries: dict[str, dict[str, Any]] = {}
        self.hits = 0
        self.misses = 0

    def accepts(self, role: str) -> bool:
        return role in self.roles

    def get(self, key: str) -> dict[str, Any] | None:
        hit = self.entries.get(key)
        if hit is None:
            self.misses += 1
        else:
            self.hits += 1
        return hit

    def put(self, key: str, value: dict[str, Any], *, tokens: int) -> bool:
        if _has_pii(value):
            return False
        self.entries[key] = {**value, "tokens": tokens}
        return True
