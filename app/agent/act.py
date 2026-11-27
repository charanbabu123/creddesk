"""Act (SPEC §12): the only place the agent causes side effects, all deterministic and idempotent
(key = ticket key + action + source event id, CLAUDE.md rule 10).

- auto: public comment with the footer, then transition to "Waiting for customer".
- draft: internal comment with the draft, citations, confidence and the rules that fired.
- escalate: internal 3-line summary, AI mode = escalate (the Escalations JQL queue), Slack alert.
Field writes go through JSMWriter (allow-list + human-wins). A computed P0 is written as P1 with
the p0-suggested label and an alert; P0 itself is never written.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert, update

from app.agent.compose import AUTO_FOOTER
from app.agent.deps import AgentDeps
from app.agent.state import AgentState
from app.db.models import Draft, Ticket
from app.guardrails.redaction import redact_text
from app.queue.actions import action_key, run_once
from app.tracing.base import RunHandle

log = logging.getLogger(__name__)

WAITING_FOR_CUSTOMER = "Waiting for customer"


class ActionsFailed(RuntimeError):
    """Some side effects failed; the job retries and the idempotent ones that succeeded skip."""


def field_values(state: AgentState) -> tuple[dict[str, Any], dict[str, float]]:
    if state.triage is None:
        raise RuntimeError("agent state out of order")
    if state.priority is None:
        raise RuntimeError("agent state out of order")
    t = state.triage
    values: dict[str, Any] = {
        "intent": t.intent,
        "product_area": t.product_area,
        "persona": t.persona,
        "component": t.component,
        "customer_tier": state.customer_tier,
    }
    if state.priority.applied is not None:
        values["priority"] = state.priority.applied
    if state.mode is not None:
        values["ai_mode"] = state.mode
    confidence = state.reply_confidence
    if confidence is None:
        confidence = t.confidence.get("intent")
    if confidence is not None:
        values["ai_confidence"] = round(float(confidence), 3)
    confidences = {k: v for k, v in t.confidence.items() if k in values}
    return values, confidences


def draft_note(state: AgentState) -> str:
    cites = ", ".join(c.url or c.ref for c in state.citations) or "none"
    confidence = "n/a" if state.reply_confidence is None else f"{state.reply_confidence:.2f}"
    return "\n".join(
        [
            "CredDesk draft (not sent; review before replying)",
            "",
            state.reply_text,
            "",
            f"Citations: {cites}",
            f"Confidence: {confidence}",
            f"Why draft: {', '.join(state.mode_reasons)}",
        ]
    )


def planned_actions(state: AgentState) -> list[str]:
    out = ["set_fields"]
    labels = list(state.labels)
    if state.ticket.channel == "widget":
        labels.append("channel-widget")
    if labels:
        out.append("add_labels:" + ",".join(sorted(set(labels))))
    if state.mode == "auto":
        out += ["comment_public", f"transition:{WAITING_FOR_CUSTOMER}"]
    elif state.mode == "draft":
        out.append("comment_internal:draft")
    elif state.mode == "escalate":
        out.append("comment_internal:escalation_summary")
    if state.slack_alert:
        out.append("alert_slack")
    return out


def perform_actions(deps: AgentDeps, state: AgentState, run: RunHandle) -> list[str]:
    planned = planned_actions(state)
    if not deps.act_enabled or deps.writer is None:
        return [f"planned:{a}" for a in planned]
    key, src = state.ticket.key, state.ticket.source_event_id
    writer = deps.writer
    done: list[str] = []
    failures: list[str] = []

    def attempt(name: str, fn: Any) -> None:
        with deps.tracer.span(run, f"act:{name}", "side_effect") as span:
            try:
                fn()
                done.append(name)
            except Exception as exc:
                span.status = "error"
                span.attributes["error"] = type(exc).__name__
                failures.append(name)
                log.warning(
                    "side effect failed",
                    extra={"ticket_key": key, "action": name, "error": type(exc).__name__},
                )

    values, confidences = field_values(state)
    attempt("set_fields", lambda: writer.write_fields(key, values, src, confidences=confidences))
    labels = sorted(
        {*state.labels, *(["channel-widget"] if state.ticket.channel == "widget" else [])}
    )
    if labels:
        attempt("add_labels", lambda: writer.add_labels(key, labels, src))
    if state.mode == "auto":
        body = f"{state.reply_text}\n\n{AUTO_FOOTER}"
        attempt(
            "comment_public",
            lambda: writer.comment(
                key, body, internal=False, action="auto_reply", source_event_id=src
            ),
        )
        if deps.jsm is not None:
            jsm = deps.jsm
            attempt(
                "transition",
                lambda: run_once(
                    deps.engine,
                    action_key(key, "transition:waiting", src),
                    "transition",
                    key,
                    lambda: _transition(jsm, key),
                    dry_run=writer.dry_run,
                    reconcile=lambda: _already_transitioned(jsm, key),
                ),
            )
    elif state.mode == "draft":
        note = draft_note(state)
        attempt(
            "comment_internal",
            lambda: writer.comment(key, note, internal=True, action="draft", source_event_id=src),
        )
    elif state.mode == "escalate":
        summary = state.reply_text
        attempt(
            "comment_internal",
            lambda: writer.comment(
                key, summary, internal=True, action="escalation", source_event_id=src
            ),
        )
    if state.slack_alert and deps.alerter is not None:
        alerter, text = deps.alerter, state.slack_alert
        attempt("alert_slack", lambda: alerter.alert_once(f"{key}:escalation:{src}", text))
    if deps.persist:
        attempt("persist", lambda: persist(deps, state, run))
    if failures:
        raise ActionsFailed(",".join(failures))
    return done


def _transition(jsm: Any, key: str) -> str:
    jsm.transition(key, WAITING_FOR_CUSTOMER)
    return "transitioned"


def _already_transitioned(jsm: Any, key: str) -> str | None:
    """After an unknown outcome: the issue's current status shows whether it went through."""
    status = str(jsm.get_issue(key).status or "")
    return "transitioned" if status.lower() == WAITING_FOR_CUSTOMER.lower() else None


def persist(deps: AgentDeps, state: AgentState, run: RunHandle) -> None:
    """Drafts row + the ticket's mode, priority and triage (text redacted again first)."""
    if state.mode is None:
        raise RuntimeError("agent state out of order")
    triage = state.triage.model_dump(mode="json") if state.triage else {}
    with deps.engine.begin() as conn:
        conn.execute(
            insert(Draft).values(
                ticket_key=state.ticket.key,
                run_id=run.id,
                mode=state.mode,
                body=redact_text(state.reply_text),
                citations=[c.model_dump(mode="json") for c in state.citations],
                confidence=state.reply_confidence,
            )
        )
        conn.execute(
            update(Ticket)
            .where(Ticket.key == state.ticket.key)
            .values(
                mode=state.mode,
                priority=state.priority.applied if state.priority else None,
                triage=triage | {"mode_reasons": state.mode_reasons, "labels": state.labels},
                updated_at=datetime.now(UTC),
            )
        )
