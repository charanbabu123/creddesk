"""SPEC §6 tables. Migration 0001: infrastructure. Migration 0002: the mock credentialing DB and
CRM accounts (Phase 1, synthetic data only). Migration 0003: the knowledge base (Phase 2, ADR-008).
Later phases add their own tables.

Additive columns beyond §6 (recorded in ADR-006): jobs.created_at/updated_at/finished_at/locked_by/
max_attempts; llm_calls.budget_key/status/error_kind; run_spans.status.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from pgvector.sqlalchemy import VECTOR
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    Double,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TZ = DateTime(timezone=True)

JOB_STATUSES = ("queued", "running", "done", "dead")
RUN_SOURCES = ("live", "demo", "replay", "eval")


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'queued'"))
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, server_default=text("5"))
    run_after: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    locked_at: Mapped[datetime | None] = mapped_column(TZ)
    locked_by: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text, unique=True)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TZ)

    __table_args__ = (
        CheckConstraint("status IN ('queued', 'running', 'done', 'dead')", name="status_valid"),
        Index(
            "ix_jobs_queued_run_after",
            "run_after",
            "id",
            postgresql_where=text("status = 'queued'"),
        ),
        Index(
            "ix_jobs_running_locked_at", "locked_at", postgresql_where=text("status = 'running'")
        ),
    )


class Action(Base):
    __tablename__ = "actions"

    idempotency_key: Mapped[str] = mapped_column(Text, primary_key=True)
    ticket_key: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    response_ref: Mapped[str | None] = mapped_column(Text)
    dry_run: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())

    __table_args__ = (
        CheckConstraint("status IN ('pending', 'done', 'failed', 'unknown')", name="status_valid"),
        Index("ix_actions_ticket_key", "ticket_key"),
    )


class AgentRun(Base):
    __tablename__ = "agent_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    ticket_key: Mapped[str | None] = mapped_column(Text)
    trace_id: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    graph_version: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TZ)
    mode: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str | None] = mapped_column(Text)
    cost_usd: Mapped[float | None] = mapped_column(Numeric(12, 6))
    tokens_in: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    tokens_out: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    cached_tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))

    __table_args__ = (
        CheckConstraint("source IN ('live', 'demo', 'replay', 'eval')", name="source_valid"),
        Index("ix_agent_runs_ticket_key", "ticket_key"),
        Index("ix_agent_runs_source_started_at", "source", "started_at"),
    )


class RunSpan(Base):
    __tablename__ = "run_spans"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE")
    )
    parent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    attributes_redacted: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    started_at: Mapped[datetime] = mapped_column(TZ)
    ended_at: Mapped[datetime | None] = mapped_column(TZ)
    status: Mapped[str] = mapped_column(Text, server_default=text("'ok'"))

    __table_args__ = (Index("ix_run_spans_run_id", "run_id"),)


class LLMCall(Base):
    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="SET NULL")
    )
    role: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    resolved_model: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str] = mapped_column(Text)
    structured_mode: Mapped[str | None] = mapped_column(Text)
    tool_mode: Mapped[str | None] = mapped_column(Text)
    tokens_in: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    tokens_out: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    latency_ms: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    upstream_latency_ms: Mapped[int | None] = mapped_column(Integer)
    retries: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    budget_key: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    error_kind: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        Index("ix_llm_calls_budget_key", "budget_key"),
        Index("ix_llm_calls_at", "at"),
        Index("ix_llm_calls_run_id", "run_id"),
    )


class MetricEvent(Base):
    __tablename__ = "metric_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    value: Mapped[float] = mapped_column(Double)
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())

    __table_args__ = (Index("ix_metric_events_name_at", "name", "at"),)


class CacheEntry(Base):
    __tablename__ = "cache_entries"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    value: Mapped[dict[str, Any]] = mapped_column(JSONB)
    kb_version: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(TZ)
    hits: Mapped[int] = mapped_column(Integer, server_default=text("0"))

    __table_args__ = (Index("ix_cache_entries_expires_at", "expires_at"),)


# ---------------------------------------------------------------------- mock credentialing (0002)
# Synthetic only (SPEC §7.1). Ids are assigned by seeds/credentialing.py so the world is
# reproducible; the agent's tools only ever read these tables (CLAUDE.md rule 4).


class Practitioner(Base):
    __tablename__ = "practitioners"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    npi: Mapped[str] = mapped_column(Text, unique=True)
    first_name: Mapped[str] = mapped_column(Text)
    last_name: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text, unique=True)
    specialty: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)


class ProviderAdmin(Base):
    __tablename__ = "provider_admins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    email: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    org: Mapped[str] = mapped_column(Text)


class AdminLink(Base):
    __tablename__ = "admin_links"

    admin_id: Mapped[int] = mapped_column(ForeignKey("provider_admins.id", ondelete="CASCADE"))
    practitioner_id: Mapped[int] = mapped_column(ForeignKey("practitioners.id", ondelete="CASCADE"))

    __table_args__ = (
        PrimaryKeyConstraint("admin_id", "practitioner_id"),
        Index("ix_admin_links_practitioner_id", "practitioner_id"),
    )


class Application(Base):
    __tablename__ = "applications"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    practitioner_id: Mapped[int] = mapped_column(
        ForeignKey("practitioners.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ)
    status_changed_at: Mapped[datetime] = mapped_column(TZ)

    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'missing_information', 'submitted', 'in_verification', "
            "'committee_review', 'approved', 'effective', 'denied', 'withdrawn')",
            name="status_valid",
        ),
    )


class ApplicationPlan(Base):
    __tablename__ = "application_plans"

    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"))
    plan_name: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    effective_date: Mapped[date | None] = mapped_column(Date)

    __table_args__ = (
        PrimaryKeyConstraint("application_id", "plan_name"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'effective', 'denied', 'withdrawn')",
            name="status_valid",
        ),
    )


class MissingItem(Base):
    __tablename__ = "missing_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    application_id: Mapped[str] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE"), index=True
    )
    item_type: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(TZ)
    resolved_at: Mapped[datetime | None] = mapped_column(TZ)
    kb_url: Mapped[str | None] = mapped_column(Text)


class StatusHistory(Base):
    __tablename__ = "status_history"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    application_id: Mapped[str] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE"), index=True
    )
    from_status: Mapped[str | None] = mapped_column(Text)
    to_status: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(TZ)


class CrmAccount(Base):
    __tablename__ = "crm_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    org: Mapped[str] = mapped_column(Text)
    domain: Mapped[str] = mapped_column(Text, unique=True)
    tier: Mapped[str] = mapped_column(Text)
    sla_hours: Mapped[int | None] = mapped_column(Integer)
    account_owner: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(
            "tier IN ('enterprise', 'mid_market', 'standard', 'provider_self_serve')",
            name="tier_valid",
        ),
    )


# ---------------------------------------------------------------------- knowledge base (0003)

# Verified against the gateway by `python -m app.integrations.embeddings.probe` (ADR-007). A
# different dimension needs a new column and a new index generation, never a silent change.
KB_EMBEDDING_DIM = 1024
KB_AUDIENCES = ("external", "internal")
KB_SENSITIVITIES = ("public", "internal", "restricted")
KB_SOURCE_TYPES = ("public_web", "internal_markdown", "authored_markdown", "eval_fixture")
KB_APPROVAL_STATUSES = ("approved", "pending", "rejected", "retired")
KB_TRUST_LEVELS = ("official_public", "internal_authored", "synthetic")
KB_DOC_STATUSES = ("active", "superseded", "removed", "quarantined", "failed")
KB_GENERATION_PURPOSES = ("serving", "experiment", "eval_fixtures")
KB_GENERATION_STATUSES = ("building", "active", "retired")
KB_RUN_MODES = ("dry_run", "incremental", "full", "retry_failed")
KB_RUN_STATUSES = ("running", "ok", "failed", "cancelled")
KB_QUERY_SOURCES = ("widget", "ticket", "eval", "replay", "mcp", "admin", "cli")

# English for stemmed matching; `simple` keeps words the English config drops as stopwords
# (state codes such as OR, IN, ME; the DO degree), matched only for detected identifiers.
KB_TSV_EXPRESSION = (
    "setweight(to_tsvector('english'::regconfig, coalesce(context_header, '')), 'A') || "
    "setweight(to_tsvector('english'::regconfig, text), 'B') || "
    "setweight(to_tsvector('simple'::regconfig, coalesce(context_header, '') || ' ' || text), 'D')"
)


# `KbChunk.text` shadows sqlalchemy's `text()` inside that class body.
_SQL_TRUE = text("true")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class KbSource(Base):
    """An approved (or pending, rejected, retired) knowledge source, synced from
    `config/kb_sources.yaml` so approvals are reviewed in git."""

    __tablename__ = "kb_sources"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    source_type: Mapped[str] = mapped_column(Text)
    location: Mapped[str] = mapped_column(Text)
    owner: Mapped[str] = mapped_column(Text)
    audience: Mapped[str] = mapped_column(Text)
    sensitivity: Mapped[str] = mapped_column(Text)
    approval_status: Mapped[str] = mapped_column(Text)
    trust_level: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    effective_date: Mapped[date | None] = mapped_column(Date)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    config_hash: Mapped[str] = mapped_column(Text)
    last_crawled_at: Mapped[datetime | None] = mapped_column(TZ)
    last_success_at: Mapped[datetime | None] = mapped_column(TZ)
    last_error: Mapped[str | None] = mapped_column(Text)
    indexing_status: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())

    __table_args__ = (
        CheckConstraint(_in("source_type", KB_SOURCE_TYPES), name="source_type_valid"),
        CheckConstraint(_in("audience", KB_AUDIENCES), name="audience_valid"),
        CheckConstraint(_in("sensitivity", KB_SENSITIVITIES), name="sensitivity_valid"),
        CheckConstraint(_in("approval_status", KB_APPROVAL_STATUSES), name="approval_valid"),
        CheckConstraint(_in("trust_level", KB_TRUST_LEVELS), name="trust_valid"),
    )


class KbDocument(Base):
    __tablename__ = "kb_documents"

    # uuid5(source id + canonical ref): stable across rebuilds, so chunk ids are reproducible.
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("kb_sources.id", ondelete="RESTRICT"))
    canonical_ref: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    breadcrumb: Mapped[str | None] = mapped_column(Text)
    audience: Mapped[str] = mapped_column(Text)
    sensitivity: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    status_reason: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    content_hash: Mapped[str | None] = mapped_column(Text)
    raw_hash: Mapped[str | None] = mapped_column(Text)
    raw_path: Mapped[str | None] = mapped_column(Text)
    normalized_md: Mapped[str | None] = mapped_column(Text)
    effective_date: Mapped[date | None] = mapped_column(Date)
    expires_at: Mapped[datetime | None] = mapped_column(TZ)
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kb_documents.id", ondelete="SET NULL")
    )
    source_updated_at: Mapped[datetime | None] = mapped_column(TZ)
    crawled_at: Mapped[datetime | None] = mapped_column(TZ)
    etag: Mapped[str | None] = mapped_column(Text)
    last_modified: Mapped[str | None] = mapped_column(Text)
    http_status: Mapped[int | None] = mapped_column(Integer)
    quality: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("source_id", "canonical_ref"),
        CheckConstraint(_in("status", KB_DOC_STATUSES), name="status_valid"),
        CheckConstraint(_in("audience", KB_AUDIENCES), name="audience_valid"),
        CheckConstraint(_in("sensitivity", KB_SENSITIVITIES), name="sensitivity_valid"),
        Index("ix_kb_documents_status", "status"),
    )


class KbIndexGeneration(Base):
    """One embedding config + chunking config. Retrieval reads only the active generation of its
    purpose, so vectors from different models or chunkers never mix; a rebuild is a shadow
    generation that becomes active in one transaction."""

    __tablename__ = "kb_index_generations"

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    purpose: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    embedding_provider: Mapped[str] = mapped_column(Text)
    embedding_model: Mapped[str] = mapped_column(Text)
    embedding_revision: Mapped[str] = mapped_column(Text)
    embedding_dim: Mapped[int] = mapped_column(Integer)
    chunking_version: Mapped[str] = mapped_column(Text)
    chunk_params: Mapped[dict[str, Any]] = mapped_column(JSONB)
    kb_version: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    activated_at: Mapped[datetime | None] = mapped_column(TZ)
    retired_at: Mapped[datetime | None] = mapped_column(TZ)

    __table_args__ = (
        CheckConstraint(_in("purpose", KB_GENERATION_PURPOSES), name="purpose_valid"),
        CheckConstraint(_in("status", KB_GENERATION_STATUSES), name="status_valid"),
        CheckConstraint(f"embedding_dim = {KB_EMBEDDING_DIM}", name="dim_matches_column"),
        Index(
            "uq_kb_index_generations_one_active",
            "purpose",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )


class KbChunk(Base):
    __tablename__ = "kb_chunks"

    # sha256(generation, document, index, text hash): the same input always gives the same id.
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    generation_id: Mapped[int] = mapped_column(
        ForeignKey("kb_index_generations.id", ondelete="CASCADE")
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("kb_documents.id", ondelete="CASCADE"), index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer)
    heading_path: Mapped[list[str]] = mapped_column(ARRAY(Text))
    section_title: Mapped[str | None] = mapped_column(Text)
    context_header: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    text_hash: Mapped[str] = mapped_column(Text)
    tokens: Mapped[int] = mapped_column(Integer)
    audience: Mapped[str] = mapped_column(Text)
    sensitivity: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, server_default=_SQL_TRUE)
    embedding: Mapped[list[float] | None] = mapped_column(VECTOR(KB_EMBEDDING_DIM))
    embedded_at: Mapped[datetime | None] = mapped_column(TZ)
    tsv: Mapped[str] = mapped_column(TSVECTOR, Computed(KB_TSV_EXPRESSION, persisted=True))
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("generation_id", "document_id", "chunk_index"),
        CheckConstraint(_in("audience", KB_AUDIENCES), name="audience_valid"),
        CheckConstraint(_in("sensitivity", KB_SENSITIVITIES), name="sensitivity_valid"),
        CheckConstraint("tokens > 0", name="tokens_positive"),
        Index("ix_kb_chunks_filter", "generation_id", "active", "audience"),
        Index(
            "ix_kb_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index("ix_kb_chunks_tsv", "tsv", postgresql_using="gin"),
    )


class KbEmbeddingCache(Base):
    """sha256(embedding config key + text) -> vector: unchanged text is never re-embedded."""

    __tablename__ = "kb_embedding_cache"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    embedding_model: Mapped[str] = mapped_column(Text)
    embedding_revision: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(VECTOR(KB_EMBEDDING_DIM))
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class KbIndexRun(Base):
    __tablename__ = "kb_index_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    generation_id: Mapped[int | None] = mapped_column(
        ForeignKey("kb_index_generations.id", ondelete="SET NULL")
    )
    source_id: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    budget_key: Mapped[str | None] = mapped_column(Text)
    counts: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TZ)

    __table_args__ = (
        CheckConstraint(_in("mode", KB_RUN_MODES), name="mode_valid"),
        CheckConstraint(_in("status", KB_RUN_STATUSES), name="status_valid"),
    )


class KbQueryLog(Base):
    """One row per retrieval. Redacted query text only (CLAUDE.md rule 3); feeds the KB-gap
    report."""

    __tablename__ = "kb_query_log"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    at: Mapped[datetime] = mapped_column(TZ, server_default=func.now(), index=True)
    source: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    audience: Mapped[list[str]] = mapped_column(ARRAY(Text))
    query_redacted: Mapped[str] = mapped_column(Text)
    query_hash: Mapped[str] = mapped_column(Text)
    generation_id: Mapped[int | None] = mapped_column(Integer)
    mode: Mapped[str] = mapped_column(Text)
    gate_outcome: Mapped[str | None] = mapped_column(Text)
    top_chunk_ids: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    top_similarity: Mapped[float | None] = mapped_column(Double)
    degraded: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    latency_ms: Mapped[int] = mapped_column(Integer)
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))

    __table_args__ = (CheckConstraint(_in("source", KB_QUERY_SOURCES), name="source_valid"),)


# ---------------------------------------------------------------------- support (0004)

TICKET_SOURCES = ("jsm", "widget", "replay", "email")


class Ticket(Base):
    """One support ticket. Text is stored redacted only (CLAUDE.md rule 3)."""

    __tablename__ = "tickets"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    source: Mapped[str] = mapped_column(Text)
    requester_email: Mapped[str | None] = mapped_column(Text)
    subject_redacted: Mapped[str] = mapped_column(Text, server_default=text("''"))
    body_redacted: Mapped[str] = mapped_column(Text, server_default=text("''"))
    pii_kinds: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    phi: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    injection_signals: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    language: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    jsm_status: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[str | None] = mapped_column(Text)
    split: Mapped[str | None] = mapped_column(Text)
    schema_version: Mapped[int | None] = mapped_column(Integer)
    triage: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))

    __table_args__ = (
        CheckConstraint(_in("source", TICKET_SOURCES), name="source_valid"),
        CheckConstraint("mode IS NULL OR mode IN ('auto', 'draft', 'escalate')", name="mode_valid"),
    )


class TicketField(Base):
    """AI value vs final value per field: the basis of field agreement (SPEC §16)."""

    __tablename__ = "ticket_fields"

    ticket_key: Mapped[str] = mapped_column(ForeignKey("tickets.key", ondelete="CASCADE"))
    field: Mapped[str] = mapped_column(Text)
    ai_value: Mapped[str | None] = mapped_column(Text)
    ai_confidence: Mapped[float | None] = mapped_column(Double)
    write_status: Mapped[str | None] = mapped_column(Text)
    final_value: Mapped[str | None] = mapped_column(Text)
    final_set_by: Mapped[str | None] = mapped_column(Text)
    final_set_at: Mapped[datetime | None] = mapped_column(TZ)

    __table_args__ = (PrimaryKeyConstraint("ticket_key", "field"),)


class TicketEvent(Base):
    """One inbound event (webhook delivery, widget escalation, replay). `source_event_id` is the
    delivery id: unique, so a redelivered webhook is a no-op."""

    __tablename__ = "ticket_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    ticket_key: Mapped[str] = mapped_column(Text, index=True)
    type: Mapped[str] = mapped_column(Text)
    payload_redacted: Mapped[dict[str, Any]] = mapped_column(JSONB)
    source_event_id: Mapped[str] = mapped_column(Text, unique=True)
    author_kind: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'received'"))
    at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "status IN ('received', 'ignored', 'processed', 'failed')", name="status_valid"
        ),
    )


class JiraChangelog(Base):
    __tablename__ = "jira_changelog"

    ticket_key: Mapped[str] = mapped_column(Text)
    history_id: Mapped[str] = mapped_column(Text)
    field: Mapped[str] = mapped_column(Text)
    from_value: Mapped[str | None] = mapped_column(Text)
    to_value: Mapped[str | None] = mapped_column(Text)
    author_type: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(TZ, index=True)
    simulated: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))

    __table_args__ = (
        PrimaryKeyConstraint("ticket_key", "history_id", "field"),
        CheckConstraint(
            "author_type IN ('customer', 'agent', 'automation', 'creddesk')",
            name="author_type_valid",
        ),
    )


class JiraIssueSnapshot(Base):
    __tablename__ = "jira_issue_snapshot"

    ticket_key: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(TZ)
    resolved_at: Mapped[datetime | None] = mapped_column(TZ)
    status: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[str | None] = mapped_column(Text)
    queue: Mapped[str | None] = mapped_column(Text)
    assignee: Mapped[str | None] = mapped_column(Text)
    sla_first_response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    sla_resolution: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    simulated: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    synced_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class SyncState(Base):
    """Cursors for incremental syncs (e.g. the Jira changelog sync's last `updated` time)."""

    __tablename__ = "sync_state"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    cursor: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


# ---------------------------------------------------- agent, widget, intel and TCO (0005)

AI_MODES = ("auto", "draft", "escalate")
ASSIST_OUTCOMES = ("open", "resolved_confirmed", "escalated", "abandoned")


class Draft(Base):
    """The reply CredDesk produced for a ticket in any mode (body is redacted, SPEC §12)."""

    __tablename__ = "drafts"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    ticket_key: Mapped[str] = mapped_column(Text, index=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    mode: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    citations: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    confidence: Mapped[float | None] = mapped_column(Double)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())

    __table_args__ = (CheckConstraint(_in("mode", AI_MODES), name="mode_valid"),)


class Feedback(Base):
    """Draft vs final reply (SPEC §16); curation_status gates use as eval cases or few-shots."""

    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    ticket_key: Mapped[str] = mapped_column(Text, index=True)
    draft_id: Mapped[int | None] = mapped_column(ForeignKey("drafts.id", ondelete="SET NULL"))
    final_body_redacted: Mapped[str | None] = mapped_column(Text)
    edit_ratio: Mapped[float | None] = mapped_column(Double)
    bucket: Mapped[str | None] = mapped_column(Text)
    label: Mapped[str | None] = mapped_column(Text)
    curation_status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    simulated: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "bucket IS NULL OR bucket IN ('accepted', 'edited', 'rewritten')", name="bucket_valid"
        ),
        CheckConstraint(
            _in("curation_status", ("pending", "approved", "rejected")),
            name="curation_status_valid",
        ),
    )


