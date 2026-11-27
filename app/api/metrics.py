"""Read-only metrics API for the dashboard (SPEC §24), behind the admin key.

- GET /metrics/pages/{page}: a page of labeled panels (overview, quality, support, deflection,
  intel, cost, methodology)
- GET /metrics/support: support analytics (live and simulated, side by side)
- GET /metrics/field-agreement: field agreement (live and simulated)
- GET /metrics/assumptions, PUT /metrics/assumptions/{key}: the editable assumptions (SPEC §23)
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from app.analytics.metrics import support_report
from app.api.deps import require_admin
from app.feedback.agreement import field_agreement
from app.metrics.assumptions import AssumptionError, current_values, set_value
from app.metrics.pages import PAGES, build_page, clear_cache

router = APIRouter(prefix="/metrics", tags=["metrics"], dependencies=[Depends(require_admin)])


@router.get("/pages/{page}")
def get_page(page: str, request: Request) -> dict[str, Any]:
    if page not in PAGES:
        raise HTTPException(404, f"unknown page; one of {', '.join(PAGES)}")
    return build_page(request.app.state.engine, page)


@router.get("/support")
def get_support(request: Request) -> dict[str, Any]:
    return support_report(request.app.state.engine)


@router.get("/field-agreement")
def get_field_agreement(request: Request) -> dict[str, Any]:
    engine = request.app.state.engine
    return {
        "live": field_agreement(engine, simulated=False),
        "simulated": field_agreement(engine, simulated=True),
    }


@router.get("/assumptions")
def get_assumptions(request: Request) -> dict[str, Any]:
    return {"items": current_values(request.app.state.engine), "data_label": "assumption"}


class AssumptionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: float


@router.put("/assumptions/{key}")
def put_assumption(key: str, body: AssumptionUpdate, request: Request) -> dict[str, Any]:
    try:
        item = set_value(request.app.state.engine, key, body.value)
    except KeyError:
        raise HTTPException(404, "unknown assumption") from None
    except AssumptionError as exc:
        raise HTTPException(422, str(exc)) from None
    clear_cache()
    return item
