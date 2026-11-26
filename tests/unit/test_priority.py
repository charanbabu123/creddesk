"""Priority rule table (SPEC §4, approved 2026-11-26): one case per row, an independent oracle over
every fact x tier combination, and the invariants (P0 never applied; more facts never lower it)."""

from __future__ import annotations

import itertools
from collections.abc import Iterator

import pytest

from app.agent.priority import PriorityFacts, compute_priority
from app.agent.schemas import load_schema

TIERS = ("enterprise", "mid_market", "standard", "provider_self_serve")
SCOPES = ("one_provider", "one_client", "many_clients")
BOOL_FACTS = (
    "workflow_blocked",
    "deadline_within_48h",
    "security_or_data_exposure",
    "outage_language",
)
RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def facts(issue_kind: str = "question", **kw: object) -> PriorityFacts:
    return PriorityFacts.model_validate({"issue_kind": issue_kind, **kw})


# One case per row and per `when_any` entry: (facts, tier, computed, applied, rule).
ROWS = [
    pytest.param(
        facts(security_or_data_exposure=True), "standard", "P0", "P1", "R1", id="R1-exposure"
    ),
    pytest.param(
        facts("problem", outage_language=True, scope="many_clients"),
        "mid_market",
        "P0",
        "P1",
        "R1",
        id="R1-outage-many-clients",
    ),
    pytest.param(
        facts("problem", workflow_blocked=True, scope="one_client"),
        "standard",
        "P1",
        "P1",
        "R2",
        id="R2-blocked-one-client",
    ),
    pytest.param(
        facts("problem", workflow_blocked=True, scope="many_clients"),
        "standard",
        "P1",
        "P1",
        "R2",
        id="R2-blocked-many-clients",
    ),
    pytest.param(
        facts(deadline_within_48h=True), "provider_self_serve", "P1", "P1", "R2", id="R2-deadline"
    ),
    pytest.param(
        facts("problem", workflow_blocked=True), "enterprise", "P1", "P1", "R3", id="R3-enterprise"
    ),
    pytest.param(facts("problem"), "enterprise", "P2", "P2", "R4", id="R4-problem"),
    pytest.param(facts("question"), "enterprise", "P3", "P3", "R5", id="R5-question"),
]


@pytest.mark.parametrize(("f", "tier", "computed", "applied", "rule"), ROWS)
def test_each_row(f: PriorityFacts, tier: str, computed: str, applied: str, rule: str) -> None:
    decision = compute_priority(f, tier)
    assert (decision.computed_level, decision.applied_level, decision.rule_id) == (
        computed,
        applied,
        rule,
    )


def test_near_misses_fall_through() -> None:
    # Outage language from one client is not P0; blocked + one client is P1 by R2.
    d = compute_priority(
        facts("problem", outage_language=True, workflow_blocked=True, scope="one_client"),
        "standard",
    )
    assert (d.computed_level, d.rule_id) == ("P1", "R2")
    # Blocked for one provider on a non-enterprise tier is just a problem.
    d = compute_priority(facts("problem", workflow_blocked=True), "mid_market")
    assert (d.computed_level, d.rule_id) == ("P2", "R4")
    # A blocked question for one provider stays P3.
    d = compute_priority(facts("question", workflow_blocked=True), "provider_self_serve")
    assert d.computed_level == "P3"


def test_p0_is_suggested_never_applied() -> None:
    d = compute_priority(facts(security_or_data_exposure=True), "enterprise")
    assert d.computed_level == "P0"
    assert d.applied_level == "P1"
    assert d.p0_suggested is True
    assert d.labels == ("p0-suggested",)
    assert d.alert is True


def test_non_p0_has_no_label_or_alert() -> None:
    d = compute_priority(facts("problem"), "standard")
    assert (d.p0_suggested, d.labels, d.alert) == (False, (), False)


def test_unknown_tier_is_rejected() -> None:
    with pytest.raises(ValueError, match="customer_tier"):
        compute_priority(facts(), "platinum")


def test_facts_reject_unknown_values() -> None:
    with pytest.raises(ValueError, match="issue_kind"):
        PriorityFacts.model_validate({"issue_kind": "complaint"})
    with pytest.raises(ValueError, match="Extra inputs"):
        PriorityFacts.model_validate({"issue_kind": "question", "priority": "P0"})


def test_fact_model_matches_schema() -> None:
    schema = load_schema()
    assert set(PriorityFacts.model_fields) == set(schema.priority_facts)
    assert list(schema.fact_values("issue_kind")) == ["question", "problem"]
    assert tuple(schema.fact_values("scope")) == SCOPES
    assert tuple(schema.values("customer_tier")) == TIERS


# ------------------------------------------------------------------ exhaustive checks


def all_combinations() -> Iterator[tuple[PriorityFacts, str]]:
    for kind, scope, tier, *bools in itertools.product(
        ("question", "problem"), SCOPES, TIERS, *([(False, True)] * len(BOOL_FACTS))
    ):
        yield facts(kind, scope=scope, **dict(zip(BOOL_FACTS, bools, strict=True))), tier


def oracle(f: PriorityFacts, tier: str) -> str:
    """The approved table, coded independently of the YAML."""
    if f.security_or_data_exposure or (f.outage_language and f.scope == "many_clients"):
        return "P0"
    if (f.workflow_blocked and f.scope in ("one_client", "many_clients")) or f.deadline_within_48h:
        return "P1"
    if f.workflow_blocked and tier == "enterprise":
        return "P1"
    if f.issue_kind == "problem":
        return "P2"
    return "P3"


def test_every_combination_matches_the_oracle_and_never_applies_p0() -> None:
    count = 0
    for f, tier in all_combinations():
        d = compute_priority(f, tier)
        assert d.computed_level == oracle(f, tier), (f, tier)
        assert d.applied_level != "P0"
        assert d.p0_suggested == (d.computed_level == "P0")
        count += 1
    assert count == 2 * 3 * 4 * 2 ** len(BOOL_FACTS)


def test_adding_a_fact_never_lowers_priority() -> None:
    widen = {"one_provider": "one_client", "one_client": "many_clients"}
    for f, tier in all_combinations():
        base = RANK[compute_priority(f, tier).computed_level]
        variants = [f.model_copy(update={name: True}) for name in BOOL_FACTS]
        variants.append(f.model_copy(update={"issue_kind": "problem"}))
        if f.scope in widen:
            variants.append(f.model_copy(update={"scope": widen[f.scope]}))
        for variant in variants:
            assert RANK[compute_priority(variant, tier).computed_level] <= base, (f, variant)
        assert RANK[compute_priority(f, "enterprise").computed_level] <= base
