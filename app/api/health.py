"""`GET|HEAD /health`: process liveness plus database reachability (503 when the DB is down).
HEAD is for uptime probes; the tunnel guard allows it on the public host."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.db.session import db_is_up

router = APIRouter(tags=["health"])


@router.api_route("/health", methods=["GET", "HEAD"])
def health(request: Request) -> JSONResponse:
    db_ok = db_is_up(request.app.state.engine)
    return JSONResponse(
        {"status": "ok" if db_ok else "degraded", "db": "ok" if db_ok else "down"},
        status_code=200 if db_ok else 503,
    )
