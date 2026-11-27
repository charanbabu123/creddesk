"""`POST /webhooks/jsm`: Jira system webhooks for the sandbox project (SPEC §10, ADR-002).

Order of checks:
1. size: Content-Length over the limit, or a body that grows past it, gets 413;
2. rate limit per client address (429);
3. signature: an HMAC-SHA256 of the raw body, compared in constant time; no configured secret
   means 503, never "accept unsigned";
4. delivery id present and well-formed (it is the dedupe key);
5. event type, sandbox project and staleness: anything else gets 202 "ignored", so Jira
   doesn't retry;
6. loop guard: events authored by CredDesk's own Atlassian account are recorded as ignored;
7. persist the redacted event, unique on the delivery id (a redelivery is a no-op), then enqueue;
8. answer 202 quickly. The work happens in the worker.
The raw body is never stored or logged, and the request log records the path only.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.dialects.postgresql import insert as pg_insert
from starlette.concurrency import run_in_threadpool

from app.core.ratelimit import RateLimiter
from app.core.settings import Settings
from app.db.models import TicketEvent
from app.integrations.jsm.events import (
    ACCEPTED_EVENTS,
    DELIVERY_HEADER,
    SIGNATURE_HEADER,
    EventError,
    JsmEvent,
    parse_event,
    valid_delivery_id,
    verify_signature,
)
from app.queue.queue import enqueue

log = logging.getLogger("app.webhooks")
router = APIRouter(tags=["webhooks"])

MAX_BODY_BYTES = 512 * 1024
MAX_EVENT_AGE = timedelta(hours=24)
JOB_KIND = "jsm_event"


def _reply(status: int, outcome: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"status": outcome, **extra}, status_code=status)


async def _read_body(request: Request, limit: int) -> bytes | None:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > limit):
        return None
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            return None
    return bytes(body)


def _self_account_id(request: Request) -> str | None:
    """CredDesk's own Atlassian accountId (cached). None if it can't be resolved right now."""
    state = request.app.state
    cached: str | None = getattr(state, "jsm_self_account_id", None)
    if cached:
        return cached
    resolver: Callable[[], str] | None = getattr(state, "jsm_self_account_resolver", None)
    if resolver is None:
        return None
    try:
        account_id = resolver()
    except Exception:
        log.warning("could not resolve CredDesk's Atlassian account id")
        return None
    state.jsm_self_account_id = account_id
    return account_id


def _store(
    engine: Engine, event: JsmEvent, delivery_id: str, status: str, author_kind: str
) -> bool:
    """Insert the redacted event; False when this delivery id was already stored."""
    stmt = (
        pg_insert(TicketEvent)
        .values(
            ticket_key=event.issue_key,
            type=event.event,
            payload_redacted=event.redacted_payload(),
            source_event_id=delivery_id,
            author_kind=author_kind,
            status=status,
        )
        .on_conflict_do_nothing(index_elements=[TicketEvent.source_event_id])
        .returning(TicketEvent.id)
    )
    with engine.begin() as conn:
        return conn.execute(stmt).scalar_one_or_none() is not None


@router.post("/webhooks/jsm")
async def jsm_webhook(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    engine: Engine = request.app.state.engine
    limiter: RateLimiter = request.app.state.webhook_limiter
    client = request.client.host if request.client else "unknown"

    body = await _read_body(request, MAX_BODY_BYTES)
    if body is None:
        return _reply(413, "payload_too_large")
    if not limiter.allow(f"jsm:{client}"):
        return _reply(429, "rate_limited")
    secret = settings.jsm_webhook_secret.get_secret_value()
    if not secret:
        log.error("JSM_WEBHOOK_SECRET is not set; refusing webhook deliveries")
        return _reply(503, "webhook_secret_not_configured")
    if not verify_signature(secret, body, request.headers.get(SIGNATURE_HEADER)):
        log.warning("webhook signature invalid", extra={"client": client})
        return _reply(401, "invalid_signature")
    delivery_id = request.headers.get(DELIVERY_HEADER)
    if delivery_id is None or not valid_delivery_id(delivery_id):
        return _reply(400, "missing_delivery_id")
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise EventError("payload is not an object")
        event = parse_event(payload)
    except (ValueError, EventError):
        return _reply(400, "malformed_event")
    if event.event not in ACCEPTED_EVENTS:
        return _reply(202, "ignored", reason="event_type")
    if event.project_key != settings.jsm_project_key:
        log.warning(
            "webhook from a non-sandbox project ignored", extra={"project": event.project_key}
        )
        return _reply(202, "ignored", reason="project")
    if event.timestamp is not None:
        age = datetime.now(UTC) - event.timestamp
        if age > MAX_EVENT_AGE or age < -timedelta(minutes=5):
            return _reply(202, "ignored", reason="stale")

    self_id = await run_in_threadpool(_self_account_id, request)
    if self_id is None:
        return _reply(503, "identity_unavailable")  # Jira retries later
    own = event.author_account_id == self_id
    status = "ignored" if own else "received"
    stored = await run_in_threadpool(
        _store, engine, event, delivery_id, status, "creddesk" if own else "other"
    )
    log.info(
        "webhook",
        extra={
            "event": event.event,
            "ticket_key": event.issue_key,
            "delivery": delivery_id,
            "outcome": "duplicate" if not stored else status,
        },
    )
    if not stored:
        return _reply(202, "duplicate")
    if own:
        return _reply(202, "ignored", reason="own_event")
    await run_in_threadpool(
        enqueue,
        engine,
        JOB_KIND,
        {"delivery_id": delivery_id, "issue_key": event.issue_key, "event": event.event},
        f"jsm:{delivery_id}",
    )
    return _reply(202, "accepted")
