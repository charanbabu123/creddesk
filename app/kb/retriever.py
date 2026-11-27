"""Hybrid retrieval (plan D5): dense vectors (pgvector HNSW, cosine) + Postgres full-text, fused
with reciprocal rank fusion, optional reranker, access filtering inside SQL.

Access control is enforced in the database query, before ranking (CLAUDE.md rule 2; plan D5):
both the vector and the keyword candidates are restricted to
- the chosen index generation (the active serving one by default) and active chunks,
- documents with status `active` from approved, active sources (never eval fixtures when serving),
- the caller's allowed audiences and sensitivities (`AccessContext`, built server-side from the
  authenticated role, never from request text),
- documents in effect: `effective_date <= today` and `expires_at > now`.
The detail query re-applies the same filter, so a restricted chunk can't appear even if it were
somehow among the candidates. The LLM only ever sees what passes.

pgvector notes (README, read 2026-11-26): `<=>` is cosine distance; HNSW returns at most
`hnsw.ef_search` rows; filtered queries use `hnsw.iterative_scan = relaxed_order`, re-sorted in an
outer query. https://github.com/pgvector/pgvector/blob/master/README.md
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal

from sqlalchemy import Engine, insert, select, text

from app.db.models import KbIndexGeneration, KbQueryLog
from app.integrations.embeddings.base import Embedder
from app.integrations.llm.errors import LLMError
from app.kb.config import RetrievalConfig, retrieval_config
from app.kb.fusion import rrf
from app.kb.query import PreparedQuery, prepare_query
from app.kb.rerank import Reranker, build_reranker
from app.tracing.base import RunHandle, Tracer

log = logging.getLogger(__name__)

Role = Literal["public", "practitioner", "provider_admin", "agent", "admin", "eval"]
Mode = Literal["hybrid", "vector", "keyword"]
QuerySource = Literal["widget", "ticket", "eval", "replay", "mcp", "admin", "cli"]

_ROLE_AUDIENCES: dict[str, tuple[str, ...]] = {
    "public": ("external",),
    "practitioner": ("external",),
    "provider_admin": ("external",),
    "agent": ("external", "internal"),
    "admin": ("external", "internal"),
    "eval": ("external", "internal"),
}
_AUDIENCE_SENSITIVITY: dict[str, tuple[str, ...]] = {
    "external": ("public",),
    "internal": ("public", "internal"),
}


@dataclass(frozen=True)
class AccessContext:
    """Who is asking, decided by authenticated server-side code; never by the query text."""

    role: Role
    audiences: tuple[str, ...]
    sensitivities: tuple[str, ...]

    @classmethod
    def for_role(cls, role: Role, *, audience: str | None = None) -> AccessContext:
        allowed = _ROLE_AUDIENCES[role]
        if audience is not None:
            if audience not in allowed:
                raise PermissionError(f"role {role} may not read {audience} content")
            allowed = (audience,)
        sens = sorted({s for a in allowed for s in _AUDIENCE_SENSITIVITY[a]})
        return cls(role=role, audiences=allowed, sensitivities=tuple(sens))


@dataclass
class Hit:
    chunk_id: str
    document_id: str
    source_id: str
    source_type: str
    trust_level: str
    title: str
    ref: str
    heading_path: list[str]
    section_title: str | None
    context_header: str
    text: str
    audience: str
    doc_version: int
    updated_at: datetime | None
    effective_date: date | None
    tokens: int
    similarity: float | None = None
    vector_rank: int | None = None
    vector_score: float | None = None
    keyword_rank: int | None = None
    keyword_score: float | None = None
    rrf_score: float = 0.0
    rerank_score: float | None = None

    @property
    def is_url(self) -> bool:
        return self.ref.startswith(("http://", "https://"))

    def provenance(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "vector_rank": self.vector_rank,
            "vector_score": None if self.vector_score is None else round(self.vector_score, 4),
            "keyword_rank": self.keyword_rank,
            "keyword_score": None if self.keyword_score is None else round(self.keyword_score, 4),
            "rrf_score": round(self.rrf_score, 6),
            "similarity": None if self.similarity is None else round(self.similarity, 4),
        }


@dataclass
class RetrievalResult:
    query: PreparedQuery
    access: AccessContext
    mode: str
    hits: list[Hit]
    generation_id: int | None
    kb_version: int | None
    degraded: bool = False
    degraded_reason: str | None = None
    timings_ms: dict[str, int] = field(default_factory=dict)

    @property
    def top_similarity(self) -> float | None:
        values = [h.similarity for h in self.hits if h.similarity is not None]
        return max(values) if values else None


_FILTER = """
    c.generation_id = :gen
    AND c.active
    AND d.status = 'active'
    AND s.approval_status = 'approved'
    AND s.active
    AND (:fixtures OR s.source_type <> 'eval_fixture')
    AND c.audience = ANY(:aud)
    AND d.audience = ANY(:aud)
    AND c.sensitivity = ANY(:sens)
    AND (d.effective_date IS NULL OR d.effective_date <= :today)
    AND (d.expires_at IS NULL OR d.expires_at > :now)
