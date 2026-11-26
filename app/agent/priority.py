"""Priority rules (SPEC §4, CLAUDE.md rule 6): the LLM never outputs a priority.

Triage extracts `PriorityFacts`; this module applies the rule table from `config/schema.yaml`
(first match wins) together with the CRM `customer_tier`.

- `computed_level` is what the rules say and may be P0; evals compare it with the label.
- `applied_level` is what CredDesk may write: never P0. A computed P0 becomes P1 with the label
  `p0-suggested` and a Slack alert, and a person confirms P0 in JSM.
- A human-set priority always wins; that check lives with the JSM writes (Phase 3), not here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.agent.schemas import ConditionValue, PriorityRule, SupportSchema, load_schema

IssueKind = Literal["question", "problem"]
Scope = Literal["one_provider", "one_client", "many_clients"]


class PriorityFacts(BaseModel):
    """Facts the triage model extracts; definitions live in `config/schema.yaml`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    issue_kind: IssueKind
    workflow_blocked: bool = False
    scope: Scope = "one_provider"
    deadline_within_48h: bool = False
    security_or_data_exposure: bool = False
    outage_language: bool = False


@dataclass(frozen=True)
class PriorityDecision:
    computed_level: str
    applied_level: str
    rule_id: str
    p0_suggested: bool
    labels: tuple[str, ...] = field(default_factory=tuple)
    alert: bool = False


def _condition_holds(expected: ConditionValue, actual: object) -> bool:
    if isinstance(expected, list):
        return actual in expected
    return actual == expected


def _rule_matches(rule: PriorityRule, values: dict[str, object]) -> bool:
    if rule.otherwise:
        return True
    return any(
        all(_condition_holds(expected, values.get(key)) for key, expected in entry.items())
        for entry in rule.when_any
    )


def compute_priority(
    facts: PriorityFacts, customer_tier: str, schema: SupportSchema | None = None
) -> PriorityDecision:
    schema = schema or load_schema()
    if not schema.value_ok("customer_tier", customer_tier):
        raise ValueError(f"unknown customer_tier {customer_tier!r}")
    values: dict[str, object] = {**facts.model_dump(), "customer_tier": customer_tier}
    for rule in schema.priority_rules:
        if _rule_matches(rule, values):
            return _decide(rule, schema)
    raise AssertionError("the schema loader guarantees a fallback rule")  # pragma: no cover


def _decide(rule: PriorityRule, schema: SupportSchema) -> PriorityDecision:
    if rule.level != "P0":
        return PriorityDecision(rule.level, rule.level, rule.id, p0_suggested=False)
    policy = schema.p0_policy
    return PriorityDecision(
        computed_level="P0",
        applied_level=policy.applied_level,
        rule_id=rule.id,
        p0_suggested=True,
        labels=(policy.label,),
        alert=policy.alert,
    )
