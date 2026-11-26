"""Mock credentialing DB and CRM accounts (SPEC §6, §7.1): practitioners, provider_admins,
admin_links, applications, application_plans, missing_items, status_history, crm_accounts.
Synthetic data only, loaded by `python -m seeds.credentialing --load`.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-26
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "practitioners",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("npi", sa.Text(), nullable=False),
        sa.Column("first_name", sa.Text(), nullable=False),
        sa.Column("last_name", sa.Text(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("specialty", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_practitioners"),
        sa.UniqueConstraint("npi", name="uq_practitioners_npi"),
        sa.UniqueConstraint("email", name="uq_practitioners_email"),
    )
    op.create_table(
        "provider_admins",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("org", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_provider_admins"),
        sa.UniqueConstraint("email", name="uq_provider_admins_email"),
    )
    op.create_table(
        "admin_links",
        sa.Column("admin_id", sa.Integer(), nullable=False),
        sa.Column("practitioner_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["admin_id"],
            ["provider_admins.id"],
            name="fk_admin_links_admin_id_provider_admins",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["practitioner_id"],
            ["practitioners.id"],
            name="fk_admin_links_practitioner_id_practitioners",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("admin_id", "practitioner_id", name="pk_admin_links"),
    )
    op.create_index("ix_admin_links_practitioner_id", "admin_links", ["practitioner_id"])
    op.create_table(
        "applications",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("practitioner_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("status_changed_at", TZ, nullable=False),
        sa.CheckConstraint(
            "status IN ('draft', 'missing_information', 'submitted', 'in_verification', "
            "'committee_review', 'approved', 'effective', 'denied', 'withdrawn')",
            name="ck_applications_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["practitioner_id"],
            ["practitioners.id"],
            name="fk_applications_practitioner_id_practitioners",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_applications"),
    )
    op.create_index("ix_applications_practitioner_id", "applications", ["practitioner_id"])
    op.create_table(
        "application_plans",
        sa.Column("application_id", sa.Text(), nullable=False),
        sa.Column("plan_name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'effective', 'denied', 'withdrawn')",
            name="ck_application_plans_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["application_id"],
            ["applications.id"],
            name="fk_application_plans_application_id_applications",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("application_id", "plan_name", name="pk_application_plans"),
    )
    op.create_table(
        "missing_items",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("application_id", sa.Text(), nullable=False),
        sa.Column("item_type", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("requested_at", TZ, nullable=False),
        sa.Column("resolved_at", TZ, nullable=True),
        sa.Column("kb_url", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["application_id"],
            ["applications.id"],
            name="fk_missing_items_application_id_applications",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_missing_items"),
    )
    op.create_index("ix_missing_items_application_id", "missing_items", ["application_id"])
    op.create_table(
        "status_history",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("application_id", sa.Text(), nullable=False),
        sa.Column("from_status", sa.Text(), nullable=True),
        sa.Column("to_status", sa.Text(), nullable=False),
        sa.Column("at", TZ, nullable=False),
        sa.ForeignKeyConstraint(
            ["application_id"],
            ["applications.id"],
            name="fk_status_history_application_id_applications",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_status_history"),
    )
    op.create_index("ix_status_history_application_id", "status_history", ["application_id"])
    op.create_table(
        "crm_accounts",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("org", sa.Text(), nullable=False),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("tier", sa.Text(), nullable=False),
        sa.Column("sla_hours", sa.Integer(), nullable=True),
        sa.Column("account_owner", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "tier IN ('enterprise', 'mid_market', 'standard', 'provider_self_serve')",
            name="ck_crm_accounts_tier_valid",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_crm_accounts"),
        sa.UniqueConstraint("domain", name="uq_crm_accounts_domain"),
    )


def downgrade() -> None:
    op.drop_table("crm_accounts")
    op.drop_table("status_history")
    op.drop_table("missing_items")
    op.drop_table("application_plans")
    op.drop_table("applications")
    op.drop_table("admin_links")
    op.drop_table("provider_admins")
    op.drop_table("practitioners")
