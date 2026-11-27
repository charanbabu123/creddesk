"""Side effects can end with an unknown outcome (Phase G): a timeout, a dropped connection or a
5xx after the request was sent may or may not have been applied by Jira. Such actions are stored
as `unknown`, never `done` or `failed`, and are reconciled before any retry (app/queue/actions.py).

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-27
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# 0001 created this constraint through the naming convention, which prefixed an already
# prefixed name: its real name is ck_actions_ck_actions_status_valid (as on `jobs`). Passing the
# short name here lets the convention produce that real name; op.f() names are used verbatim.
# The new constraint gets the clean name the model's convention expects (ck_actions_status_valid).


def upgrade() -> None:
    op.drop_constraint("ck_actions_status_valid", "actions", type_="check")
    op.create_check_constraint(
        op.f("ck_actions_status_valid"),
        "actions",
        "status IN ('pending', 'done', 'failed', 'unknown')",
    )


def downgrade() -> None:
    # An unknown outcome can't be expressed in the old schema; keep it retryable-but-flagged as
    # failed so nothing is silently treated as done.
    op.execute("UPDATE actions SET status = 'failed' WHERE status = 'unknown'")
    op.drop_constraint(op.f("ck_actions_status_valid"), "actions", type_="check")
    op.create_check_constraint(
        "ck_actions_status_valid", "actions", "status IN ('pending', 'done', 'failed')"
    )
