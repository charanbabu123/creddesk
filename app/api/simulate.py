"""Demo simulation endpoint (SPEC §25): `POST /admin/simulate/status-change`.

This is NOT an agent action and not reachable by the LLM: it stands in for the credentialing
platform's own status change, so the demo can show the proactive notifier. It changes the MOCK
credentialing DB (synthetic data only), behind the admin key, and is localhost-only like every
admin API (the tunnel allows only the JSM webhook and /health).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import Engine, insert, select, update

from app.api.deps import require_admin
from app.db.models import Application, StatusHistory
from app.proactive.notifier import on_status_change

router = APIRouter(prefix="/admin/simulate", tags=["admin"], dependencies=[Depends(require_admin)])

Status = Literal[
    "draft",
    "missing_information",
    "submitted",
    "in_verification",
    "committee_review",
    "approved",
    "effective",
    "denied",
    "withdrawn",
]


class StatusChange(BaseModel):
    application_id: str = Field(pattern=r"^APP-\d{3,9}$")
    to_status: Status


def simulate_status_change(engine: Engine, change: StatusChange) -> dict[str, Any]:
    now = datetime.now(UTC)
    with engine.begin() as conn:
        current = conn.execute(
            select(Application.status)
            .where(Application.id == change.application_id)
            .with_for_update()
        ).scalar_one_or_none()
        if current is None:
            raise LookupError(change.application_id)
        conn.execute(
            update(Application)
            .where(Application.id == change.application_id)
            .values(status=change.to_status, status_changed_at=now)
        )
        history_id = conn.execute(
            insert(StatusHistory)
            .values(
                application_id=change.application_id,
                from_status=current,
                to_status=change.to_status,
                at=now,
            )
            .returning(StatusHistory.id)
        ).scalar_one()
    result = on_status_change(
        engine, change.application_id, change.to_status, source_event_id=f"sim-{history_id}"
    )
    return {
        "simulation": True,
        "application_id": change.application_id,
        "from_status": current,
        "to_status": change.to_status,
        "notice": {
            "status": result.status,
            "outbox_id": result.outbox_id,
            "items": result.notice.items if result.notice else 0,
            "blocked_reasons": list(result.reasons),
        },
    }


@router.post("/status-change")
def status_change(request: Request, change: StatusChange) -> dict[str, Any]:
    try:
        return simulate_status_change(request.app.state.engine, change)
    except LookupError:
        raise HTTPException(404, "application not found") from None