"""
_FROM = """
    FROM kb_chunks c
    JOIN kb_documents d ON d.id = c.document_id
    JOIN kb_sources s ON s.id = d.source_id
"""


def _vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in vector) + "]"


class Retriever:
    def __init__(
        self,
        engine: Engine,
        embedder: Embedder | None,
        *,
        config: RetrievalConfig | None = None,
        generation_id: int | None = None,
        purpose: str = "serving",
        vector_enabled: bool = True,
        reranker: Reranker | None = None,
        log_queries: bool = True,
    ) -> None:
        self.engine = engine
        self.embedder = embedder
        self.config = config or retrieval_config()
        self._generation_id = generation_id
        self.purpose = purpose
        self.vector_enabled = vector_enabled and embedder is not None
        self.reranker = reranker or build_reranker(self.config.search.reranker)
        self.log_queries = log_queries

    def _generation(self) -> tuple[int | None, int | None]:
        with self.engine.connect() as conn:
            if self._generation_id is not None:
                row = conn.execute(
                    select(KbIndexGeneration.id, KbIndexGeneration.kb_version).where(
                        KbIndexGeneration.id == self._generation_id
                    )
                ).first()
            else:
                row = conn.execute(
                    select(KbIndexGeneration.id, KbIndexGeneration.kb_version).where(
                        KbIndexGeneration.purpose == self.purpose,
                        KbIndexGeneration.status == "active",
                    )
                ).first()
        return (row[0], row[1]) if row else (None, None)

    def _params(self, gen: int, access: AccessContext) -> dict[str, Any]:
        now = datetime.now(UTC)
        return {
            "gen": gen,
            "aud": list(access.audiences),
            "sens": list(access.sensitivities),
            "today": now.date(),
            "now": now,
            "fixtures": self.purpose == "eval_fixtures",
        }

    def search(
        self,
        query: str,
        access: AccessContext,
        *,
        mode: Mode | None = None,
        top_k: int | None = None,
        source: QuerySource = "cli",
        tracer: Tracer | None = None,
        run: RunHandle | None = None,
        prepared: PreparedQuery | None = None,
    ) -> RetrievalResult:
        cfg = self.config.search
        mode = mode or cfg.mode
        top_k = top_k or cfg.top_k
        started = time.perf_counter()
        pq = prepared or prepare_query(query)
        gen, kb_version = self._generation()
        result = RetrievalResult(pq, access, mode, [], gen, kb_version)
        if gen is None:
            result.degraded, result.degraded_reason = True, "no_active_generation"
            return result

        @contextmanager
        def span(name: str, **attrs: Any) -> Iterator[None]:
            t0 = time.perf_counter()
            ctx = tracer.span(run, name, "other", attrs) if tracer and run else nullcontext()
            with ctx:
                yield
            result.timings_ms[name] = int((time.perf_counter() - t0) * 1000)

        params = self._params(gen, access)
        qvec: list[float] | None = None
        want_vector = mode in ("hybrid", "vector")
        if want_vector and not self.vector_enabled:
            result.degraded, result.degraded_reason = True, "vector_disabled"
        elif want_vector and self.embedder is not None:
            try:
                with span("kb.embed_query"):
                    # Qwen3-Embedding queries get the instruction prefix unless the config turns
                    # it off for an A/B run; embed_documents embeds the text as-is.
                    qvec = (
                        self.embedder.embed_query(pq.text)
                        if cfg.query_instruction
                        else self.embedder.embed_documents([pq.text])[0]
                    )
            except (LLMError, ValueError) as exc:
                result.degraded = True
                result.degraded_reason = f"embedding_failed:{type(exc).__name__}"
                log.warning(
                    "query embedding failed; keyword-only", extra={"error": type(exc).__name__}
                )
        lists: dict[str, list[tuple[str, float]]] = {}
        with self.engine.begin() as conn:
            if qvec is not None:
                # SET can't take bind parameters; ef is a validated int from config (1..1000).
                ef = int(cfg.hnsw_ef_search)
                conn.execute(text(f"SET LOCAL hnsw.ef_search = {ef}"))
                conn.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
                with span("kb.vector", candidates=cfg.vector_candidates):
                    # Only constant SQL fragments (_FROM, _FILTER) are interpolated; every
                    # value is a bound parameter.
                    rows = conn.execute(
                        text(
                            f"""
                            WITH r AS MATERIALIZED (
                                SELECT c.id, c.embedding <=> CAST(:q AS vector) AS distance
                                {_FROM}
                                WHERE {_FILTER} AND c.embedding IS NOT NULL
                                ORDER BY distance
                                LIMIT :n
                            )
                            SELECT id, distance FROM r ORDER BY distance + 0
                            """
                        ),
                        {**params, "q": _vector_literal(qvec), "n": cfg.vector_candidates},
                    ).all()
                lists["vector"] = [(r[0], 1.0 - float(r[1])) for r in rows]
            if mode in ("hybrid", "keyword") or qvec is None:
                with span("kb.keyword", candidates=cfg.keyword_candidates):
                    lists["keyword"] = self._keyword(conn, pq, params, cfg.keyword_candidates)
            fused = rrf(
                {k: v for k, v in lists.items() if mode != "vector" or k == "vector"}, k=cfg.rrf_k
            )
            pool = fused[: max(top_k * 3, top_k)]
            details = self._details(conn, [f.chunk_id for f in pool], params, qvec)
        hits: list[Hit] = []
        for f in pool:
            hit = details.get(f.chunk_id)
            if hit is None:
                continue  # filtered out by the detail query (defense in depth)
            hit.rrf_score = f.rrf_score
            hit.vector_rank, hit.keyword_rank = f.ranks.get("vector"), f.ranks.get("keyword")
            hit.vector_score, hit.keyword_score = f.scores.get("vector"), f.scores.get("keyword")
            hits.append(hit)
        if self.reranker.name != "none" and hits:
            with span("kb.rerank", reranker=self.reranker.name):
                scores = self.reranker.rerank(pq.text, [h.text for h in hits])
            for hit, score in zip(hits, scores, strict=True):
                hit.rerank_score = score
            hits.sort(key=lambda h: -(h.rerank_score or 0.0))
        result.hits = hits[:top_k]
        result.timings_ms["total"] = int((time.perf_counter() - started) * 1000)
        if self.log_queries:
            self._log(result, source, run)
        return result

    def _keyword(
        self, conn: Any, pq: PreparedQuery, params: dict[str, Any], n: int
    ) -> list[tuple[str, float]]:
        if self.config.search.keyword_match == "all":
            tsq = "websearch_to_tsquery('english', :kq)"
        else:  # any term matches; ts_rank_cd ranks chunks matching more terms, closer, higher
            tsq = "replace(plainto_tsquery('english', :kq)::text, '&', '|')::tsquery"
        idents = " ".join(pq.keyword_identifiers)
        if idents:
            tsq = f"({tsq} || replace(plainto_tsquery('simple', :idents)::text, '&', '|')::tsquery)"
        sql = f"""
            WITH qq AS (SELECT {tsq} AS q)
            SELECT c.id, ts_rank_cd(c.tsv, qq.q) AS rank
            {_FROM}
            CROSS JOIN qq
            WHERE {_FILTER} AND numnode(qq.q) > 0 AND c.tsv @@ qq.q
            ORDER BY rank DESC, c.id
            LIMIT :n
        """
        rows = conn.execute(text(sql), {**params, "kq": pq.text, "idents": idents, "n": n}).all()
        return [(r[0], float(r[1])) for r in rows]

    def _details(
        self, conn: Any, ids: list[str], params: dict[str, Any], qvec: list[float] | None
    ) -> dict[str, Hit]:
        if not ids:
            return {}
        sim = "1 - (c.embedding <=> CAST(:q AS vector))" if qvec is not None else "NULL"
        rows = conn.execute(
            text(
                f"""
                SELECT c.id, c.document_id, s.id AS source_id, s.source_type, s.trust_level,
                       d.title, d.canonical_ref, c.heading_path, c.section_title,
                       c.context_header, c.text, c.audience, d.version, d.source_updated_at,
                       d.effective_date, c.tokens, {sim} AS similarity
                {_FROM}
                WHERE c.id = ANY(:ids) AND {_FILTER}
                """
            ),
            {**params, "ids": ids, **({"q": _vector_literal(qvec)} if qvec is not None else {})},
        ).all()
        out: dict[str, Hit] = {}
        for r in rows:
            out[r.id] = Hit(
                chunk_id=r.id,
                document_id=str(r.document_id),
                source_id=r.source_id,
                source_type=r.source_type,
                trust_level=r.trust_level,
                title=r.title,
                ref=r.canonical_ref,
                heading_path=list(r.heading_path),
                section_title=r.section_title,
                context_header=r.context_header,
                text=r.text,
                audience=r.audience,
                doc_version=r.version,
                updated_at=r.source_updated_at,
                effective_date=r.effective_date,
                tokens=r.tokens,
                similarity=None if r.similarity is None else float(r.similarity),
            )
        return out

    def _log(self, result: RetrievalResult, source: QuerySource, run: RunHandle | None) -> None:
        try:
            with self.engine.begin() as conn:
                conn.execute(
                    insert(KbQueryLog).values(
                        source=source,
                        role=result.access.role,
                        audience=list(result.access.audiences),
                        query_redacted=result.query.text,
                        query_hash=result.query.query_hash,
                        generation_id=result.generation_id,
                        mode=result.mode,
                        top_chunk_ids=[h.chunk_id for h in result.hits],
                        top_similarity=result.top_similarity,
                        degraded=result.degraded,
                        latency_ms=result.timings_ms.get("total", 0),
                        run_id=run.id if run else None,
                    )
                )
        except Exception:
            log.exception("failed to write kb_query_log")


def log_gate_outcome(engine: Engine, query_hash: str, outcome: str) -> None:
    """Attach the relevance-gate outcome to the latest log row for this query."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE kb_query_log SET gate_outcome = :o WHERE id = ("
                "SELECT id FROM kb_query_log WHERE query_hash = :h ORDER BY id DESC LIMIT 1)"
            ),
            {"o": outcome, "h": query_hash},
        )


def new_run_id() -> uuid.UUID:
    return uuid.uuid4()
