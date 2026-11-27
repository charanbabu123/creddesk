"""Help-widget API (SPEC §17, contract C6). Localhost-only (the tunnel allowlist refuses /assist);
no admin key: a session is tied to a demo identity, and every state-changing call needs the
session's CSRF token in X-CSRF-Token. Rate-limited per client and per session.

GET  /assist/identities
POST /assist/sessions                     {"identity_id"}
POST /assist/sessions/{id}/messages       {"text"}  -> text/event-stream
POST /assist/sessions/{id}/feedback       {"solved"}
POST /assist/sessions/{id}/escalate       {}
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.assist.service import AssistError, AssistService, jsm_ticket_creator
from app.core.ratelimit import RateLimiter

log = logging.getLogger(__name__)

router = APIRouter(prefix="/assist", tags=["assist"])
CSRF_HEADER = "X-CSRF-Token"


class SessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identity_id: str = Field(min_length=1, max_length=40, pattern=r"^[a-z0-9-]+$")


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=2000)


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    solved: bool


def get_service(request: Request) -> AssistService:
    state = request.app.state
    service: AssistService | None = getattr(state, "assist_service", None)
    if service is None:
        from app.agent.service import build_agent_deps

        deps = build_agent_deps(state.settings, source="demo", engine=state.engine, act=False)
        embedder = deps.retriever.embedder if deps.retriever is not None else None
        service = AssistService(
            state.engine,
            deps,
            create_ticket=jsm_ticket_creator(
                build_agent_deps(state.settings, source="demo", engine=state.engine)
            ),
            embed=embedder.embed_query if embedder is not None else None,
        )
        state.assist_service = service
    return service


def _limiters(request: Request) -> tuple[RateLimiter, RateLimiter]:
    state = request.app.state
    if getattr(state, "assist_ip_limiter", None) is None:
        state.assist_ip_limiter = RateLimiter(rate_per_minute=30, burst=10)
        state.assist_session_limiter = RateLimiter(rate_per_minute=10, burst=5)
    return state.assist_ip_limiter, state.assist_session_limiter


def _limited(request: Request, session_id: uuid.UUID | None = None) -> JSONResponse | None:
    by_ip, by_session = _limiters(request)
    client = request.client.host if request.client else "unknown"
    if not by_ip.allow(f"ip:{client}"):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    if session_id is not None and not by_session.allow(f"s:{session_id}"):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    return None


def _error(exc: AssistError) -> JSONResponse:
    return JSONResponse({"error": exc.code}, status_code=exc.status)


@router.get("/identities")
def identities(request: Request) -> dict[str, Any]:
    service = get_service(request)
    return {
        "identities": [
            {"id": i.id, "display_name": i.display_name, "persona": i.persona}
            for i in service.identities()
        ]
    }


@router.post("/sessions", response_model=None)
def create_session(body: SessionRequest, request: Request) -> JSONResponse | dict[str, Any]:
    if (limited := _limited(request)) is not None:
        return limited
    try:
        session_id, token, identity = get_service(request).create_session(body.identity_id)
    except AssistError as exc:
        return _error(exc)
    return {
        "session_id": str(session_id),
        "csrf_token": token,
        "display_name": identity.display_name,
        "persona": identity.persona,
    }


def _sse(events: Iterator[tuple[str, dict[str, Any]]]) -> Iterator[str]:
    for name, data in events:
        yield f"event: {name}\ndata: {json.dumps(data)}\n\n"


@router.post("/sessions/{session_id}/messages", response_model=None)
def post_message(
    session_id: uuid.UUID,
    body: MessageRequest,
    request: Request,
    x_csrf_token: str | None = Header(default=None),
) -> JSONResponse | StreamingResponse:
    if (limited := _limited(request, session_id)) is not None:
        return limited
    try:
        events = get_service(request).handle_message(session_id, x_csrf_token, body.text)
    except AssistError as exc:
        return _error(exc)
    return StreamingResponse(
        _sse(events),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/sessions/{session_id}/feedback", response_model=None)
def feedback(
    session_id: uuid.UUID,
    body: FeedbackRequest,
    request: Request,
    x_csrf_token: str | None = Header(default=None),
) -> JSONResponse | dict[str, Any]:
    if (limited := _limited(request, session_id)) is not None:
        return limited
    try:
        outcome, key = get_service(request).feedback(session_id, x_csrf_token, body.solved)
    except AssistError as exc:
        return _error(exc)
    return {"outcome": outcome, "ticket_key": key}


@router.post("/sessions/{session_id}/escalate", response_model=None)
def escalate(
    session_id: uuid.UUID,
    request: Request,
    x_csrf_token: str | None = Header(default=None),
) -> JSONResponse | dict[str, Any]:
    if (limited := _limited(request, session_id)) is not None:
        return limited
    try:
        key = get_service(request).escalate(session_id, x_csrf_token)
    except AssistError as exc:
        return _error(exc)
    return {"ticket_key": key}
