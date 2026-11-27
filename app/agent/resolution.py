"""Resolution suggestions (SPEC §12): when a ticket moves to Resolved, propose root_cause and
resolution_code with a one-line rationale and the root-cause test question used. Posted as an
internal note; the fields are written only when empty (and never over a human value, via
JSMWriter's human-wins check). Agents confirm or change them.

The LLM (MODEL_REASONING) suggests when available; otherwise a deterministic rule picks the most
common root cause for the ticket's intent and a resolution code from how CredDesk handled it."""

from __future__ import annotations

import logging
from collections import Counter
from functools import lru_cache
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from app.agent.deps import AgentDeps
from app.agent.schemas import load_schema
from app.core.prompts import Prompt, load_prompt
from app.db.models import Draft, Ticket
from app.integrations.llm.errors import LLMError

log = logging.getLogger(__name__)

DATA_INTENTS = frozenset({"app_status", "missing_info", "payer_participation", "recredentialing"})


class ResolutionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    root_cause: str
    resolution_code: str
    rationale: str = Field(max_length=300)

    @model_validator(mode="after")
    def _allowed(self) -> ResolutionOut:
        schema = load_schema()
        problems = []
        if not schema.value_ok("root_cause", self.root_cause):
            problems.append(f"root_cause {self.root_cause!r} is not allowed")
        if not schema.value_ok("resolution_code", self.resolution_code):
            problems.append(f"resolution_code {self.resolution_code!r} is not allowed")
        if problems:
            raise ValueError("; ".join(problems))
        return self


class Suggestion(BaseModel):
    root_cause: str
    resolution_code: str
    rationale: str
    test_question: str
    source: str  # "llm" | "rules"


def test_question(root_cause: str) -> str:
    spec = load_schema().fields["root_cause"].values.get(root_cause)
    return str(getattr(spec, "test_question", "") or "")


@lru_cache(maxsize=1)
def _common_root_cause() -> dict[str, str]:
    from seeds.taxonomy import load_taxonomy

    out: dict[str, str] = {}
    for intent, spec in load_taxonomy().intents.items():
        weights: Counter[str] = Counter()
        for scenario in spec.scenarios:
            weights[scenario.root_cause] += int(scenario.weight * 100)
        out[intent] = weights.most_common(1)[0][0] if weights else "unknown"
    return out


def rule_suggestion(intent: str, last_mode: str | None, kb_cited: bool) -> Suggestion:
    root = _common_root_cause().get(intent, "unknown")
    if last_mode == "escalate" or intent in ("complaint", "legal_privacy"):
        code = "escalated"
    elif intent in DATA_INTENTS:
        code = "answered_from_data"
    elif kb_cited or last_mode in ("auto", "draft"):
        code = "answered_from_kb"
    else:
        code = "escalated"
    return Suggestion(
        root_cause=root,
        resolution_code=code,
        rationale=f"Rule-based: most common cause for {intent.replace('_', ' ')} tickets.",
        test_question=test_question(root),
        source="rules",
    )


def _prompt() -> Prompt:
    schema = load_schema()
    roots = "\n".join(
        f"  - {v}: {test_question(v) or schema.definition('root_cause', v)}"
        for v in schema.values("root_cause")
    )
    codes = "\n".join(
        f"  - {v}: {schema.definition('resolution_code', v)}"
        for v in schema.values("resolution_code")
    )
    base = load_prompt("resolution.suggest")
    return Prompt(base.id, base.version, base.render(root_causes=roots, resolution_codes=codes))


def suggest(deps: AgentDeps, ticket_key: str) -> Suggestion:
    with deps.engine.connect() as conn:
        ticket = conn.execute(
            select(Ticket.subject_redacted, Ticket.body_redacted, Ticket.triage).where(
                Ticket.key == ticket_key
            )
        ).first()
        draft = conn.execute(
            select(Draft.mode, Draft.body, Draft.citations)
            .where(Draft.ticket_key == ticket_key)
            .order_by(Draft.id.desc())
            .limit(1)
        ).first()
    triage: dict[str, Any] = dict(ticket.triage or {}) if ticket else {}
    intent = str(triage.get("intent") or "other")
    last_mode = draft.mode if draft else None
    kb_cited = bool(draft and any(c.get("kind") == "kb" for c in draft.citations or []))
    fallback = rule_suggestion(intent, last_mode, kb_cited)
    if deps.llm is None or ticket is None:
        return fallback
    user = (
        f"<ticket>\nSubject: {ticket.subject_redacted}\n\n{ticket.body_redacted}\n</ticket>\n"
        f"<handling>intent={intent}; CredDesk mode={last_mode}; "
        f"reply={(draft.body if draft else '')[:1500]}</handling>"
    )
    try:
        result = deps.llm.structured("reasoning", _prompt(), user, ResolutionOut, deps.budget())
    except LLMError as exc:
        log.warning("resolution suggestion LLM failed; rules", extra={"error": type(exc).__name__})
        return fallback
    out = result.value
    return Suggestion(
        root_cause=out.root_cause,
        resolution_code=out.resolution_code,
        rationale=out.rationale,
        test_question=test_question(out.root_cause),
        source="llm",
    )


def _empty(jsm: Any, issue_fields: dict[str, Any], name: str) -> bool:
    """True when neither our field name nor its mapped Jira custom field has a value."""
    keys = [name]
    spec = (getattr(getattr(jsm, "mapping", None), "fields", None) or {}).get(name) or {}
    if spec.get("id"):
        keys.append(str(spec["id"]))
    return all(issue_fields.get(k) in (None, "", [], {}) for k in keys)


def apply_suggestion(deps: AgentDeps, ticket_key: str, source_event_id: str) -> Suggestion:
    suggestion = suggest(deps, ticket_key)
    note = "\n".join(
        [
            "CredDesk resolution suggestion (please confirm or change)",
            f"Root cause: {suggestion.root_cause}",
            f"Test question used: {suggestion.test_question}",
            f"Resolution code: {suggestion.resolution_code}",
            f"Rationale: {suggestion.rationale}",
        ]
    )
    if deps.writer is None or deps.jsm is None:
        return suggestion
    deps.writer.comment(
        ticket_key,
        note,
        internal=True,
        action="resolution_suggest",
        source_event_id=source_event_id,
    )
    issue = deps.jsm.get_issue(ticket_key)
    values = {
        name: value
        for name, value in (
            ("root_cause", suggestion.root_cause),
            ("resolution_code", suggestion.resolution_code),
        )
        if _empty(deps.jsm, issue.fields, name)
    }
    if values:
        deps.writer.write_fields(ticket_key, values, f"{source_event_id}:resolution")
    return suggestion
