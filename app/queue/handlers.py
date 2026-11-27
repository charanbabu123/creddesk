"""Job handlers for JSM events (SPEC §10, §12). Registered on import; the worker imports this
module so `jsm_event` jobs have a handler.

- issue created -> load the issue, store it redacted, run the agent, act.
- issue updated -> a transition to Resolved/Done triggers the resolution suggestion.
- comment created (public, from the customer) -> "agent"/"human" adds the label
  human-requested and nothing else; any other follow-up gets a draft for a human (at most one
  auto-reply per ticket). Internal comments and CredDesk's own events are ignored.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

from sqlalchemy import func, select, update

from app.agent.deps import AgentDeps
from app.agent.state import Channel, TicketInput
from app.db.models import Draft, TicketEvent
from app.integrations.jsm.events import _adf_text
from app.queue.queue import Job
from app.queue.registry import register

log = logging.getLogger(__name__)

RESOLVED_STATUSES = frozenset({"resolved", "done", "closed"})
HUMAN_REQUEST = re.compile(r"^\W*(agent|human|a human|a person|real person)\W*$", re.I)

_deps: AgentDeps | None = None
_factory: Callable[[], AgentDeps] | None = None


def set_deps_factory(factory: Callable[[], AgentDeps] | None) -> None:
    """Tests (and the worker) inject how dependencies are built."""
    global _deps, _factory
    _factory, _deps = factory, None


def get_deps() -> AgentDeps:
    global _deps
    if _deps is None:
        if _factory is not None:
            _deps = _factory()
        else:
            from app.agent.service import build_agent_deps
            from app.core.settings import get_settings

            _deps = build_agent_deps(get_settings(), source="live")
    return _deps


def _event(deps: AgentDeps, delivery_id: str) -> dict[str, Any] | None:
    with deps.engine.connect() as conn:
        row = conn.execute(
            select(TicketEvent.payload_redacted, TicketEvent.author_kind, TicketEvent.status).where(
                TicketEvent.source_event_id == delivery_id
            )
        ).first()
    if row is None:
        return None
    return {
        "payload": dict(row.payload_redacted or {}),
        "author_kind": row.author_kind,
        "status": row.status,
    }


def _mark(deps: AgentDeps, delivery_id: str, status: str) -> None:
    with deps.engine.begin() as conn:
        conn.execute(
            update(TicketEvent)
            .where(TicketEvent.source_event_id == delivery_id)
            .values(status=status)
        )


def _channel(labels: list[str]) -> Channel:
    return "widget" if "channel-widget" in labels else "portal"


def _auto_replies(deps: AgentDeps, key: str) -> int:
    with deps.engine.connect() as conn:
        return int(
            conn.execute(
                select(func.count())
                .select_from(Draft)
                .where(Draft.ticket_key == key, Draft.mode == "auto")
            ).scalar_one()
        )


@register("jsm_event")
def handle_jsm_event(job: Job) -> None:
    deps = get_deps()
    payload = job.payload
    delivery_id = str(payload["delivery_id"])
    key = str(payload["issue_key"])
    event = _event(deps, delivery_id)
    if event is None or event["author_kind"] == "creddesk":
        return  # unknown or CredDesk's own event: never act on it (loop guard)
    if event["status"] == "processed":
        return
    kind = str(payload.get("event"))
    if kind == "jira:issue_created":
        _on_created(deps, key, delivery_id)
    elif kind == "jira:issue_updated":
        _on_updated(deps, key, delivery_id, event["payload"])
    elif kind == "comment_created":
        _on_comment(deps, key, delivery_id, event["payload"])
    _mark(deps, delivery_id, "processed")


def _on_created(deps: AgentDeps, key: str, delivery_id: str) -> None:
    from app.agent.service import run_ticket

    if deps.jsm is None:
        raise RuntimeError("no JSM client configured")
    issue = deps.jsm.get_issue(key)
    description = issue.fields.get("description")
    body = description if isinstance(description, str) else _adf_text(description)
    channel: Channel = "widget" if "channel-widget" in issue.labels else "portal"
    ticket = TicketInput(
        key=key,
        requester_email=issue.reporter_email,
        subject=issue.summary,
        body=body,
        channel=channel,
        source_event_id=delivery_id,
    )
    result = run_ticket(deps, ticket)
    log.info(
        "ticket handled",
        extra={"ticket_key": key, "mode": result.mode, "reasons": result.mode_reasons},
    )


def _on_updated(deps: AgentDeps, key: str, delivery_id: str, payload: dict[str, Any]) -> None:
    from app.agent.resolution import apply_suggestion

    for item in payload.get("changelog") or []:
        if (
            str(item.get("field") or "").lower() == "status"
            and str(item.get("to") or "").lower() in RESOLVED_STATUSES
        ):
            apply_suggestion(deps, key, delivery_id)
            return


def _on_comment(deps: AgentDeps, key: str, delivery_id: str, payload: dict[str, Any]) -> None:
    from app.agent.service import run_ticket

    comment = payload.get("comment") or {}
    if comment.get("public") is False:
        return  # an agent's internal note
    text = str(comment.get("body_redacted") or "")
    if HUMAN_REQUEST.match(text):
        if deps.writer is not None:
            deps.writer.add_labels(key, ["human-requested"], delivery_id)
        return
    if deps.jsm is None:
        raise RuntimeError("no JSM client configured")
    issue = deps.jsm.get_issue(key)
    if "human-requested" in issue.labels:
        return  # the ticket stays with people
    ticket = TicketInput(
        key=key,
        requester_email=issue.reporter_email,
        subject=issue.summary,
        body=text,
        channel=_channel(issue.labels),
        source_event_id=delivery_id,
        is_followup=True,
        prior_auto_replies=_auto_replies(deps, key),
    )
    run_ticket(deps, ticket)
