"""Incremental, generation-based indexing (plan D2, D7; ADR-008).

An *index generation* pins one embedding config (provider, model, revision, dimension) and one
chunking config. Retrieval reads only the active generation of its purpose, so vectors from
different models or chunkers never mix.

Incremental run (the default) over the active serving generation:
1. Chunk every active document from servable sources (cheap and deterministic).
2. Compare with the generation's chunks by id = sha256(generation, document, index, text hash):
   identical -> unchanged, 0 embeddings; otherwise the document is (re)written.
3. Missing vectors come from `kb_embedding_cache` first, then the embedder in groups, each group
   cached as soon as it returns, so an interrupted run resumes without paying twice.
4. Each changed document is written in **one transaction** (old chunks out, new chunks in), so
   retrieval never sees a half-updated document.
5. Documents that left the candidate set (removed, superseded, quarantined, source retired) have
   their chunks deactivated. Any change bumps the generation's `kb_version`.
`--full` builds a new generation in shadow and activates it in one transaction (`--activate`);
`--dry-run` plans the same work with no writes and no embedding calls.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import Engine, delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.db.models import (
    KB_EMBEDDING_DIM,
    KbChunk,
    KbDocument,
    KbEmbeddingCache,
    KbIndexGeneration,
    KbIndexRun,
    KbSource,
)
from app.db.session import session_scope
from app.integrations.embeddings.base import Embedder, EmbeddingCancelled, EmbeddingConfig
from app.kb.chunker import Chunk, ChunkParams, chunk_document, estimate_tokens

log = logging.getLogger(__name__)

Purpose = Literal["serving", "experiment", "eval_fixtures"]
Mode = Literal["dry_run", "incremental", "full", "retry_failed"]
EMBED_GROUP = 32


class IndexConfigMismatch(RuntimeError):
    """The active generation was built with a different embedding or chunking config."""


def chunk_id(generation_id: int, document_id: uuid.UUID, chunk: Chunk) -> str:
    raw = f"{generation_id}|{document_id}|{chunk.index}|{chunk.text_hash}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def cache_key(config: EmbeddingConfig, text: str) -> str:
    return hashlib.sha256(f"{config.key}\n{text}".encode()).hexdigest()


@dataclass
class IndexReport:
    run_id: str
    mode: str
    purpose: str
    generation: str | None = None
    generation_id: int | None = None
    kb_version: int | None = None
    status: str = "running"
    docs_seen: int = 0
    docs_unchanged: int = 0
    docs_written: int = 0
    docs_deactivated: int = 0
    chunks_written: int = 0
    chunks_to_embed: int = 0
    chunks_embedded: int = 0
    cache_hits: int = 0
    estimated_tokens: int = 0
    activated: bool = False
    failed: list[str] = field(default_factory=list)
    error: str | None = None

    def counts(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("run_id", "mode", "purpose", "generation", "status", "error", "failed"):
            data.pop(key)
        return data


@dataclass
class _DocPlan:
    document_id: uuid.UUID
    ref: str
    audience: str
    sensitivity: str
    chunks: list[Chunk]
    ids: list[str]
    unchanged: bool


def _candidate_documents(session: Session, purpose: Purpose) -> list[KbDocument]:
    query = (
        select(KbDocument)
        .join(KbSource, KbSource.id == KbDocument.source_id)
        .where(
            KbDocument.status == "active",
            KbSource.approval_status == "approved",
            KbSource.active.is_(True),
        )
        .order_by(KbDocument.source_id, KbDocument.canonical_ref)
    )
    if purpose == "eval_fixtures":
        query = query.where(KbSource.source_type == "eval_fixture")
    else:
        query = query.where(KbSource.source_type != "eval_fixture")
    return list(session.scalars(query))


class Indexer:
    def __init__(
        self,
        engine: Engine,
        embedder: Embedder,
        params: ChunkParams,
        *,
        purpose: Purpose = "serving",
        cancel: threading.Event | None = None,
    ) -> None:
        if embedder.dim != KB_EMBEDDING_DIM:
            raise IndexConfigMismatch(
                f"embedder returns {embedder.dim} dims; the KB column is {KB_EMBEDDING_DIM}"
            )
        self.engine = engine
        self.embedder = embedder
        self.config = embedder.config
        self.params = params
        self.purpose = purpose
        self.cancel = cancel or threading.Event()

    # ------------------------------------------------------------------ generations

    def _matches(self, gen: KbIndexGeneration) -> bool:
        return (
            gen.embedding_provider == self.config.provider
            and gen.embedding_model == self.config.model
            and gen.embedding_revision == self.config.revision
            and gen.embedding_dim == self.config.dim
            and gen.chunking_version == self.params.version
        )

    def _new_generation(self, session: Session, name: str, status: str) -> KbIndexGeneration:
        gen = KbIndexGeneration(
            name=name,
            purpose=self.purpose,
            status=status,
            embedding_provider=self.config.provider,
            embedding_model=self.config.model,
            embedding_revision=self.config.revision,
            embedding_dim=self.config.dim,
            chunking_version=self.params.version,
            chunk_params=self.params.as_dict(),
            kb_version=0,
            activated_at=datetime.now(UTC) if status == "active" else None,
        )
        session.add(gen)
        session.flush()
        return gen

    def _generation(self, session: Session, mode: Mode, name: str | None) -> KbIndexGeneration:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        if self.purpose == "experiment":
            gen_name = name or f"exp-{self.params.version}-{self.config.revision}"
            existing = session.scalar(
                select(KbIndexGeneration).where(KbIndexGeneration.name == gen_name)
            )
            if existing is not None:
                if not self._matches(existing):
                    raise IndexConfigMismatch(f"generation {gen_name} has a different config")
                return existing
            if mode == "dry_run":
                return KbIndexGeneration(id=0, name=gen_name, kb_version=0)
            return self._new_generation(session, gen_name, "building")
        active = session.scalar(
            select(KbIndexGeneration).where(
                KbIndexGeneration.purpose == self.purpose, KbIndexGeneration.status == "active"
            )
        )
        if mode == "full" or (active is None and mode != "dry_run"):
            first = active is None
            gen_name = (
                name or f"{self.purpose}-{self.params.version}-{stamp}-{uuid.uuid4().hex[:6]}"
            )
            # The very first generation is served right away; a rebuild waits for --activate.
            return self._new_generation(session, gen_name, "active" if first else "building")
        if active is None:  # dry run before anything exists: plan against an empty generation
            return KbIndexGeneration(id=0, name="(new)", kb_version=0)
        if not self._matches(active):
            raise IndexConfigMismatch(
                f"active {self.purpose} generation {active.name} uses "
                f"{active.embedding_model}@{active.embedding_revision}/{active.chunking_version}; "
                f"this run uses {self.config.key}/{self.params.version}. "
                "Build a new generation with --full, evaluate it, then --activate."
            )
        return active

    # ------------------------------------------------------------------ run

    def run(
        self, mode: Mode = "incremental", *, name: str | None = None, activate: bool = False
    ) -> IndexReport:
        report = IndexReport(run_id=str(uuid.uuid4()), mode=mode, purpose=self.purpose)
        dry = mode == "dry_run"
        with session_scope(self.engine) as session:
            gen = self._generation(session, mode, name)
            report.generation, report.generation_id = gen.name, gen.id or None
            plans = self._plan(session, gen.id or 0)
            if not dry:
                session.add(
                    KbIndexRun(
                        id=uuid.UUID(report.run_id),
                        generation_id=gen.id,
                        mode=mode,
                        status="running",
                        source_id=None,
                    )
                )
        report.docs_seen = len(plans)
        report.docs_unchanged = sum(p.unchanged for p in plans)
        todo = [p for p in plans if not p.unchanged]
        texts = list(dict.fromkeys(c.embed_text for p in todo for c in p.chunks))
        vectors, missing = self._cached(texts)
        report.cache_hits = len(texts) - len(missing)
        report.chunks_to_embed = len(missing)
        report.estimated_tokens = sum(estimate_tokens(t) for t in missing)
        if dry:
            report.status = "planned"
            report.kb_version = gen.kb_version
            return report
        try:
            report.chunks_embedded = self._embed(missing, vectors)
            changed = self._write(gen.id, todo, vectors, report)
            changed += self._deactivate(gen.id, {p.document_id for p in plans}, report)
            with session_scope(self.engine) as session:
                row = session.get(KbIndexGeneration, gen.id)
                if row is None:
                    raise RuntimeError(f"generation {gen.id} disappeared during indexing")
                if changed:
                    row.kb_version += 1
                report.kb_version = row.kb_version
                if activate and row.status != "active":
                    self._activate(session, row)
                    report.activated = True
            report.status = "ok" if not report.failed else "failed"
        except EmbeddingCancelled as exc:
            report.status, report.error = "cancelled", str(exc)
        except Exception as exc:
            report.status, report.error = "failed", f"{type(exc).__name__}: {exc}"[:500]
            raise
        finally:
            with session_scope(self.engine) as session:
                run = session.get(KbIndexRun, uuid.UUID(report.run_id))
                if run is not None:
                    run.status = report.status if report.status != "planned" else "ok"
                    run.counts = report.counts()
                    run.tokens = report.estimated_tokens
                    run.error = report.error
                    run.finished_at = datetime.now(UTC)
        return report

    def _plan(self, session: Session, generation_id: int) -> list[_DocPlan]:
        existing: dict[uuid.UUID, set[str]] = {}
        if generation_id:
            rows = session.execute(
                select(KbChunk.document_id, KbChunk.id).where(
                    KbChunk.generation_id == generation_id,
                    KbChunk.active.is_(True),
                    KbChunk.embedding.is_not(None),
                )
            )
            for doc_id, cid in rows:
                existing.setdefault(doc_id, set()).add(cid)
        plans: list[_DocPlan] = []
        for doc in _candidate_documents(session, self.purpose):
            chunks = chunk_document(doc.title, doc.normalized_md or "", self.params)
            ids = [chunk_id(generation_id, doc.id, c) for c in chunks]
            unchanged = bool(generation_id) and existing.get(doc.id) == set(ids)
            plans.append(
                _DocPlan(
                    doc.id, doc.canonical_ref, doc.audience, doc.sensitivity, chunks, ids, unchanged
                )
            )
        return plans

    def _cached(self, texts: Sequence[str]) -> tuple[dict[str, list[float]], list[str]]:
        if not texts:
            return {}, []
        keys = {cache_key(self.config, t): t for t in texts}
        found: dict[str, list[float]] = {}
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(KbEmbeddingCache.key, KbEmbeddingCache.embedding).where(
                    KbEmbeddingCache.key.in_(list(keys))
                )
            )
            for key, vector in rows:
                found[keys[key]] = [float(x) for x in vector]
        return found, [t for t in texts if t not in found]

    def _embed(self, missing: list[str], vectors: dict[str, list[float]]) -> int:
        done = 0
        for start in range(0, len(missing), EMBED_GROUP):
            if self.cancel.is_set():
                raise EmbeddingCancelled(f"cancelled after {done} of {len(missing)} chunks")
            group = missing[start : start + EMBED_GROUP]
            embedded = self.embedder.embed_documents(group)
            rows = [
                {
                    "key": cache_key(self.config, text),
                    "embedding_model": self.config.model,
                    "embedding_revision": self.config.revision,
                    "embedding": vector,
                }
                for text, vector in zip(group, embedded, strict=True)
            ]
            with self.engine.begin() as conn:
                conn.execute(pg_insert(KbEmbeddingCache).values(rows).on_conflict_do_nothing())
            vectors.update(zip(group, embedded, strict=True))
            done += len(group)
            log.info("kb embeddings", extra={"done": done, "total": len(missing)})
        return done

    def _write(
        self,
        generation_id: int,
        todo: list[_DocPlan],
        vectors: dict[str, list[float]],
        report: IndexReport,
    ) -> int:
        now = datetime.now(UTC)
        for plan in todo:
            try:
                with session_scope(self.engine) as session:  # one transaction per document
                    session.execute(
                        delete(KbChunk).where(
                            KbChunk.generation_id == generation_id,
                            KbChunk.document_id == plan.document_id,
                        )
                    )
                    for cid, chunk in zip(plan.ids, plan.chunks, strict=True):
                        session.add(
                            KbChunk(
                                id=cid,
                                generation_id=generation_id,
                                document_id=plan.document_id,
                                chunk_index=chunk.index,
                                heading_path=chunk.heading_path,
                                section_title=chunk.section_title,
                                context_header=chunk.context_header,
                                text=chunk.text,
                                text_hash=chunk.text_hash,
                                tokens=chunk.tokens,
                                audience=plan.audience,
                                sensitivity=plan.sensitivity,
                                active=True,
                                embedding=vectors[chunk.embed_text],
                                embedded_at=now,
                            )
                        )
                report.docs_written += 1
                report.chunks_written += len(plan.chunks)
            except Exception as exc:
                log.warning(
                    "kb document failed to index",
                    extra={"ref": plan.ref, "error": type(exc).__name__},
                )
                report.failed.append(plan.ref)
        return report.docs_written

    def _deactivate(self, generation_id: int, keep: set[uuid.UUID], report: IndexReport) -> int:
        with session_scope(self.engine) as session:
            stale = list(
                session.scalars(
                    select(KbChunk.document_id)
                    .where(KbChunk.generation_id == generation_id, KbChunk.active.is_(True))
                    .distinct()
                )
            )
            gone = [doc_id for doc_id in stale if doc_id not in keep]
            if gone:
                session.execute(
                    update(KbChunk)
                    .where(KbChunk.generation_id == generation_id, KbChunk.document_id.in_(gone))
                    .values(active=False)
                )
        report.docs_deactivated = len(gone)
        return len(gone)

    def _activate(self, session: Session, gen: KbIndexGeneration) -> None:
        """Swap the active generation of this purpose in one transaction."""
        now = datetime.now(UTC)
        session.execute(
            update(KbIndexGeneration)
            .where(
                KbIndexGeneration.purpose == gen.purpose,
                KbIndexGeneration.status == "active",
                KbIndexGeneration.id != gen.id,
            )
            .values(status="retired", retired_at=now)
        )
        session.flush()
        gen.status = "active"
        gen.activated_at = now


def activate_generation(engine: Engine, name: str) -> None:
    with session_scope(engine) as session:
        gen = session.scalar(select(KbIndexGeneration).where(KbIndexGeneration.name == name))
        if gen is None:
            raise KeyError(f"no generation named {name!r}")
        now = datetime.now(UTC)
        session.execute(
            update(KbIndexGeneration)
            .where(
                KbIndexGeneration.purpose == gen.purpose,
                KbIndexGeneration.status == "active",
                KbIndexGeneration.id != gen.id,
            )
            .values(status="retired", retired_at=now)
        )
        session.flush()
        gen.status, gen.activated_at = "active", now
