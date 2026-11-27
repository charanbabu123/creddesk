"""Small hand-made rows for the analytics / intel / MCP / proactive DB tests (synthetic only)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Engine, insert

from app.db import models as m

NOW = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
PRACTITIONER_EMAIL = "ana.ruiz@example.com"
ADMIN_EMAIL = "office@clinic.example.com"
OTHER_EMAIL = "stranger@elsewhere.example.com"


def seed_world(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            insert(m.Practitioner),
            [
                {"id": 1, "npi": "1234567893", "first_name": "Ana", "last_name": "Ruiz",
                 "email": PRACTITIONER_EMAIL, "specialty": "family medicine", "state": "TX"},
                {"id": 2, "npi": "1987654321", "first_name": "Ben", "last_name": "Cole",
                 "email": "ben.cole@example.com", "specialty": "cardiology", "state": "TX"},
            ],
        )  # fmt: skip
        conn.execute(
            insert(m.ProviderAdmin),
            [{"id": 1, "email": ADMIN_EMAIL, "name": "Office Admin", "org": "Clinic"}],
        )
        conn.execute(insert(m.AdminLink), [{"admin_id": 1, "practitioner_id": 1}])
        conn.execute(
            insert(m.Application),
            [
                {"id": "APP-1001", "practitioner_id": 1, "status": "in_verification",
                 "created_at": NOW - timedelta(days=30), "status_changed_at": NOW},
                {"id": "APP-2002", "practitioner_id": 2, "status": "submitted",
                 "created_at": NOW - timedelta(days=10), "status_changed_at": NOW},
            ],
        )  # fmt: skip
        conn.execute(
            insert(m.ApplicationPlan),
            [{"application_id": "APP-1001", "plan_name": "Tailspin Commercial",
              "status": "pending", "effective_date": None},
             {"application_id": "APP-1001", "plan_name": "Northwind Health",
              "status": "effective", "effective_date": date(2026, 11, 1)}],
        )  # fmt: skip
        conn.execute(
            insert(m.MissingItem),
            [
                {"id": 1, "application_id": "APP-1001", "item_type": "license_copy",
                 "description": "A copy of your active TX license is needed.",
                 "requested_at": NOW, "resolved_at": None,
                 "kb_url": "kb_authored/licenses_dea_boards.md"},
                {"id": 2, "application_id": "APP-1001", "item_type": "malpractice_coi",
                 "description": "The certificate of insurance on file has expired.",
                 "requested_at": NOW, "resolved_at": None, "kb_url": None},
            ],
        )  # fmt: skip
        conn.execute(
            insert(m.CrmAccount),
            [{"id": 1, "org": "Clinic", "domain": "clinic.example.com", "tier": "enterprise",
              "sla_hours": 8, "account_owner": "Dana"}],
        )  # fmt: skip
