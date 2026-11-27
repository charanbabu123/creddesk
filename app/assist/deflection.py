"""Widget funnel and true deflection (SPEC §17, §23).

True deflection = resolved_confirmed sessions with no ticket from the same user on the same topic
within 7 days afterwards. "Same topic" is cosine > 0.85 between topic embeddings when both have
one; otherwise word-overlap (Jaccard) > 0.5, a documented lexical fallback. A later ticket is a
later widget session from the same user that escalated, or a JSM ticket from the user's email.
Abandoned sessions (idle > 30 minutes) are their own bucket and never count as deflected.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import Engine, select

from app.db.models import AssistSession, Ticket

WINDOW = timedelta(days=7)
COSINE_THRESHOLD = 0.85
JACCARD_THRESHOLD = 0.5
_WORD = re.compile(r"[a-z]{3,}")


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def jaccard(a: str, b: str) -> float:
    wa, wb = set(_WORD.findall(a.lower())), set(_WORD.findall(b.lower()))
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def same_topic(topic_a: str | None, vec_a: Any, topic_b: str | None, vec_b: Any) -> bool:
    if vec_a is not None and vec_b is not None:
        return cosine(list(vec_a), list(vec_b)) > COSINE_THRESHOLD
    return jaccard(topic_a or "", topic_b or "") > JACCARD_THRESHOLD


def funnel(engine: Engine, email_for: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Counts per outcome, true deflection and median time to first answer.

    `email_for` maps a session's opaque user_ref to the user's email (server-side) so later JSM
    tickets from the same user count against deflection."""
    with engine.connect() as conn:
        sessions = conn.execute(
            select(
                AssistSession.id,
                AssistSession.user_ref,
                AssistSession.outcome,
                AssistSession.started_at,
                AssistSession.ended_at,
                AssistSession.topic,
                AssistSession.topic_embedding,
                AssistSession.first_answer_ms,
                AssistSession.simulated,
            )
        ).all()
        tickets = conn.execute(
            select(
                Ticket.requester_email,
                Ticket.created_at,
                Ticket.subject_redacted,
                Ticket.body_redacted,
            ).where(Ticket.source != "widget")
        ).all()
    counts = {"open": 0, "resolved_confirmed": 0, "escalated": 0, "abandoned": 0}
    for s in sessions:
        counts[s.outcome] = counts.get(s.outcome, 0) + 1
    true_deflected = 0
    for s in sessions:
        if s.outcome != "resolved_confirmed":
            continue
        end = s.ended_at or s.started_at
        later_sessions = [
            o
            for o in sessions
            if o.id != s.id
            and o.user_ref == s.user_ref
            and o.outcome == "escalated"
            and end <= o.started_at <= end + WINDOW
            and same_topic(s.topic, s.topic_embedding, o.topic, o.topic_embedding)
        ]
        email = email_for(s.user_ref) if email_for else None
        later_tickets = [
            t
            for t in tickets
            if email
            and t.requester_email
            and t.requester_email.lower() == email.lower()
            and end <= t.created_at <= end + WINDOW
            and same_topic(s.topic, None, f"{t.subject_redacted} {t.body_redacted}", None)
        ]
        if not later_sessions and not later_tickets:
            true_deflected += 1
    total = len(sessions)
    times = sorted(s.first_answer_ms for s in sessions if s.first_answer_ms is not None)
    closed = total - counts["open"]
    return {
        "sessions": total,
        **counts,
        "true_deflected": true_deflected,
        "true_deflection_rate": round(true_deflected / closed, 4) if closed else None,
        "median_time_to_answer_ms": times[len(times) // 2] if times else None,
        "simulated_sessions": sum(1 for s in sessions if s.simulated),
    }