class OutboxMessage(Base):
    __tablename__ = "outbox_messages"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(Text, unique=True)
    to_email: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    related_application_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(TZ)


class AssistSession(Base):
    __tablename__ = "assist_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_ref: Mapped[str] = mapped_column(Text, index=True)
    persona: Mapped[str] = mapped_column(Text)
    csrf_hash: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    last_activity_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    ended_at: Mapped[datetime | None] = mapped_column(TZ)
    outcome: Mapped[str] = mapped_column(Text, server_default=text("'open'"))
    ticket_key: Mapped[str | None] = mapped_column(Text)
    topic: Mapped[str | None] = mapped_column(Text)
    topic_embedding: Mapped[list[float] | None] = mapped_column(VECTOR(1024))
    first_answer_ms: Mapped[int | None] = mapped_column(Integer)
    simulated: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))

    __table_args__ = (CheckConstraint(_in("outcome", ASSIST_OUTCOMES), name="outcome_valid"),)


class AssistMessage(Base):
    __tablename__ = "assist_messages"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assist_sessions.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(Text)
    text_redacted: Mapped[str] = mapped_column(Text)
    citations: Mapped[list[Any]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())

    __table_args__ = (
        CheckConstraint(_in("role", ("user", "assistant", "system")), name="role_valid"),
    )


