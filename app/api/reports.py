"""Read-only reports under `/reports/*` (SPEC §24), all behind the admin key."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.analytics.metrics import support_report
from app.api.deps import require_admin
from app.feedback.agreement import feedback_summary
from app.intel.run import latest_report
from app.kb.gaps import build_gap_report

router = APIRouter(prefix="/reports", tags=["reports"], dependencies=[Depends(require_admin)])


@router.get("/kb-gaps")
def kb_gaps(request: Request, days: int = Query(default=30, ge=1, le=365)) -> dict[str, Any]:
    return build_gap_report(request.app.state.engine, days=days)


@router.get("/product-intel")
def product_intel(request: Request, limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    """The newest period's clusters (live and simulated, never mixed). Dry-run payloads only
    unless the owner approved a real Jira run."""
    return latest_report(request.app.state.engine, limit=limit)


@router.get("/support")
def support(request: Request) -> dict[str, Any]:
    return support_report(request.app.state.engine)


@router.get("/feedback")
def feedback(request: Request) -> dict[str, Any]:
    return feedback_summary(request.app.state.engine)
