"""Support and analytics tables (SPEC §6, Phase 3): tickets (redacted text only), ticket_fields
(AI value vs final value), ticket_events (unique delivery id = webhook dedupe), jira_changelog,
jira_issue_snapshot and sync_state (incremental sync cursors).

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "jira_changelog",
        sa.Column("ticket_key", sa.Text(), nullable=False),
        sa.Column("history_id", sa.Text(), nullable=False),
        sa.Column("field", sa.Text(), nullable=False),
        sa.Column("from_value", sa.Text(), nullable=True),
        sa.Column("to_value", sa.Text(), nullable=True),
        sa.Column("author_type", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("simulated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.CheckConstraint(
            "author_type IN ('customer', 'agent', 'automation', 'creddesk')",
            name=op.f("ck_jira_changelog_author_type_valid"),
        ),
        sa.PrimaryKeyConstraint(
            "ticket_key", "history_id", "field", name=op.f("pk_jira_changelog")
        ),
    )
    op.create_index(op.f("ix_jira_changelog_at"), "jira_changelog", ["at"], unique=False)
    op.create_table(
        "jira_issue_snapshot",
        sa.Column("ticket_key", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.Text(), nullable=True),
        sa.Column("priority", sa.Text(), nullable=True),
        sa.Column("queue", sa.Text(), nullable=True),
        sa.Column("assignee", sa.Text(), nullable=True),
        sa.Column("sla_first_response", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("sla_resolution", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("simulated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "synced_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("ticket_key", name=op.f("pk_jira_issue_snapshot")),
    )
    op.create_table(
        "sync_state",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("cursor", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_sync_state")),
    )
    op.create_table(
        "ticket_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("ticket_key", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("payload_redacted", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source_event_id", sa.Text(), nullable=False),
        sa.Column("author_kind", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default=sa.text("'received'"), nullable=False),
        sa.Column(
            "at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "status IN ('received', 'ignored', 'processed', 'failed')",
            name=op.f("ck_ticket_events_status_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ticket_events")),
        sa.UniqueConstraint("source_event_id", name=op.f("uq_ticket_events_source_event_id")),
    )
    op.create_index(
        op.f("ix_ticket_events_ticket_key"), "ticket_events", ["ticket_key"], unique=False
    )
    op.create_table(
        "tickets",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("requester_email", sa.Text(), nullable=True),
        sa.Column("subject_redacted", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("body_redacted", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "pii_kinds",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("phi", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "injection_signals",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("language", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("jsm_status", sa.Text(), nullable=True),
        sa.Column("mode", sa.Text(), nullable=True),
        sa.Column("priority", sa.Text(), nullable=True),
        sa.Column("split", sa.Text(), nullable=True),
        sa.Column("schema_version", sa.Integer(), nullable=True),
        sa.Column(
            "triage",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "mode IS NULL OR mode IN ('auto', 'draft', 'escalate')",
            name=op.f("ck_tickets_mode_valid"),
        ),
        sa.CheckConstraint(
            "source IN ('jsm', 'widget', 'replay', 'email')", name=op.f("ck_tickets_source_valid")
        ),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_tickets")),
    )
    op.create_table(
        "ticket_fields",
        sa.Column("ticket_key", sa.Text(), nullable=False),
        sa.Column("field", sa.Text(), nullable=False),
        sa.Column("ai_value", sa.Text(), nullable=True),
        sa.Column("ai_confidence", sa.Double(), nullable=True),
        sa.Column("write_status", sa.Text(), nullable=True),
        sa.Column("final_value", sa.Text(), nullable=True),
        sa.Column("final_set_by", sa.Text(), nullable=True),
        sa.Column("final_set_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["ticket_key"],
            ["tickets.key"],
            name=op.f("fk_ticket_fields_ticket_key_tickets"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("ticket_key", "field", name=op.f("pk_ticket_fields")),
    )


def downgrade() -> None:
    op.drop_table("ticket_fields")
    op.drop_table("tickets")
    op.drop_index(op.f("ix_ticket_events_ticket_key"), table_name="ticket_events")
    op.drop_table("ticket_events")
    op.drop_table("sync_state")
    op.drop_table("jira_issue_snapshot")
    op.drop_index(op.f("ix_jira_changelog_at"), table_name="jira_changelog")
    op.drop_table("jira_changelog")
