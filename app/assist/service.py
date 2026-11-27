"""Pre-ticket help widget (SPEC §17). The same agent graph, tools, guardrails and policies as
ticket replies, with the session's demo login as a strong identity for the user's own records.

- Answers are sent only after the graph's checks pass, and only when the mode policy says the
  reply could go out unreviewed (auto). Everything else is a fixed safe message or a hand-off.
- Complaint, legal, patient information, injection or P0 content goes straight to a ticket.
- "Did this solve it?" -> yes: resolved_confirmed; no (or "talk to a person"): a JSM request on the
  user's behalf with a summary, the redacted transcript and the pre-filled classification.
- Never claims to be human; text and transcripts are stored redacted.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import Engine, insert, select, update

from app.agent.deps import AgentDeps
from app.agent.state import AgentResult, TicketInput
from app.db.models import AssistMessage, AssistSession, Practitioner, ProviderAdmin
from app.guardrails.redaction import redact

log = logging.getLogger(__name__)

ABANDON_AFTER = timedelta(minutes=30)
ASSISTANT_INTRO = "I'm CredDesk's automated assistant."
HANDOFF = (
    "I'm not able to answer this one confidently. Would you like me to create a ticket so a member "
    "of our support team can help?"
)
ESCALATED = "I've created a ticket for our support team: {key}. They'll follow up with you."
STAGES = {
    "triage": "understanding",
    "verify": "verifying",
    "gather": "searching",
    "check": "checking",
}
_DATA_MARK = re.compile(r"\s*\[data:[a-z_.]+\]")

Kind = Literal["answer", "clarify", "handoff"]


class AssistError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Identity:
    id: str
    display_name: str
    persona: str
    email: str | None  # server-side only; never returned by the API


TicketCreator = Callable[[str, str, str | None], str]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def widget_text(text: str) -> str:
    """Reply text for the widget: data markers and the plain-text source list are dropped
    (citations are sent separately)."""
    text = text.split("\n\nSources:\n", 1)[0]
    return _DATA_MARK.sub("", text).strip()


class AssistService:
    def __init__(
        self,
        engine: Engine,
        deps: AgentDeps,
        *,
        create_ticket: TicketCreator | None = None,
        embed: Callable[[str], list[float]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.engine = engine
        self.deps = deps
        self.create_ticket = create_ticket or demo_ticket_creator
        self.embed = embed
        self.clock = clock

    # ------------------------------------------------------------------ identities

    def identities(self) -> list[Identity]:
        """Demo practitioners 1-4 and admin 1 (DEMO_EMAILS), two more seeded synthetic users, and
        an anonymous visitor. Ids are opaque; emails stay server-side."""
        out: list[Identity] = []
        with self.engine.connect() as conn:
            for pid, first, last, email in conn.execute(
                select(
                    Practitioner.id,
                    Practitioner.first_name,
                    Practitioner.last_name,
                    Practitioner.email,
                )
                .where(Practitioner.id.in_([1, 2, 3, 4, 5, 6]))
                .order_by(Practitioner.id)
            ):
                out.append(Identity(f"prac-{pid}", f"Dr. {first} {last}", "practitioner", email))
            for aid, name, org, email in conn.execute(
                select(ProviderAdmin.id, ProviderAdmin.name, ProviderAdmin.org, ProviderAdmin.email)
                .where(ProviderAdmin.id.in_([1, 2]))
                .order_by(ProviderAdmin.id)
            ):
                out.append(Identity(f"admin-{aid}", f"{name} ({org})", "provider_admin", email))
        out.append(Identity("visitor", "Visitor (not signed in)", "unknown", None))
        return out

    def _identity(self, identity_id: str) -> Identity:
        for identity in self.identities():
            if identity.id == identity_id:
                return identity
        raise AssistError(404, "unknown_identity")

    # ------------------------------------------------------------------ sessions

    def create_session(self, identity_id: str) -> tuple[uuid.UUID, str, Identity]:
        identity = self._identity(identity_id)
        session_id = uuid.uuid4()
        token = secrets.token_urlsafe(32)
        with self.engine.begin() as conn:
            conn.execute(
                insert(AssistSession).values(
                    id=session_id,
                    user_ref=identity.id,
                    persona=identity.persona,
                    csrf_hash=hash_token(token),
                )
            )
        return session_id, token, identity

    def _session(self, session_id: uuid.UUID, csrf: str | None) -> Any:
        with self.engine.connect() as conn:
            table = AssistSession.__table__
            session = conn.execute(select(table).where(table.c.id == session_id)).first()
        if session is None:
            raise AssistError(404, "unknown_session")
        if not csrf or not hmac.compare_digest(hash_token(csrf), session.csrf_hash):
            raise AssistError(403, "csrf_failed")
        if session.outcome != "open":
            raise AssistError(409, f"session_{session.outcome}")
        return session

    def _touch(self, session_id: uuid.UUID, **values: Any) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                update(AssistSession)
                .where(AssistSession.id == session_id)
                .values(last_activity_at=self.clock(), **values)
            )

    def _store(
        self,
        session_id: uuid.UUID,
        role: str,
        text: str,
        citations: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> int:
        with self.engine.begin() as conn:
            return int(
                conn.execute(
                    insert(AssistMessage)
                    .values(
                        session_id=session_id,
                        role=role,
                        text_redacted=redact(text).text,
                        citations=citations or [],
                        meta=meta or {},
                    )
                    .returning(AssistMessage.id)
                ).scalar_one()
            )

    # ------------------------------------------------------------------ messages

    def handle_message(
        self, session_id: uuid.UUID, csrf: str | None, text: str
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """Yields (event, data) pairs. Raises AssistError before the first event on bad input."""
        session = self._session(session_id, csrf)
        identity = self._identity(session.user_ref)
        started = time.perf_counter()
        self._store(session_id, "user", text)
        if session.topic is None:
            topic = redact(text).text[:300]
            vector = None
            if self.embed is not None:
                try:
                    vector = self.embed(topic)
                except Exception:
                    log.warning("topic embedding failed; lexical deflection matching")
            self._touch(session_id, topic=topic, topic_embedding=vector)
        return self._stream(session, identity, text, started)

    def _stream(
        self, session: Any, identity: Identity, text: str, started: float
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        from app.agent.service import stream_ticket

        ticket = TicketInput(
            key=f"WIDGET-{session.id.hex[:8].upper()}",
            requester_email=identity.email,
            subject="Help widget question",
            body=text,
            channel="widget",
            source_event_id=f"assist:{uuid.uuid4().hex[:12]}",
            session_authenticated=identity.email is not None,
        )
        result: AgentResult | None = None
        sent: set[str] = set()
        try:
            for kind, value in stream_ticket(self.deps, ticket):
                if kind == "node" and isinstance(value, str) and value in STAGES:
                    stage = STAGES[value]
                    if stage not in sent:
                        sent.add(stage)
                        yield "progress", {"stage": stage}
                elif kind == "result" and isinstance(value, AgentResult):
                    result = value
        except Exception:
            log.exception("widget agent run failed")
            yield (
                "error",
                {"message": "Something went wrong. You can ask for a person at any time."},
            )
            yield "done", {}
            return
        if result is None:  # pragma: no cover
            yield "error", {"message": "No answer was produced."}
            yield "done", {}
            return
        elapsed = int((time.perf_counter() - started) * 1000)
        self._remember_triage(session.id, result)
        if result.mode == "escalate":
            key = self._escalate(
                session.id, identity, reason="policy:" + ",".join(result.mode_reasons[:3])
            )
            yield "escalated", {"ticket_key": key, "message": ESCALATED.format(key=key)}
            yield "done", {}
            return
        kind_out: Kind
        if result.mode == "auto":
            kind_out, reply = "answer", widget_text(result.reply_text)
            citations = [
                {"title": c.title, "url": c.url, "section": c.section}
                for c in result.citations
                if c.kind == "kb"
            ]
        elif result.reply_text and any(r.startswith("verification_") for r in result.mode_reasons):
            kind_out, reply, citations = "clarify", widget_text(result.reply_text), []
        else:
            kind_out, reply, citations = "handoff", HANDOFF, []
        message_id = self._store(
            session.id,
            "assistant",
            reply,
            citations,
            {"kind": kind_out, "mode": result.mode, "reasons": result.mode_reasons},
        )
        if session.first_answer_ms is None:
            self._touch(session.id, first_answer_ms=elapsed)
        else:
            self._touch(session.id)
        yield (
            "answer",
            {"message_id": message_id, "text": reply, "citations": citations, "kind": kind_out},
        )
        yield "done", {}

    def _remember_triage(self, session_id: uuid.UUID, result: AgentResult) -> None:
        if result.triage is None:
            return
        meta = {
            "intent": result.triage.intent,
            "product_area": result.triage.product_area,
            "persona": result.triage.persona,
            "component": result.triage.component,
            "priority": result.priority.applied if result.priority else None,
            "mode": result.mode,
        }
        self._store(session_id, "system", "triage", meta=meta)

    # ------------------------------------------------------------------ outcomes

    def feedback(
        self, session_id: uuid.UUID, csrf: str | None, solved: bool
    ) -> tuple[str, str | None]:
        self._session(session_id, csrf)
        if solved:
            self._touch(session_id, outcome="resolved_confirmed", ended_at=self.clock())
            return "resolved_confirmed", None
        identity = self._identity(self._user_ref(session_id))
        return "escalated", self._escalate(session_id, identity, reason="not_solved")

    def escalate(self, session_id: uuid.UUID, csrf: str | None) -> str:
        self._session(session_id, csrf)
        identity = self._identity(self._user_ref(session_id))
        return self._escalate(session_id, identity, reason="user_requested")

    def _user_ref(self, session_id: uuid.UUID) -> str:
        with self.engine.connect() as conn:
            return str(
                conn.execute(
                    select(AssistSession.user_ref).where(AssistSession.id == session_id)
                ).scalar_one()
            )

    def _escalate(self, session_id: uuid.UUID, identity: Identity, *, reason: str) -> str:
        # One ticket per session: a second click, a retry after a slow response or a repeated
        # "not solved" returns the same key (CLAUDE.md rule 10).
        with self.engine.connect() as conn:
            existing = conn.execute(
                select(AssistSession.ticket_key).where(AssistSession.id == session_id)
            ).scalar()
        if existing:
            return str(existing)
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(AssistMessage.role, AssistMessage.text_redacted, AssistMessage.meta)
                .where(AssistMessage.session_id == session_id)
                .order_by(AssistMessage.id)
            ).all()
        transcript = [f"{r.role}: {r.text_redacted}" for r in rows if r.role != "system"]
        triage = next((dict(r.meta) for r in reversed(rows) if r.role == "system"), {})
        first = next((r.text_redacted for r in rows if r.role == "user"), "Help widget request")
        summary = f"Help widget: {first[:120]}"
        prefill = ", ".join(f"{k}={v}" for k, v in triage.items() if v) or "not classified"
        description = "\n".join(
            [
                "Created by the CredDesk help widget on the customer's behalf (channel: widget).",
                f"Reason: {reason}",
                f"Pre-filled classification: {prefill}",
                "",
                "Transcript (redacted):",
                *transcript,
            ]
        )
        from app.queue.actions import run_once

        # The idempotency key is the session; an earlier create whose outcome is unknown is
        # never repeated blindly (OutcomeUnknown), so a person checks instead of a duplicate.
        created = run_once(
            self.engine,
            f"widget:{session_id}:create_request",
            "create_request",
            None,
            lambda: self.create_ticket(summary, redact(description).text, identity.email),
        )
        key = str(created.response_ref)
        self._touch(session_id, outcome="escalated", ticket_key=key, ended_at=self.clock())
        self._store(session_id, "assistant", ESCALATED.format(key=key), meta={"kind": "escalated"})
        return key

    # ------------------------------------------------------------------ maintenance

    def close_abandoned(self) -> int:
        cutoff = self.clock() - ABANDON_AFTER
        with self.engine.begin() as conn:
            result = conn.execute(
                update(AssistSession)
                .where(AssistSession.outcome == "open", AssistSession.last_activity_at < cutoff)
                .values(outcome="abandoned", ended_at=self.clock())
            )
        return int(result.rowcount or 0)


def demo_ticket_creator(summary: str, description: str, on_behalf_of: str | None) -> str:
    """Offline stand-in when JSM isn't configured: a clearly fake demo key."""
    return f"DEMO-{secrets.randbelow(90000) + 10000}"


def jsm_ticket_creator(deps: AgentDeps) -> TicketCreator | None:
    """A real `create_request` when JSM, the service desk id and a widget request type are
    configured (config/jsm_mapping.yaml: request_types.widget); else None (demo keys)."""
    from app.integrations.jsm.client import HttpJSMClient

    jsm = deps.jsm
    settings = deps.settings
    if not isinstance(jsm, HttpJSMClient) or not settings.jsm_service_desk_id:
        return None
    import yaml

    from app.integrations.jsm.client import MAPPING_PATH

    raw = yaml.safe_load(MAPPING_PATH.read_text(encoding="utf-8")) if MAPPING_PATH.is_file() else {}
    request_type = str(((raw or {}).get("request_types") or {}).get("widget") or "")
    if not request_type:
        return None

    def create(summary: str, description: str, on_behalf_of: str | None) -> str:
        key = jsm.create_request(
            settings.jsm_service_desk_id, request_type, summary, description, on_behalf_of
        )
        if deps.writer is not None:
            deps.writer.add_labels(key, ["channel-widget"], f"widget:{key}")
        return key

    return create