class IntelCluster(Base):
    """One product-intelligence cluster per period; `cluster_key` is stable across reruns."""

    __tablename__ = "intel_clusters"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    cluster_key: Mapped[str] = mapped_column(Text)
    period: Mapped[str] = mapped_column(Text)
    root_cause: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    problem_statement: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(Integer)
    ticket_keys: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    handle_minutes: Mapped[float | None] = mapped_column(Double)
    tier_mix: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    score: Mapped[float] = mapped_column(Double)
    trend: Mapped[str | None] = mapped_column(Text)
    jira_issue_key: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    simulated: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("cluster_key", "period"),
        CheckConstraint(
            _in("root_cause", ("product_defect", "process_gap", "kb_gap")),
            name="root_cause_valid",
        ),
    )


class TcoRun(Base):
    __tablename__ = "tco_runs"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    n: Mapped[int] = mapped_column(Integer)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    cost_per_1k: Mapped[float | None] = mapped_column(Double)
    latency_p50: Mapped[float | None] = mapped_column(Double)
    latency_p95: Mapped[float | None] = mapped_column(Double)
    assumptions: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class AhtStudy(Base):
    __tablename__ = "aht_study"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    ticket_key: Mapped[str] = mapped_column(Text)
    condition: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(TZ)
    finished_at: Mapped[datetime | None] = mapped_column(TZ)

    __table_args__ = (
        CheckConstraint(_in("condition", ("with_draft", "without_draft")), name="condition_valid"),
    )


class AssumptionOverride(Base):
    """Dashboard edits to config/assumptions.yaml values (SPEC §23), labeled as assumptions."""

    __tablename__ = "assumption_overrides"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
