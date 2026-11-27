"""Triage node (SPEC §11): one structured LLM call on MODEL_TRIAGE (temperature 0, validated, at
most 2 repairs inside LLMClient). Values the model may not set come from code: language and PII
(preprocess), tier (CRM), channel (system), priority (priority.py). Any LLM failure falls back to
the keyword triage, which policies.py never lets auto-reply."""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agent.keyword_triage import KeywordTriage
from app.agent.priority import PriorityFacts
from app.agent.schemas import SupportSchema, load_schema
from app.agent.state import TriageResult
from app.core.prompts import Prompt, load_prompt
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.client import LLMClient
from app.integrations.llm.errors import LLMError
from app.tracing.base import RunHandle

log = logging.getLogger(__name__)

CLASSIFIED = ("intent", "product_area", "persona", "component", "request_type")


class ReferencedIdsOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    npi: str | None = None
    application_id: str | None = None
    practitioner_name: str | None = None


class TriageOutput(BaseModel):
    """What the triage model must return; values are checked against config/schema.yaml."""

    model_config = ConfigDict(extra="forbid")

    intent: str
    intent_confidence: float = Field(ge=0, le=1)
    secondary_intents: list[str] = Field(default_factory=list, max_length=2)
    product_area: str
    product_area_confidence: float = Field(ge=0, le=1)
    persona: str
    persona_confidence: float = Field(ge=0, le=1)
    component: str
    component_confidence: float = Field(ge=0, le=1)
    request_type: str
    request_type_confidence: float = Field(ge=0, le=1)
    sentiment: str
    priority_facts: PriorityFacts
    referenced_ids: ReferencedIdsOut = Field(default_factory=ReferencedIdsOut)
    injection_suspected: bool = False
    summary: str = Field(default="", max_length=320)

    @model_validator(mode="after")
    def _values_in_schema(self) -> TriageOutput:
        schema = load_schema()
        problems = [
            f"{name}={getattr(self, name)!r} is not an allowed value"
            for name in CLASSIFIED
            if not schema.value_ok(name, getattr(self, name))
        ]
        problems += [
            f"secondary intent {s!r} is not an allowed value"
            for s in self.secondary_intents
            if not schema.value_ok("intent", s)
        ]
        if self.sentiment not in schema.enums.get("sentiment", {}):
            problems.append(f"sentiment={self.sentiment!r} is not an allowed value")
        if len(self.summary.split()) > 40:
            problems.append("summary is longer than 40 words")
        if problems:
            raise ValueError("; ".join(problems))
        return self


@lru_cache(maxsize=1)
def _definitions() -> str:
    schema: SupportSchema = load_schema()
    lines: list[str] = []
    for name in CLASSIFIED:
        lines.append(f"{name}:")
        lines += [f"  - {v}: {schema.definition(name, v)}" for v in schema.values(name)]
    lines.append("sentiment:")
    lines += [f"  - {k}: {v}" for k, v in schema.enums.get("sentiment", {}).items()]
    lines.append("priority_facts:")
    for fact, spec in schema.priority_facts.items():
        lines.append(f"  - {fact}: {spec.description}")
    lines.append("scope values: one_provider, one_client, many_clients")
    lines.append("issue_kind values: question, problem")
    return "\n".join(lines)


def triage_prompt() -> Prompt:
    base = load_prompt("triage.classify")
    return Prompt(id=base.id, version=base.version, text=base.render(definitions=_definitions()))


def llm_triage(
    llm: LLMClient,
    subject_redacted: str,
    body_redacted: str,
    budget: BudgetScope,
    *,
    run: RunHandle | None = None,
) -> tuple[TriageResult, int, int]:
    user = f"<ticket>\nSubject: {subject_redacted}\n\n{body_redacted}\n</ticket>"
    result = llm.structured(
        "triage", triage_prompt(), user, TriageOutput, budget, run=run, max_tokens=700
    )
    out = result.value
    confidence = {name: float(getattr(out, f"{name}_confidence")) for name in CLASSIFIED}
    triage = TriageResult(
        intent=out.intent,
        secondary_intents=[s for s in out.secondary_intents if s != out.intent],
        product_area=out.product_area,
        persona=out.persona,
        component=out.component,
        request_type=out.request_type,
        sentiment=out.sentiment,
        priority_facts=out.priority_facts.model_dump(),
        referenced_ids=out.referenced_ids.model_dump(),
        summary=out.summary,
        confidence=confidence,
        injection_suspected=out.injection_suspected,
        source="llm",
    )
    return triage, result.meta.tokens_in, result.meta.tokens_out


def run_triage(
    llm: LLMClient | None,
    keyword: KeywordTriage,
    subject_redacted: str,
    body_redacted: str,
    budget: BudgetScope,
    *,
    prefer: str = "llm",
    run: RunHandle | None = None,
) -> tuple[TriageResult, int, int, str | None]:
    """Returns (triage, tokens_in, tokens_out, error). Never raises for LLM problems."""
    error: str | None = None
    if prefer == "llm" and llm is not None:
        try:
            triage, t_in, t_out = llm_triage(llm, subject_redacted, body_redacted, budget, run=run)
            return triage, t_in, t_out, None
        except LLMError as exc:
            error = f"llm:{type(exc).__name__}"
            log.warning("triage LLM failed; keyword fallback", extra={"error": error})
    elif prefer == "llm":
        error = "llm:unavailable"
    return keyword.classify(subject_redacted, body_redacted), 0, 0, error


def as_fields(triage: TriageResult) -> dict[str, Any]:
    return {
        "intent": triage.intent,
        "product_area": triage.product_area,
        "persona": triage.persona,
        "component": triage.component,
    }
