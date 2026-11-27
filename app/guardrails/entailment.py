"""LLM entailment check for auto mode (SPEC §13, §14 grounding).

Runs after the deterministic citation and data-claim checks, only for replies that would be sent
automatically. Its confidence is one input to reply confidence:
min(intent confidence, entailment confidence, citation coverage). Any LLM error means "not
entailed" with confidence 0, so the reply falls back to a draft (fail closed, CLAUDE.md rule 9).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from app.core.prompts import load_prompt
from app.guardrails.redaction import redact_text
from app.integrations.llm.budget import BudgetScope
from app.integrations.llm.client import LLMClient
from app.integrations.llm.errors import LLMError
from app.tracing.base import RunHandle

log = logging.getLogger(__name__)

MAX_EVIDENCE_CHARS = 8000


class EntailmentVerdict(BaseModel):
    entailed: bool
    confidence: float = Field(ge=0.0, le=1.0)
    unsupported_claims: list[str] = Field(default_factory=list, max_length=10)
    rationale: str = Field(default="", max_length=300)


@dataclass
class EntailmentResult:
    entailed: bool
    confidence: float
    unsupported_claims: list[str] = field(default_factory=list)
    error: str | None = None


def check_entailment(
    llm: LLMClient,
    reply: str,
    evidence: Sequence[str],
    budget: BudgetScope,
    *,
    run: RunHandle | None = None,
) -> EntailmentResult:
    joined = "\n".join(f"- {e}" for e in evidence)[:MAX_EVIDENCE_CHARS] or "- (none)"
    user = (
        f"<reply>\n{redact_text(reply)}\n</reply>\n<evidence>\n{redact_text(joined)}\n</evidence>"
    )
    try:
        result = llm.structured(
            "judge",
            load_prompt("guard.entailment"),
            user,
            EntailmentVerdict,
            budget,
            max_tokens=300,
            run=run,
        )
    except LLMError as exc:
        log.warning("entailment check failed; not entailed", extra={"error": type(exc).__name__})
        return EntailmentResult(entailed=False, confidence=0.0, error=type(exc).__name__)
    verdict = result.value
    confidence = verdict.confidence if verdict.entailed else 0.0
    return EntailmentResult(
        entailed=verdict.entailed,
        confidence=confidence,
        unsupported_claims=list(verdict.unsupported_claims),
    )
