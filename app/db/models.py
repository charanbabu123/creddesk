"""SPEC §6 tables. Migration 0001: infrastructure. Migration 0002: the mock credentialing DB and
CRM accounts (Phase 1, synthetic data only). Later phases add their own tables.

Additive columns beyond §6 (recorded in ADR-006): jobs.created_at/updated_at/finished_at/locked_by/
max_attempts; llm_calls.budget_key/status/error_kind; run_spans.status.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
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
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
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
        CheckConstraint("status IN ('pending', 'done', 'failed')", name="status_valid"),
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
