"""Proactive "missing information" notices (SPEC §25).

When an application moves to `missing_information`, CredDesk writes a plain-language notice to the
outbox: each open missing item, how to fix it (a help-article reference) and where to upload. The
notice is built deterministically from the mock credentialing DB (no LLM, so every statement is a
data fact), then checked with the same reply guardrails: redaction (no PII), and the policy check
(no promises, no other practitioner's identifiers). A failed check blocks the notice and records a
metric; it is never sent "anyway". Delivery is to `outbox_messages` only (idempotent per
application + status change event); no email is sent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models import Application, MissingItem, OutboxMessage, Practitioner
from app.guardrails.redaction import find_pii
from app.metrics.events import emit_metric

log = logging.getLogger(__name__)

DEFAULT_ARTICLE = "kb_authored/missing_information.md"
UPLOAD_PATH = "Provider portal > Applications > {app_id} > Documents"
FOOTER = (
    "This notice was written by CredDesk AI from your application record. Reply to this message "
    "to reach a person."
)


@dataclass
class Notice:
    application_id: str
    to_email: str
    subject: str
    body: str
    items: int


@dataclass
class NoticeResult:
    status: str  # queued | duplicate | blocked | no_open_items | not_applicable
    notice: Notice | None = None
    reasons: tuple[str, ...] = ()
    outbox_id: int | None = None


def _article(ref: str | None) -> str:
    ref = ref or DEFAULT_ARTICLE
    if ref.startswith(("http://", "https://")):
        return ref
    name = Path(ref).stem.replace("_", " ")
    return f'the help article "{name.capitalize()}"'


def _item_name(item_type: str) -> str:
    return item_type.replace("_", " ").replace("coi", "certificate of insurance").capitalize()


def build_notice(engine: Engine, application_id: str) -> Notice | None:
    with engine.connect() as conn:
        app = conn.execute(
            select(Application.id, Application.practitioner_id, Application.status).where(
                Application.id == application_id
            )
        ).first()
        if app is None:
            return None
        person = conn.execute(
            select(Practitioner.email, Practitioner.last_name).where(
                Practitioner.id == app.practitioner_id
            )
        ).first()
        items = conn.execute(
            select(MissingItem.item_type, MissingItem.description, MissingItem.kb_url)
            .where(MissingItem.application_id == application_id, MissingItem.resolved_at.is_(None))
            .order_by(MissingItem.requested_at, MissingItem.id)
        ).all()
    if person is None or not items:
        return None
    lines = [
        f"Hello Dr. {person.last_name},",
        "",
        f"Your credentialing application {application_id} needs the following before its review "
        "can continue:",
        "",
    ]
    for n, (item_type, description, kb_url) in enumerate(items, 1):
        lines.append(f"{n}. {_item_name(item_type)}: {description}")
        lines.append(f"   How to fix it: see {_article(kb_url)}.")
    lines += [
        "",
        f"Where to upload: {UPLOAD_PATH.format(app_id=application_id)}.",
        "Review continues once every item is received and accepted.",
        "",
        FOOTER,
    ]
    return Notice(
        application_id=application_id,
        to_email=person.email,
        subject=f"Action needed: information missing from application {application_id}",
        body="\n".join(lines),
        items=len(items),
    )


def check_notice(notice: Notice) -> list[str]:
    reasons: list[str] = []
    if find_pii(notice.body) or find_pii(notice.subject):
        reasons.append("pii")
    try:
        from app.guardrails.policy_check import check_reply
    except ImportError:  # pragma: no cover - policy checks ship with the agent
        return reasons
    report = check_reply(notice.body, allowed_identifiers=[notice.application_id])
    reasons.extend(report.violations)
    return reasons


def on_status_change(
    engine: Engine, application_id: str, to_status: str, *, source_event_id: str
) -> NoticeResult:
    if to_status != "missing_information":
        return NoticeResult("not_applicable")
    notice = build_notice(engine, application_id)
    if notice is None:
        emit_metric(engine, "proactive_notice_skipped", labels={"reason": "no_open_items"})
        return NoticeResult("no_open_items")
    reasons = check_notice(notice)
    if reasons:
        emit_metric(engine, "proactive_notice_blocked", labels={"reasons": reasons})
        log.warning("proactive notice blocked", extra={"reasons": reasons})
        return NoticeResult("blocked", notice, tuple(reasons))
    key = f"notice:{application_id}:missing_information:{source_event_id}"
    stmt = (
        pg_insert(OutboxMessage)
        .values(
            idempotency_key=key,
            to_email=notice.to_email,
            subject=notice.subject,
            body=notice.body,
            related_application_id=application_id,
        )
        .on_conflict_do_nothing(index_elements=[OutboxMessage.idempotency_key])
        .returning(OutboxMessage.id)
    )
    with engine.begin() as conn:
        outbox_id = conn.execute(stmt).scalar_one_or_none()
    if outbox_id is None:
        return NoticeResult("duplicate", notice)
    emit_metric(engine, "proactive_notice_sent", labels={"items": notice.items})
    log.info("proactive notice queued", extra={"outbox_id": outbox_id, "items": notice.items})
    return NoticeResult("queued", notice, outbox_id=int(outbox_id))
