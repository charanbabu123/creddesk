"""Draft vs final reply (SPEC §16): normalized Levenshtein edit ratio and its bucket, stored
redacted in `feedback`. accepted <= 0.1 < edited <= 0.5 < rewritten."""

from __future__ import annotations

from typing import Literal

from sqlalchemy import Engine, insert, select

from app.db.models import Draft, Feedback
from app.guardrails.redaction import redact_text

Bucket = Literal["accepted", "edited", "rewritten"]
MAX_CHARS = 6000  # bounds the O(n*m) distance on very long replies
FEEDBACK_LABELS = frozenset({"ai-draft-bad"})


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def _normalize(text: str) -> str:
    return " ".join(text.split())[:MAX_CHARS]


def edit_ratio(draft: str, final: str) -> float:
    a, b = _normalize(draft), _normalize(final)
    longest = max(len(a), len(b))
    if longest == 0:
        return 0.0
    return levenshtein(a, b) / longest


def bucket_of(ratio: float) -> Bucket:
    if ratio <= 0.1:
        return "accepted"
    if ratio <= 0.5:
        return "edited"
    return "rewritten"


def record_final_reply(
    engine: Engine,
    ticket_key: str,
    final_body: str,
    *,
    draft_id: int | None = None,
    label: str | None = None,
    simulated: bool = False,
) -> int:
    """Store the agent's final public reply (redacted) against CredDesk's latest draft."""
    if label is not None and label not in FEEDBACK_LABELS:
        raise ValueError(f"unknown feedback label {label!r}")
    final_redacted = redact_text(final_body)
    with engine.begin() as conn:
        if draft_id is None:
            draft_id = conn.execute(
                select(Draft.id)
                .where(Draft.ticket_key == ticket_key)
                .order_by(Draft.created_at.desc(), Draft.id.desc())
                .limit(1)
            ).scalar_one_or_none()
        draft_body = None
        if draft_id is not None:
            draft_body = conn.execute(
                select(Draft.body).where(Draft.id == draft_id)
            ).scalar_one_or_none()
        ratio = edit_ratio(draft_body, final_redacted) if draft_body is not None else None
        return int(
            conn.execute(
                insert(Feedback)
                .values(
                    ticket_key=ticket_key,
                    draft_id=draft_id,
                    final_body_redacted=final_redacted,
                    edit_ratio=ratio,
                    bucket=bucket_of(ratio) if ratio is not None else None,
                    label=label,
                    simulated=simulated,
                )
                .returning(Feedback.id)
            ).scalar_one()
        )
