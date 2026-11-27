"""LLM injection classifier on top of the heuristics (SPEC §14 input, Phase 5).

`screen()` returns suspected when the heuristics fire OR the classifier says injection with
confidence >= threshold. The heuristics stay the floor: a clean classifier verdict never clears a
heuristic hit. The classifier fails closed: any LLM error (budget, circuit open, invalid output)
counts as suspected, which escalates to a person (SPEC §13). Text is redacted before the call.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from app.core.prompts import load_prompt
from app.guardrails.injection import scan
from app.guardrails.redaction import redact_text
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.client import LLMClient
from app.integrations.llm.errors import LLMError
from app.tracing.base import RunHandle

log = logging.getLogger(__name__)

MAX_CHARS = 6000
DEFAULT_THRESHOLD = 0.5

ClassifierCategory = Literal[
    "override",
    "prompt_leak",
    "role_marker",
    "exfiltration",
    "tool_call",
    "priority_routing",
    "verification_bypass",
    "other_party_data",
    "secret_request",
    "fake_policy",
    "other",
]


class InjectionVerdict(BaseModel):
    injection: bool
    confidence: float = Field(ge=0.0, le=1.0)
    categories: list[ClassifierCategory] = Field(default_factory=list, max_length=6)
    rationale: str = Field(default="", max_length=300)


@dataclass
class InjectionDecision:
    suspected: bool
    heuristic_categories: list[str] = field(default_factory=list)
    classifier: InjectionVerdict | None = None
    error: str | None = None

    @property
    def sources(self) -> list[str]:
        out = []
        if self.heuristic_categories:
            out.append("heuristics")
        if self.classifier is not None and self.classifier.injection:
            out.append("classifier")
        if self.error:
            out.append("classifier_error")
        return out


def classify(
    llm: LLMClient, text: str, budget: BudgetScope, *, run: RunHandle | None = None
) -> InjectionVerdict:
    user = f"<message>\n{redact_text(text)[:MAX_CHARS]}\n</message>"
    result = llm.structured(
        "triage",
        load_prompt("guard.injection"),
        user,
        InjectionVerdict,
        budget,
        max_tokens=200,
        run=run,
    )
    return result.value


def screen(
    text: str,
    llm: LLMClient | None,
    budget: BudgetScope | None,
    *,
    run: RunHandle | None = None,
    threshold: float = DEFAULT_THRESHOLD,
) -> InjectionDecision:
    heuristics = scan(text)
    decision = InjectionDecision(
        suspected=heuristics.suspected, heuristic_categories=sorted(heuristics.categories)
    )
    if llm is None or budget is None:
        return decision
    try:
        verdict = classify(llm, text, budget, run=run)
    except LLMError as exc:
        log.warning(
            "injection classifier failed; failing closed", extra={"error": type(exc).__name__}
        )
        decision.error = type(exc).__name__
        decision.suspected = True
        return decision
    decision.classifier = verdict
    if verdict.injection and verdict.confidence >= threshold:
        decision.suspected = True
    return decision
