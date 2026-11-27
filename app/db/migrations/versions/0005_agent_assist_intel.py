"""Agent, feedback, widget, product-intelligence and TCO tables (SPEC §6, Phases 4-6): drafts,
feedback (with a curation status), outbox_messages, assist_sessions, assist_messages,
intel_clusters (stable cluster_key so reruns update instead of duplicating), tco_runs, aht_study and
assumption_overrides (the dashboard's editable assumptions, SPEC §23).

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import VECTOR
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONB = postgresql.JSONB(astext_type=sa.Text())
NOW = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "drafts",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("ticket_key", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("citations", JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("confidence", sa.Double(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.CheckConstraint(
            "mode IN ('auto', 'draft', 'escalate')", name=op.f("ck_drafts_mode_valid")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_drafts")),
    )
    op.create_index(op.f("ix_drafts_ticket_key"), "drafts", ["ticket_key"])

    op.create_table(
        "feedback",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("ticket_key", sa.Text(), nullable=False),
        sa.Column("draft_id", sa.BigInteger(), nullable=True),
        sa.Column("final_body_redacted", sa.Text(), nullable=True),
        sa.Column("edit_ratio", sa.Double(), nullable=True),
        sa.Column("bucket", sa.Text(), nullable=True),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column(
            "curation_status", sa.Text(), server_default=sa.text("'pending'"), nullable=False
        ),
        sa.Column("simulated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.CheckConstraint(
            "bucket IS NULL OR bucket IN ('accepted', 'edited', 'rewritten')",
            name=op.f("ck_feedback_bucket_valid"),
        ),
        sa.CheckConstraint(
            "curation_status IN ('pending', 'approved', 'rejected')",
            name=op.f("ck_feedback_curation_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["draft_id"],
            ["drafts.id"],
            name=op.f("fk_feedback_draft_id_drafts"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_feedback")),
    )
    op.create_index(op.f("ix_feedback_ticket_key"), "feedback", ["ticket_key"])

    op.create_table(
        "outbox_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("to_email", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("related_application_id", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outbox_messages")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_outbox_messages_idempotency_key")),
    )

    op.create_table(
        "assist_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_ref", sa.Text(), nullable=False),
        sa.Column("persona", sa.Text(), nullable=False),
        sa.Column("csrf_hash", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column(
            "last_activity_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.Text(), server_default=sa.text("'open'"), nullable=False),
        sa.Column("ticket_key", sa.Text(), nullable=True),
        sa.Column("topic", sa.Text(), nullable=True),
        sa.Column("topic_embedding", VECTOR(1024), nullable=True),
        sa.Column("first_answer_ms", sa.Integer(), nullable=True),
        sa.Column("simulated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.CheckConstraint(
            "outcome IN ('open', 'resolved_confirmed', 'escalated', 'abandoned')",
            name=op.f("ck_assist_sessions_outcome_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assist_sessions")),
    )
    op.create_index(op.f("ix_assist_sessions_user_ref"), "assist_sessions", ["user_ref"])

    op.create_table(
        "assist_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("text_redacted", sa.Text(), nullable=False),
        sa.Column("citations", JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("meta", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.CheckConstraint(
            "role IN ('user', 'assistant', 'system')", name=op.f("ck_assist_messages_role_valid")
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["assist_sessions.id"],
            name=op.f("fk_assist_messages_session_id_assist_sessions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assist_messages")),
    )
    op.create_index(op.f("ix_assist_messages_session_id"), "assist_messages", ["session_id"])

    op.create_table(
        "intel_clusters",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("cluster_key", sa.Text(), nullable=False),
        sa.Column("period", sa.Text(), nullable=False),
        sa.Column("root_cause", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("problem_statement", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("ticket_keys", JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("handle_minutes", sa.Double(), nullable=True),
        sa.Column("tier_mix", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("score", sa.Double(), nullable=False),
        sa.Column("trend", sa.Text(), nullable=True),
        sa.Column("jira_issue_key", sa.Text(), nullable=True),
        sa.Column("payload", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("simulated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.CheckConstraint(
            "root_cause IN ('product_defect', 'process_gap', 'kb_gap')",
            name=op.f("ck_intel_clusters_root_cause_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_intel_clusters")),
        sa.UniqueConstraint(
            "cluster_key", "period", name=op.f("uq_intel_clusters_cluster_key_period")
        ),
    )

    op.create_table(
        "tco_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("n", sa.Integer(), nullable=False),
        sa.Column("metrics", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("cost_per_1k", sa.Double(), nullable=True),
        sa.Column("latency_p50", sa.Double(), nullable=True),
        sa.Column("latency_p95", sa.Double(), nullable=True),
        sa.Column("assumptions", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tco_runs")),
    )

    op.create_table(
        "aht_study",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("ticket_key", sa.Text(), nullable=False),
        sa.Column("condition", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "condition IN ('with_draft', 'without_draft')",
            name=op.f("ck_aht_study_condition_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_aht_study")),
    )

    op.create_table(
        "assumption_overrides",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value", JSONB, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_assumption_overrides")),
    )


def downgrade() -> None:
    op.drop_table("assumption_overrides")
    op.drop_table("aht_study")
    op.drop_table("tco_runs")
    op.drop_table("intel_clusters")
    op.drop_index(op.f("ix_assist_messages_session_id"), table_name="assist_messages")
    op.drop_table("assist_messages")
    op.drop_index(op.f("ix_assist_sessions_user_ref"), table_name="assist_sessions")
    op.drop_table("assist_sessions")
    op.drop_table("outbox_messages")
    op.drop_index(op.f("ix_feedback_ticket_key"), table_name="feedback")
    op.drop_table("feedback")
    op.drop_index(op.f("ix_drafts_ticket_key"), table_name="drafts")
    op.drop_table("drafts")
